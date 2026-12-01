"""Keep registered workspace snapshots separate from Executor run directories."""

import json
import os
import re
import shutil
import stat
from contextlib import contextmanager
from datetime import datetime
from errno import EACCES, EAGAIN
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep


@contextmanager
def _registry_lock(repo):
    with (repo / ".lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (EACCES, EAGAIN):
                        raise
                    sleep(0.05)
            try:
                yield
            finally:
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
            yield


def _retry_windows(operation, target):
    for attempt in range(4):
        try:
            operation(target)
            return
        except OSError as error:
            # Windows scanners can briefly hold a new file or directory open.
            if getattr(error, "winerror", None) not in (5, 32) or attempt == 3:
                raise
            sleep(0.05 * (attempt + 1))


def registry_entry(project, repository, name, kind):
    if (not isinstance(name, str) or not re.fullmatch(r"[\w][\w.-]*", name)
            or name.endswith(".") or re.fullmatch(r"CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]",
                                                    name.split(".")[0], re.I)):
        raise ValueError(f"Use a {kind} name made of letters, digits, ., _ or - (not a Windows device name).")
    return project / repository / name.casefold()


def _entry(project, name):
    return registry_entry(project, "workspace-repo", name, "workspace")


def _copy_workspace(source, target, *, skip=(), checkout=False, dirs_exist_ok=False):
    def inspect(directory, names):
        skipped = []
        for name in names:
            path = Path(directory) / name
            if path in skip:
                skipped.append(name)
                continue
            info = path.lstat()
            if (stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_reparse_tag", None) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)):
                resolved = path.resolve(strict=True)
                if (not resolved.is_relative_to(source) or Path(directory).resolve().is_relative_to(resolved)
                        or any(resolved.is_relative_to(excluded) or excluded.is_relative_to(resolved)
                               for excluded in skip)):
                    raise ValueError(f"Workspace link escapes its snapshot or creates a loop: {path}")
            if checkout and name.casefold() == ".git" and path.is_file():
                # Worktree/submodule gitfiles can point to metadata outside the copy.
                skipped.append(name)
        return skipped

    shutil.copytree(source, target, ignore=inspect, dirs_exist_ok=dirs_exist_ok)


def register_workspace(project, name, source, description=""):
    entry = _entry(project, name)
    if entry.exists():
        raise FileExistsError(f"Workspace already registered: {name}")
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise ValueError(f"Workspace source must be a directory: {source}")
    repo = entry.parent.resolve()
    runs = (project / "workspace-runs").resolve()
    verifiers = (project / "verifier-repo").resolve()
    tasks = (project / "task-repo").resolve()
    if any(source.is_relative_to(path) for path in (repo, verifiers, tasks)) or source == runs:
        raise ValueError("Register a source folder or an individual run outside the registries.")

    repo.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=repo, prefix=".register-") as temporary:
        staging = Path(temporary) / "entry"
        staging.mkdir()
        _copy_workspace(source, staging / "snapshot", skip=(repo, runs, verifiers, tasks))
        metadata = {"name": name, "description": description,
                    "registered_at": datetime.now().astimezone().isoformat()}
        _write_metadata(staging / "workspace.json", metadata)
        with _registry_lock(repo):
            if entry.exists():
                raise FileExistsError(f"Workspace already registered: {name}")
            _retry_windows(staging.rename, entry)
    return entry


def _write_metadata(path, metadata):
    path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _read_workspace(entry, name):
    if (entry.resolve() != entry.parent.resolve() / entry.name
            or not (entry / "snapshot").is_dir() or not (entry / "workspace.json").is_file()):
        raise ValueError(f"Workspace is not registered: {name}. Use 'rsi.py workspace add' first.")
    return entry, json.loads((entry / "workspace.json").read_text(encoding="utf-8"))


def registered_workspace(project, name):
    entry = _entry(project, name)
    if not entry.parent.is_dir():
        return _read_workspace(entry, name)
    with _registry_lock(entry.parent):
        return _read_workspace(entry, name)


def list_workspaces(project):
    repo = project / "workspace-repo"
    if not repo.exists():
        return []
    from rsi_tasks import bound_tasks, list_tasks

    with _registry_lock(repo):
        workspaces = [_read_workspace(entry, entry.name)[1] for entry in sorted(repo.iterdir())
                      if entry.is_dir() and not entry.name.startswith(".")]
    tasks = list_tasks(project)
    for workspace in workspaces:
        workspace.pop("verifier", None)  # Retain old bindings on disk for historical batch scoring.
        workspace["tasks"] = bound_tasks(tasks, "workspace", workspace["name"])
    return workspaces


@contextmanager
def _workspace_change(project, name, check_bindings):
    from rsi_tasks import bound_tasks, locked_tasks

    with locked_tasks(project) as (_, records):
        if check_bindings:
            tasks = bound_tasks(records.values(), "workspace", name)
            if tasks:
                raise ValueError(f"Rebind these tasks before renaming or removing workspace {name}: {', '.join(tasks)}")
        with _registry_lock(_entry(project, name).parent):
            yield


def edit_workspace(project, name, *, new_name=None, description=None):
    if new_name is None and description is None:
        raise ValueError("Specify --name or --description.")
    entry = _entry(project, name)
    target = _entry(project, new_name) if new_name is not None else entry
    if not entry.parent.is_dir():
        _read_workspace(entry, name)
    with _workspace_change(project, name, target != entry):
        _, metadata = _read_workspace(entry, name)
        renamed = target != entry
        if renamed and target.exists():
            raise FileExistsError(f"Workspace already registered: {new_name}")
        if new_name is not None:
            metadata["name"] = new_name
        if description is not None:
            metadata["description"] = description
        with TemporaryDirectory(dir=entry.parent, prefix=".edit-") as temporary:
            staged = Path(temporary) / "workspace.json"
            _write_metadata(staged, metadata)
            if renamed:
                _retry_windows(entry.rename, target)
            try:
                _retry_windows(staged.replace, target / "workspace.json")
            except BaseException:
                if renamed and staged.exists():
                    _retry_windows(target.rename, entry)
                raise
    return metadata


def remove_workspace(project, name):
    entry = _entry(project, name)
    if not entry.parent.is_dir():
        _read_workspace(entry, name)
    with TemporaryDirectory(dir=entry.parent, prefix=".remove-") as temporary:
        trash = Path(temporary).resolve(strict=True)
        if trash.parent != entry.parent.resolve():
            raise ValueError("Workspace removal must stay inside the workspace repository.")
        with _workspace_change(project, name, True):
            _, metadata = _read_workspace(entry, name)
            _retry_windows(entry.rename, trash / "snapshot-entry")
    return metadata["name"]


def checkout_workspace(project, name, number):
    entry = _entry(project, name)
    if not entry.parent.is_dir():
        _read_workspace(entry, name)
    with _registry_lock(entry.parent):
        _, metadata = _read_workspace(entry, name)
        workspace = _checkout(project, entry / "snapshot", metadata["name"], number)
    return metadata["name"], workspace


def _checkout(project, snapshot, name, number):
    runs = (project / "workspace-runs").resolve()
    runs.mkdir(parents=True, exist_ok=True)
    while True:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S%f")
        workspace = runs / f"{name}_round_{number}_executor_{timestamp}"
        try:
            workspace.mkdir()
            break
        except FileExistsError:
            continue
    try:
        _copy_workspace(snapshot, workspace, checkout=True, dirs_exist_ok=True)
    except BaseException:
        if workspace.resolve().parent == runs:
            shutil.rmtree(workspace, ignore_errors=True)
        raise
    return workspace
