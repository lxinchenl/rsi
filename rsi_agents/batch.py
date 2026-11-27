"""Run a manifest of independent workspaces and stage its trace index for Meta."""

import json
import os
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from threading import Lock

from rsi_workspaces import registered_workspace

from .trace import version_info


def _read_tasks(manifest, project):
    entries = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if not isinstance(entries, list) or not entries:
        raise ValueError("The task manifest must be a non-empty JSON array.")
    tasks = []
    ids = set()
    for position, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise ValueError(f"Task {position} must be an object.")
        task_id = entry.get("id", f"task-{position:03d}")
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id):
            raise ValueError(f"Task {position} has an invalid id.")
        if task_id.casefold() in ids:
            raise ValueError(f"Duplicate task id: {task_id}")
        name, prompt = entry.get("workspace"), entry.get("prompt")
        if not isinstance(name, str) or not name.strip() or not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"Task {task_id} must have a registered workspace name and a non-empty prompt.")
        try:
            _, metadata = registered_workspace(project, name)
        except ValueError as error:
            raise ValueError(f"Task {task_id}: {error}") from error
        ids.add(task_id.casefold())
        tasks.append((task_id, metadata["name"], prompt))
    return tasks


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


def _run_task(execute, workspace, prompt, turns, index_dir, progress, on_status, on_docker=None):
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


def run_batch(manifest, jobs=2, turns=16, *, on_update=None, execute=None, project=None,
              version=None, cancel=None, docker_info=None):
    if execute is None:
        from .executor import execute
    if project is None or version is None:
        project, version, _ = version_info(Path(__file__).resolve().parent)
    if jobs < 1 or turns < 1:
        raise ValueError("The job count and turn budget must be positive.")
    manifest = manifest.resolve(strict=True)
    tasks = _read_tasks(manifest, project)
    index_path = _new_index(project)
    entries = [{"id": task_id, "workspace_name": workspace, "workspace": None, "status": "pending", "trace": None}
               for task_id, workspace, _ in tasks]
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
                for (task_id, workspace, prompt), entry in zip(tasks, entries):
                    future = pool.submit(
                        _run_task, execute, workspace, prompt, turns, index_path.parent, task_logger(entry),
                        lambda entry=entry, **fields: update_task(entry, **fields),
                        docker_logger(entry) if docker_info is not None else None,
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
