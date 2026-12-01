"""Store standalone verifier bundles and their commands."""

import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from rsi_docker import checked_tree
from rsi_workspaces import _registry_lock, _retry_windows, _write_metadata, registry_entry


def _entry(project, name):
    return registry_entry(project, "verifier-repo", name, "verifier")


def _read(entry, name):
    metadata_path = entry / "verifier.json"
    if entry.resolve() != entry.parent.resolve() / entry.name or not metadata_path.is_file():
        raise ValueError(f"Verifier is not registered: {name}. Use 'rsi.py verifier add' first.")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    bundle = metadata.get("bundle") if isinstance(metadata, dict) else None
    if not isinstance(bundle, str) or not re.fullmatch(r"bundle-[0-9a-f]{32}", bundle) or not (entry / bundle).is_dir():
        raise ValueError(f"Verifier bundle is missing or invalid: {name}.")
    return entry, metadata


def registered_verifier(project, name):
    entry = _entry(project, name)
    if not entry.parent.is_dir():
        return _read(entry, name)
    with _registry_lock(entry.parent):
        return _read(entry, name)


def list_verifiers(project):
    repo = project / "verifier-repo"
    if not repo.is_dir():
        return []
    with _registry_lock(repo):
        verifiers = [_read(entry, entry.name)[1] for entry in sorted(repo.iterdir())
                     if entry.is_dir() and not entry.name.startswith(".")]
    from rsi_tasks import bound_tasks, list_tasks

    tasks = list_tasks(project)
    return [{**item, "tasks": bound_tasks(tasks, "verifier", item["name"])} for item in verifiers]


def copy_verifier(project, name, destination):
    entry = _entry(project, name)
    if not entry.parent.is_dir():
        _read(entry, name)
    with _registry_lock(entry.parent):
        _, metadata = _read(entry, name)
        bundle = entry / metadata["bundle"]
        checked_tree(bundle)
        shutil.copytree(bundle, destination)
    return metadata


def _copy_source(source, bundle, repo):
    source = source.resolve(strict=True)
    if source.is_relative_to(repo) or repo.is_relative_to(source):
        raise ValueError("Use a verifier source outside the verifier repository.")
    checked_tree(source)
    if source.is_dir():
        shutil.copytree(source, bundle)
        return "verifier.py"
    bundle.mkdir()
    shutil.copy2(source, bundle / source.name)
    return source.name


def _default_command(bundle, entrypoint):
    interpreters = {".py": "python", ".sh": "sh"}
    interpreter = interpreters.get(Path(entrypoint).suffix.lower())
    if interpreter is None or not (bundle / entrypoint).is_file():
        raise ValueError("Use a Python or shell script, a folder with verifier.py, or specify --command.")
    return [interpreter, f"/verifier/{entrypoint}"]


def save_verifier(project, name, source=None, *, description=None, command=None, update=False):
    if command is not None and (not command or any(not isinstance(part, str) or "\0" in part for part in command)
                                or not command[0].strip()):
        raise ValueError("--command must contain a program followed by its arguments.")
    if not update and source is None:
        raise ValueError("A source file or folder is required when registering a verifier.")
    if update and source is None and description is None and command is None:
        raise ValueError("Specify a new source, --description, or --command.")
    entry = _entry(project, name)
    repo = entry.parent.resolve()
    repo.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=repo, prefix=".verifier-") as temporary, _registry_lock(repo):
        now = datetime.now().astimezone().isoformat()
        if update:
            _, metadata = _read(entry, name)
            metadata["updated_at"] = now
        else:
            if entry.exists():
                raise FileExistsError(f"Verifier already registered: {name}")
            metadata = {"name": name, "description": "", "registered_at": now}
        if description is not None:
            metadata["description"] = description

        previous_bundle = metadata.get("bundle")
        staging = Path(temporary) / "entry"
        staging.mkdir()
        if source is not None or command is not None:
            metadata["revision"] = uuid4().hex
        if source is not None:
            metadata["bundle"] = f"bundle-{metadata['revision']}"
            bundle = staging / metadata["bundle"]
            entrypoint = _copy_source(source, bundle, repo)
            if command is None and not metadata.get("custom_command"):
                metadata["command"] = _default_command(bundle, entrypoint)
        if command is not None:
            metadata.update(command=list(command), custom_command=True)
        staged_metadata = staging / "verifier.json"
        _write_metadata(staged_metadata, metadata)
        if not update:
            _retry_windows(staging.rename, entry)
        else:
            if source is not None:
                _retry_windows(bundle.rename, entry / bundle.name)
            try:
                _retry_windows(staged_metadata.replace, entry / "verifier.json")
            except BaseException:
                if source is not None:
                    try:
                        _retry_windows((entry / bundle.name).rename, bundle)
                    except OSError:
                        pass  # An unreferenced bundle can remain if a scanner holds it open.
                raise
            if source is not None:
                # Publish the new pointer before retiring the previous bundle.
                try:
                    _retry_windows((entry / previous_bundle).rename, staging / previous_bundle)
                except OSError:
                    pass  # The current registration is already complete.
    return metadata
