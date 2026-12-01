"""Run a manifest of independent workspaces and stage its trace index for Meta."""

import json
import os
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from .trace import version_info


def _read_tasks(selection, project):
    from rsi_tasks import resolve_tasks

    if isinstance(selection, list) and len(selection) == 1 and isinstance(selection[0], str):
        candidate = Path(selection[0])
        if candidate.suffix.lower() == ".json" and candidate.is_file():
            # Old CLI accepted --tasks path.json. Prefer a registered task with that literal name.
            from rsi_tasks import list_tasks
            if all(item["name"].casefold() != selection[0].casefold() for item in list_tasks(project)):
                selection = candidate
    if isinstance(selection, Path):
        selection = json.loads(selection.read_text(encoding="utf-8-sig"))
        if isinstance(selection, list) and selection and all(isinstance(item, dict) for item in selection):
            names = [item.get("id", f"task-{i:03d}") for i, item in enumerate(selection, 1)]
            tasks = resolve_tasks(project, names)
            for item, task in zip(selection, tasks):
                if item.get("prompt") != task["prompt"] or str(item.get("workspace")).casefold() != task["workspace"].casefold():
                    raise ValueError(f"Old manifest differs from registered task {task['name']}. Select it by name or edit it first.")
            return tasks
    return resolve_tasks(project, selection)


def _new_index(project):
    root = project / "traces"
    root.mkdir(parents=True, exist_ok=True)
    while True:
        folder = root / f"batch_{datetime.now():%Y%m%d-%H%M%S%f}"
        try:
            folder.mkdir()
            return folder / "batch.json"
        except FileExistsError:
            continue


def _save_index(path, index):
    staging = path.with_suffix(".tmp")
    staging.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    staging.replace(path)


def _usage(path):
    calls = 0
    compactions = 0
    tokens = None
    with path.open(encoding="utf-8") as handle:
        workspace = json.loads(handle.readline())["workspace"]
        for line in handle:
            event = json.loads(line)
            compacted = event.get("event") == "context_compaction"
            if "message" in event or compacted:
                calls += 1
                compactions += compacted
                reported = (event.get("usage") or {}).get("total_tokens")
                if isinstance(reported, int):
                    tokens = (tokens or 0) + reported
    return {"workspace": workspace, "model_calls": calls, "compaction_calls": compactions,
            "reported_tokens": tokens}


def _run_task(execute, workspace, prompt, turns, index_dir, progress, on_status, on_docker=None, on_directories=None):
    trace = None

    def remember_trace(path):
        nonlocal trace
        trace = path
        on_status(trace=Path(os.path.relpath(path, index_dir)).as_posix())

    result = {"status": "completed"}
    try:
        on_status(status="running")
        callbacks = {"on_start": remember_trace, "show_progress": progress}
        if on_docker is not None:
            callbacks["on_docker"] = on_docker
        if on_directories is not None:
            callbacks["on_directories"] = on_directories
        execute(prompt, workspace, turns, **callbacks)
    except Exception as error:
        result.update(status="failed", error=f"{type(error).__name__}: {error}")
    if trace is not None:
        result["trace"] = Path(os.path.relpath(trace, index_dir)).as_posix()
        try:
            result.update(_usage(trace))
        except (OSError, ValueError) as error:
            result["trace_error"] = str(error)
    return result


def run_batch(manifest, jobs=2, turns=16, *, on_update=None, on_directories=None, execute=None, project=None,
              version=None, cancel=None, docker_info=None):
    if execute is None:
        from .executor import execute
    if project is None or version is None:
        project, version, _ = version_info(Path(__file__).resolve().parent)
    if jobs < 1 or turns < 1:
        raise ValueError("The job count and turn budget must be positive.")
    tasks = _read_tasks(manifest, project)
    entries = []
    from rsi_verifiers import copy_verifier

    # Stage every grader before publishing the batch or starting an executor.
    trace_root = project / "traces"
    trace_root.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=trace_root, prefix=".batch-") as temporary:
        snapshots = Path(temporary) / "verifiers"
        snapshots.mkdir()
        graders = {}
        for task in tasks:
            verifier = task["verifier"]
            if verifier not in graders:
                graders[verifier] = copy_verifier(project, verifier, snapshots / verifier.casefold())
            grader = graders[verifier]
            entries.append({"id": task["name"], "task_name": task["name"], "prompt": task["prompt"],
                            "workspace_name": task["workspace"], "workspace": None,
                            "verifier": verifier, "verifier_revision": grader["revision"],
                            "verifier_command": grader["command"], "status": "pending", "trace": None})
        index_path = _new_index(project)
        snapshots.rename(index_path.parent / "verifiers")
    index = {"version": version, "status": "running", "tasks": entries}
    if docker_info is not None:
        index["docker"] = docker_info
        for entry in entries:
            entry["docker"] = {"status": "queued"}
    index_lock = Lock()

    def publish():
        _save_index(index_path, index)
        if on_update is not None:
            on_update(index_path, index)

    def update_task(entry, **fields):
        with index_lock:
            entry.update(fields)
            publish()

    publish()
    workers = min(jobs, len(tasks))
    print(f"Batch {index_path} · {len(tasks)} tasks · {workers} workers", file=sys.stderr, flush=True)
    progress_lock = Lock()

    def log(message):
        with progress_lock:
            sys.stderr.write(message + "\n")
            sys.stderr.flush()

    def task_logger(entry):
        def progress(turn, budget, message):
            log(f"[{entry['id']}] [{turn}/{budget}] {message}")
            if on_update is not None and message in {"请求模型", "压缩上下文"}:
                update_task(entry, turn=turn, turn_budget=budget, phase=message)

        return progress

    def finish(future, entry):
        update_task(entry, **future.result())
        log(f"[{entry['id']}] {entry['status']}")

    def docker_logger(entry):
        from rsi_console import docker_status_text

        def report(state):
            log(f"[{entry['id']}] [Docker] {docker_status_text(state)}")
            update_task(entry, docker=state)

        return report

    futures = {}
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            try:
                for entry in entries:
                    future = pool.submit(
                        _run_task, execute, entry["workspace_name"], entry["prompt"], turns, index_path.parent, task_logger(entry),
                        lambda entry=entry, **fields: update_task(entry, **fields),
                        docker_logger(entry) if docker_info is not None else None,
                        partial(on_directories, entry["id"]) if on_directories is not None else None,
                    )
                    futures[future] = entry
                for future in as_completed(futures):
                    finish(future, futures[future])
            except KeyboardInterrupt:
                if cancel is not None:
                    cancel()
                for future in futures:
                    future.cancel()
                raise
    except KeyboardInterrupt:
        for future, entry in futures.items():
            if entry["status"] not in {"pending", "running"}:
                continue
            if future.cancelled():
                entry["status"] = "cancelled"
            else:
                entry.update(future.result())
        for entry in entries:
            if entry["status"] == "pending":
                entry["status"] = "cancelled"
        index["status"] = "interrupted"
        publish()
        raise

    index["status"] = "finished"
    publish()
    return index_path, all(entry["status"] == "completed" for entry in entries)


def stage_batch(index_path, project, parent, workspace):
    index_path = index_path.resolve(strict=True)
    index = json.loads(index_path.read_text(encoding="utf-8-sig"))
    if not isinstance(index, dict) or not isinstance(index.get("tasks"), list) or not index["tasks"]:
        raise ValueError("Expected a batch.json with task entries.")
    if index.get("version") != parent:
        raise ValueError(f"Batch version {index.get('version')!r} does not match selected version {parent!r}.")
    if index.get("status") not in {"finished", "interrupted"}:
        raise ValueError("Select a batch whose execution has finished.")
    trace_root = (project / "traces").resolve()
    destination = workspace / "inputs" / "executor-batch"
    destination.mkdir(parents=True)
    for entry in index["tasks"]:
        if not isinstance(entry, dict):
            raise ValueError("Invalid task entry in batch.json.")
        reference = entry.get("trace")
        if reference is None:
            continue
        if not isinstance(reference, str) or not reference:
            raise ValueError("Invalid trace reference in batch.json.")
        trace = (index_path.parent / reference).resolve(strict=True)
        if trace.parent != trace_root or not trace.is_file() or not re.fullmatch(r"round_\d+_executor_.+\.jsonl", trace.name):
            raise ValueError(f"Expected an Executor trace under {trace_root}: {trace}")
        with trace.open(encoding="utf-8") as handle:
            header = json.loads(handle.readline())
        if header.get("agent") != "executor" or header.get("version") != parent:
            raise ValueError(f"Trace version does not match selected version {parent!r}: {trace}")
        shutil.copy2(trace, destination / trace.name)
        entry["trace"] = trace.name
    staged = destination / "batch.json"
    _save_index(staged, index)
    return staged
