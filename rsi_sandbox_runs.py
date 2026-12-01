"""Prepare host-side run artifacts and publish results from isolated workers."""

import hashlib
import json
import math
import shutil
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from rsi_agents.meta_agent import _stage_evidence, diff, snapshot
from rsi_agents.trace import RunTrace, round_number
from rsi_docker import checked_tree
from rsi_meta_notes import NOTE_FILE, NOTES_TURNS, append_note, load_notes, save_notes, validate_update
from rsi_verifiers import copy_verifier
from rsi_workspaces import _registry_lock, checkout_workspace, registered_workspace, registry_entry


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
        "rsi_agents", "docker", "traces", "candidates", "benchmarks", "train", "workspace-repo", "verifier-repo",
        "workspace-runs", "task-repo", NOTE_FILE,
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
    with RunTrace(project, output.name, number, "meta", parent=version, turns=turns, sandbox="docker") as trace, \
            ExitStack() as notes_lock:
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
            notes_input = evidence / "inputs" / NOTE_FILE
            notes_input.parent.mkdir(exist_ok=True)
            with _registry_lock(trace.path.parent):
                notes_input.write_text(load_notes(project), encoding="utf-8")
            descriptions["meta_notes"] = {
                "path": f"inputs/{NOTE_FILE}",
                "description": "Chronological notes from previous Meta runs across branches. "
                               "Read Summary and the relevant sections as needed.",
            }
            descriptions["run"] = {"parent": version, "candidate": output.name, "id": trace.path.name}

            def event(data):
                trace.record(data)
                if record is not None:
                    record(data)

            note_phase = {}
            note_results = []

            def start_notes(changed, summary):
                title = f"{version} -> {output.name}" if changed else f"{version} -> 无候选（{output.name}）"
                note_phase.update(title=title, run_id=trace.path.name, summary=summary, changed=changed)
                notes_lock.enter_context(_registry_lock(trace.path.parent))
                note_phase["text"] = load_notes(project)
                event({"event": "meta_notes_started", "turns": NOTES_TURNS})
                return {key: note_phase[key] for key in ("title", "run_id", "text")}

            request = {"role": "meta", "version": version, "round": parent_round, "task": goal,
                       "output": output.name, "turns": turns, "notes_turns": NOTES_TURNS,
                       "has_state": bool(state), "evidence": descriptions}
            mounts = [(agent, "/agent", True), (evidence, "/evidence", True), (worker_output, "/output", False), *state]
            try:
                result = backend.run_agent(request, mounts, event, show_progress,
                                           on_container=lambda status: event({"event": "docker_status", **status}),
                                           on_directories=on_directories, on_notes_start=start_notes,
                                           on_notes_result=note_results.append)
            except (OSError, RuntimeError, ValueError) as error:
                if "summary" not in note_phase:
                    raise
                result = note_phase["summary"]
                note_results.append({"error": str(error)})
            candidate = worker_output / output.name
            if candidate.exists():
                _publish_candidate(staging, agent, evidence, candidate, output, version, number, trace.path.name)
            _finish_notes(project / NOTE_FILE, note_phase, note_results[-1] if note_results else None, event)
            return result.replace(f"/output/{output.name}/proposal.diff", str(output / "proposal.diff")).replace(
                f"/output/{output.name}", str(output)
            )


def _publish_candidate(staging, agent, evidence, candidate, output, version, number, trace_name):
    checked_tree(candidate)
    package = candidate / "rsi_agents"
    if not (package / "executor.py").is_file() or not (package / "meta_agent.py").is_file():
        raise ValueError("Sandbox candidate does not contain both agent entry points.")
    for path in package.rglob("*.py"):
        compile(path.read_bytes(), str(path.relative_to(candidate)), "exec")
    publication = staging / "publication"
    publication.mkdir()
    shutil.copytree(package, publication / "rsi_agents", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(evidence / "inputs", publication / "inputs", ignore=shutil.ignore_patterns(NOTE_FILE))
    if (candidate / "evaluation.json").is_file():
        shutil.copyfile(candidate / "evaluation.json", publication / "evaluation.json")
    changes = diff(snapshot(agent / "rsi_agents"), snapshot(publication / "rsi_agents"))
    (publication / "proposal.diff").write_text(changes, encoding="utf-8", newline="")
    (publication / "version.json").write_text(
        json.dumps({"parent": version, "round": number, "meta_trace": trace_name}, indent=2) + "\n", encoding="utf-8",
    )
    if output.exists():
        raise FileExistsError(f"Candidate already exists: {output}")
    publication.rename(output)


def _finish_notes(path, phase, result, record):
    report = {"event": "meta_notes_saved", "path": str(path)}
    try:
        if "text" not in phase:
            raise ValueError("The notebook maintenance phase did not start successfully.")
        old = phase["text"]
        title, run_id = phase["title"], phase["run_id"]
        try:
            if not isinstance(result, dict) or not isinstance(result.get("text"), str):
                raise ValueError(result.get("error", "No notebook edit received.") if isinstance(result, dict)
                                 else "No notebook edit received.")
            updated = result["text"]
            validate_update(old, updated, title, run_id)
            report["source"] = "model"
        except ValueError as error:
            summary = "\n".join(f"> {line}" for line in phase["summary"][:2000].splitlines())
            status = "待复测" if phase["changed"] else "无候选"
            body = f"- 本轮状态：{status}。\n- 证据：`{run_id}`。\n- 优化结束时的总结摘录：\n\n{summary}"
            updated = append_note(old, title, run_id, body)
            validate_update(old, updated, title, run_id)
            report.update(source="fallback", error=str(error))
        save_notes(path, updated)
    except (OSError, ValueError, IndexError) as error:
        report.update(event="meta_notes_failed", error=str(error))
    record(report)


def _batch_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stage_verifier(project, task, destination, legacy_root, batch_dir):
    if "task_name" in task:
        verifier = task["verifier"]
        source = registry_entry(batch_dir, "verifiers", verifier, "verifier")
        if source.resolve() != source or not source.is_dir():
            raise ValueError(f"Missing or invalid verifier snapshot for task {task['task_name']}.")
        checked_tree(source)
        shutil.copytree(source, destination)
        return {"name": verifier, "revision": task["verifier_revision"], "command": task["verifier_command"]}

    # Pre-task-registry batches may have only a workspace and its legacy binding.
    workspace = task.get("workspace_name") or task["id"]
    if legacy_root is None:
        verifier = task.get("verifier")
        if "verifier" not in task:
            try:
                _, metadata = registered_workspace(project, workspace)
            except ValueError:
                metadata = {}
            verifier = metadata.get("verifier")
        if verifier:
            return copy_verifier(project, verifier, destination)
        legacy_root = project / "benchmarks" / "workbuddy-code-v1.0-shortlist"

    root = legacy_root.resolve()
    path = (root / workspace / "tests" / "verifier.py").resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"No verifier bound to workspace {workspace}. Supply the legacy --verifiers directory.")
    destination.mkdir()
    shutil.copyfile(path, destination / "verifier.py")
    return None


def _read_score(logs, exit_code, *, legacy):
    path = logs / ("reward.json" if legacy else "score.json")
    if not path.is_file():
        raise ValueError(f"Verifier exited {exit_code} without {path.name}.")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain a JSON object.")
    if legacy:
        score = float(data["overall"])
        if not math.isfinite(score) or not 0 <= score <= 1:
            raise ValueError("Legacy verifier reported an invalid overall score.")
        return {"score": score, "passed": data.get("tests_passed"), "total": data.get("tests_total"),
                "failures": [test["name"] for test in data.get("tests", []) if not test["passed"]]}

    score = data.get("score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
        raise ValueError("score.json must contain a finite numeric 'score'.")
    json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    details = {key: value for key, value in data.items() if key != "score"}
    return {"score": score, **({"details": details} if details else {})}


def verify_batch(backend, path, verifiers=None, *, on_docker=None):
    project = backend.project
    path = path.resolve(strict=True)
    trace_root = (project / "traces").resolve()
    if path.name != "batch.json" or path.parent.parent != trace_root:
        raise ValueError("Select a batch.json under the project traces directory.")
    batch = json.loads(path.read_text(encoding="utf-8-sig"))
    if batch.get("status") != "finished" or not batch.get("tasks"):
        raise ValueError("Select a finished batch with at least one task.")
    if verifiers is not None and any("task_name" in entry for entry in batch["tasks"]):
        raise ValueError("--verifiers applies only to legacy batches. This batch has task-bound verifier snapshots.")
    runs = (project / "workspace-runs").resolve()

    output = path.parent / f"verify_{datetime.now():%Y%m%d-%H%M%S%f}"
    output.mkdir()
    results = []
    for index, entry in enumerate(batch["tasks"], 1):
        result = {"id": entry["id"], "execution_status": entry["status"]}

        def container_status(status):
            if on_docker is not None:
                on_docker(entry["id"], status)

        logs = output / f"task-{index:03d}"
        logs.mkdir()
        if not entry.get("workspace") or entry["status"] != "completed":
            result.update(status="unscored", error="Executor did not complete this task.")
            results.append(result)
            continue
        try:
            source = Path(entry["workspace"]).resolve(strict=True)
            if source.parent != runs or not source.is_dir():
                raise ValueError(f"Evaluation workspace must be a registered run copy: {source}")
            checked_tree(source)
            with TemporaryDirectory(prefix="rsi-docker-check-") as temporary:
                staging = Path(temporary)
                workspace = staging / "workspace"
                scripts = staging / "verifier"
                metadata = _stage_verifier(project, entry, scripts, verifiers, path.parent)
                shutil.copytree(source, workspace)
                options = {}
                if metadata is not None:
                    result["verifier"] = {key: metadata[key] for key in ("name", "revision")}
                    options["command"] = metadata["command"]
                check = backend.grade(workspace, scripts, logs, on_container=container_status, **options)
            checked_tree(logs)
            (logs / "verifier.log").write_text(check.stdout + check.stderr, encoding="utf-8")
            score = _read_score(logs, check.returncode, legacy=metadata is None)
            if metadata is None:
                (logs / "score.json").write_text(json.dumps(score, ensure_ascii=False, indent=2, allow_nan=False)
                                                  + "\n", encoding="utf-8")
            result.update(status="scored", **score)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, OverflowError) as error:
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
