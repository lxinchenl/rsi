"""Prepare host-side run artifacts and publish results from isolated workers."""

import hashlib
import json
import math
import shutil
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from rsi_agents.meta_agent import _stage_evidence, diff, snapshot
from rsi_agents.trace import RunTrace, round_number
from rsi_docker import checked_tree
from rsi_workspaces import checkout_workspace


META_MEMORY = "meta-memory.json"


def _version(directory, version):
    path = directory / "version.json"
    metadata = json.loads(path.read_text(encoding="utf-8-sig")) if version != "initial" and path.is_file() else {}
    return round_number(version, metadata.get("round", 0)), metadata


def _agent_copy(version_dir, destination):
    package = version_dir / "rsi_agents"
    checked_tree(package)
    shutil.copytree(package, destination / "rsi_agents",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))


def _state_mount(project, state):
    if state is None:
        return []
    state = state.resolve()
    protected = [project / name for name in (
        "rsi_agents", "docker", "traces", "candidates", "benchmarks", "train", "workspace-repo", "workspace-runs",
    )]
    if project.is_relative_to(state) or any(
        state.is_relative_to(path) or path.is_relative_to(state) for path in protected
    ):
        raise ValueError("--state-dir must be separate from source code, datasets and run artifacts.")
    state.mkdir(parents=True, exist_ok=True)
    return [(state, "/agent-state", False)]


def execute(backend, version_dir, version, task, workspace, turns, *, state_dir=None,
            record=None, show_progress=None, on_start=None, on_docker=None, on_directories=None):
    if turns < 1:
        raise ValueError("The turn budget must be positive.")
    project = backend.project
    number, _ = _version(version_dir, version)
    state = _state_mount(project, state_dir)
    name, path = checkout_workspace(project, workspace, number)
    print(f"Workspace {path}", file=sys.stderr, flush=True)
    with RunTrace(project, version, number, "executor", workspace=str(path), workspace_name=name,
                  turns=turns, sandbox="docker") as trace:
        if on_start is not None:
            on_start(trace.path)

        def event(data):
            trace.record(data)
            if record is not None:
                record(data)

        def container_status(status):
            event({"event": "docker_status", **status})
            if on_docker is not None:
                on_docker(status)

        with TemporaryDirectory(prefix="rsi-docker-executor-") as temporary:
            bundle = Path(temporary)
            _agent_copy(version_dir, bundle)
            request = {"role": "executor", "version": version, "round": number, "task": task,
                       "workspace_name": name, "turns": turns, "has_state": bool(state)}
            live = {"on_directories": on_directories} if on_directories is not None else {}
            result = backend.run_agent(request, [(bundle, "/agent", True), (path, "/workspace", False), *state],
                                       event, show_progress, on_container=container_status, **live)
            checked_tree(path)
            return result


def _score_evidence(batch, staged, workspace, version):
    report = batch.parent / "scores.json"
    if not report.is_file():
        return None
    scores = json.loads(report.read_text(encoding="utf-8-sig"))
    index = json.loads(staged.read_text(encoding="utf-8-sig"))
    original = json.loads(batch.read_text(encoding="utf-8-sig"))
    if (scores.get("version") != version or scores.get("batch") != batch.parent.name
            or scores.get("batch_sha256") != _batch_digest(batch)
            or [item["id"] for item in scores["tasks"]] != [item["id"] for item in index["tasks"]]
            or original.get("status") != "finished"):
        raise ValueError("Scores do not match the selected batch.")
    destination = workspace / "inputs" / "scores.json"
    shutil.copyfile(report, destination)
    return {"path": "inputs/scores.json",
            "description": "External verification results for this batch. Read the file for per-task scores and checks."}


def propose(backend, version_dir, version, goal, output, turns, *, batch=None, state_dir=None,
            record=None, show_progress=None, on_start=None, on_directories=None):
    if turns < 1:
        raise ValueError("The turn budget must be positive.")
    if output.exists():
        raise FileExistsError(f"Candidate already exists: {output}")
    project = backend.project
    parent_round, metadata = _version(version_dir, version)
    number = round_number(output.name, parent_round + 1)
    state = _state_mount(project, state_dir)
    output.parent.mkdir(parents=True, exist_ok=True)
    with RunTrace(project, output.name, number, "meta", parent=version, turns=turns, sandbox="docker") as trace:
        if on_start is not None:
            on_start(trace.path)
        with TemporaryDirectory(prefix=".rsi-docker-meta-", dir=output.parent) as temporary:
            staging = Path(temporary)
            agent, evidence, worker_output = (staging / part for part in ("agent", "evidence", "result"))
            evidence.mkdir()
            worker_output.mkdir()
            _agent_copy(version_dir, agent)
            descriptions, _, input_batch = _stage_evidence(project, version, metadata, version_dir, evidence, batch)
            if input_batch is not None and (scores := _score_evidence(batch.resolve(), input_batch, evidence, version)):
                descriptions["scores"] = scores
            inherited = version_dir / META_MEMORY
            if version != "initial" and inherited.is_file():
                checked_tree(inherited)
                memory_path = evidence / "inputs" / "parent-meta-memory.json"
                memory_path.parent.mkdir(exist_ok=True)
                shutil.copyfile(inherited, memory_path)
                descriptions["parent_memory"] = {
                    "path": "inputs/parent-meta-memory.json",
                    "description": "Persistent notes from the selected parent, already included as prior experience.",
                }

            def event(data):
                trace.record(data)
                if record is not None:
                    record(data)

            memory_archive = trace.path.with_suffix(".memory.json")

            def save_memory(memory):
                if (not isinstance(memory, dict) or not isinstance(memory.get("text"), str)
                        or not 0 < len(memory["text"]) <= 6000 or memory.get("source") not in ("model", "summary")):
                    raise ValueError("Docker worker returned invalid Meta memory.")
                state = {"version": output.name, "parent": version, "trace": trace.path.name,
                         "source": memory["source"], "text": memory["text"]}
                memory_archive.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                event({"event": "meta_memory_saved", "path": str(memory_archive), "source": state["source"]})

            request = {"role": "meta", "version": version, "round": parent_round, "task": goal,
                       "output": output.name, "turns": turns, "has_state": bool(state), "evidence": descriptions}
            mounts = [(agent, "/agent", True), (evidence, "/evidence", True), (worker_output, "/output", False), *state]
            result = backend.run_agent(request, mounts, event, show_progress,
                                       on_container=lambda status: event({"event": "docker_status", **status}),
                                       on_directories=on_directories, on_memory=save_memory)
            candidate = worker_output / output.name
            if not candidate.exists():
                return result
            checked_tree(candidate)
            package = candidate / "rsi_agents"
            if not (package / "executor.py").is_file() or not (package / "meta_agent.py").is_file():
                raise ValueError("Sandbox candidate does not contain both agent entry points.")
            for path in package.rglob("*.py"):
                compile(path.read_bytes(), str(path.relative_to(candidate)), "exec")
            publication = staging / "publication"
            publication.mkdir()
            shutil.copytree(package, publication / "rsi_agents", ignore=shutil.ignore_patterns("__pycache__"))
            if (evidence / "inputs").is_dir():
                shutil.copytree(evidence / "inputs", publication / "inputs")
            if memory_archive.is_file():
                shutil.copyfile(memory_archive, publication / META_MEMORY)
            for extra in ("evaluation.json",):
                if (candidate / extra).is_file():
                    shutil.copyfile(candidate / extra, publication / extra)
            changes = diff(snapshot(agent / "rsi_agents"), snapshot(publication / "rsi_agents"))
            (publication / "proposal.diff").write_text(changes, encoding="utf-8", newline="")
            (publication / "version.json").write_text(
                json.dumps({"parent": version, "round": number, "meta_trace": trace.path.name}, indent=2) + "\n",
                encoding="utf-8",
            )
            if output.exists():
                raise FileExistsError(f"Candidate already exists: {output}")
            publication.rename(output)
            return result.replace(f"/output/{output.name}/proposal.diff", str(output / "proposal.diff")).replace(
                f"/output/{output.name}", str(output)
            )


def _batch_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_batch(backend, path, verifiers=None, *, on_docker=None):
    project = backend.project
    path = path.resolve(strict=True)
    trace_root = (project / "traces").resolve()
    if path.name != "batch.json" or path.parent.parent != trace_root:
        raise ValueError("Select a batch.json under the project traces directory.")
    batch = json.loads(path.read_text(encoding="utf-8-sig"))
    if batch.get("status") != "finished" or not batch.get("tasks"):
        raise ValueError("Select a finished batch with at least one task.")
    root = (verifiers or project / "benchmarks" / "workbuddy-code-v1.0-shortlist").resolve(strict=True)
    runs = (project / "workspace-runs").resolve(strict=True)
    tests = []
    for entry in batch["tasks"]:
        name = entry.get("workspace_name") or entry["id"]
        verifier = (root / name / "tests" / "verifier.py").resolve()
        if not verifier.is_relative_to(root) or not verifier.is_file():
            raise ValueError(f"No Python verifier for {name} under {root}.")
        copy = Path(entry["workspace"]).resolve(strict=True) if entry.get("workspace") else None
        if copy is not None and (copy.parent != runs or not copy.is_dir()):
            raise ValueError(f"Evaluation workspace must be a registered run copy: {copy}")
        tests.append((entry, copy, verifier))

    output = path.parent / f"verify_{datetime.now():%Y%m%d-%H%M%S%f}"
    output.mkdir()
    results = []
    for index, (entry, source, verifier) in enumerate(tests, 1):
        result = {"id": entry["id"], "execution_status": entry["status"]}

        def container_status(status):
            if on_docker is not None:
                on_docker(entry["id"], status)

        logs = output / f"task-{index:03d}"
        logs.mkdir()
        if source is None or entry["status"] != "completed":
            result.update(status="unscored", error="Executor did not complete this task.")
            results.append(result)
            continue
        try:
            checked_tree(source)
            with TemporaryDirectory(prefix="rsi-docker-check-") as temporary:
                staging = Path(temporary)
                workspace = staging / "workspace"
                scripts = staging / "verifier"
                scripts.mkdir()
                shutil.copytree(source, workspace)
                shutil.copyfile(verifier, scripts / "verifier.py")
                check = backend.grade(workspace, scripts, logs, on_container=container_status)
            checked_tree(logs)
            (logs / "verifier.log").write_text(check.stdout + check.stderr, encoding="utf-8")
            reward = logs / "reward.json"
            if not reward.is_file():
                raise ValueError(f"Verifier exited {check.returncode} without reward.json.")
            data = json.loads(reward.read_text(encoding="utf-8"))
            score = float(data["overall"])
            if not math.isfinite(score) or not 0 <= score <= 1:
                raise ValueError("Verifier reported an invalid score.")
            result.update(status="scored", score=score, passed=data.get("tests_passed"),
                          total=data.get("tests_total"),
                          failures=[test["name"] for test in data.get("tests", []) if not test["passed"]])
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
            result.update(status="unscored", error=str(error))
        results.append(result)
    report = {"version": batch["version"], "batch": path.parent.name, "batch_sha256": _batch_digest(path),
              "tasks": results}
    text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    (output / "scores.json").write_text(text, encoding="utf-8")
    canonical = path.parent / "scores.json"
    staging = output / ".scores.tmp"
    staging.write_text(text, encoding="utf-8")
    staging.replace(canonical)
    return canonical, results
