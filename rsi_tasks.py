"""Persist task definitions and resolve their workspace and scoring bindings."""

import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from rsi_workspaces import _registry_lock, _retry_windows, _write_metadata, registered_workspace, registry_entry


@contextmanager
def locked_tasks(project):
    repo = project / "task-repo"
    repo.mkdir(parents=True, exist_ok=True)
    with _registry_lock(repo):
        path = repo / "tasks.json"
        records = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        yield path, records


def list_tasks(project):
    with locked_tasks(project) as (_, records):
        return [records[key] for key in sorted(records)]


def bound_tasks(records, field, name):
    return [task["name"] for task in records if task[field].casefold() == name.casefold()]


def resolve_tasks(project, names):
    if not isinstance(names, (list, tuple)) or not names:
        raise ValueError("Supply one or more registered task names.")
    result = []
    seen = set()
    with locked_tasks(project) as (_, records):
        for name in names:
            key = registry_entry(project, "task-repo", name, "task").name
            if key not in records:
                raise ValueError(f"Unknown task: {name}. Use 'rsi.py task add' first.")
            if key in seen:
                raise ValueError(f"Duplicate task: {name}")
            seen.add(key)
            result.append(records[key])
    return result


def save_task(project, name, *, prompt=None, workspace=None, verifier=None, edit=False, new_name=None):
    from rsi_verifiers import registered_verifier

    key = registry_entry(project, "task-repo", name, "task").name
    with locked_tasks(project) as (path, records):
        if edit:
            if key not in records:
                raise ValueError(f"Unknown task: {name}")
            if all(value is None for value in (prompt, workspace, verifier, new_name)):
                raise ValueError("Specify a task field to edit.")
            task = records.pop(key)
        else:
            task = {"name": name}
        if new_name is not None:
            key = registry_entry(project, "task-repo", new_name, "task").name
            task["name"] = new_name
        if key in records:
            raise FileExistsError(f"Task already registered: {task['name']}")
        if prompt is not None:
            task["prompt"] = prompt
        if not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
            raise ValueError("Supply a non-empty task prompt.")
        workspace_name = task.get("workspace") if workspace is None else workspace
        verifier_name = task.get("verifier") if verifier is None else verifier
        task["workspace"] = registered_workspace(project, workspace_name)[1]["name"]
        task["verifier"] = registered_verifier(project, verifier_name)[1]["name"]
        records[key] = task
        with TemporaryDirectory(dir=path.parent) as temporary:
            staged = Path(temporary) / "tasks.json"
            _write_metadata(staged, records)
            _retry_windows(staged.replace, path)
        return task
