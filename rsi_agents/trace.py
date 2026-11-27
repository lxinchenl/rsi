"""Persistent JSONL traces and direct-parent evidence lookup."""

import json
import re
import sys
from collections import deque
from datetime import datetime


def version_info(package):
    version_dir = package.parent
    metadata_path = version_dir / "version.json"
    if not metadata_path.is_file():
        return version_dir, "initial", {}
    metadata = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
    project = version_dir.parent.parent if version_dir.parent.name == "candidates" else version_dir
    return project, version_dir.name, metadata


def round_number(version, fallback=0):
    match = re.fullmatch(r"round[-_](\d+)", version)
    return int(match[1]) if match else fallback


class RunTrace:
    def __init__(self, project, version, number, role, **details):
        self.directory = project / "traces"
        self.prefix = f"round_{number}_{role}"
        self.details = {"version": version, "round": number, "agent": role, **details}

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        while True:
            now = datetime.now().astimezone()
            self.path = self.directory / f"{self.prefix}_{now:%Y%m%d-%H%M%S%f}.jsonl"
            try:
                self.handle = self.path.open("x", encoding="utf-8")
                break
            except FileExistsError:
                continue
        try:
            self.record({"event": "run_started", "timestamp": now.isoformat(), **self.details})
            sys.stderr.write(f"Trace {self.path}\n")
            sys.stderr.flush()
        except BaseException:
            self.handle.close()
            raise
        return self

    def record(self, event):
        self.handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        self.handle.flush()

    def __exit__(self, exc_type, error, traceback):
        try:
            event = {
                "event": "run_finished",
                "timestamp": datetime.now().astimezone().isoformat(),
                "status": "completed" if error is None else "failed",
            }
            if error is not None:
                event.update(error_type=exc_type.__name__, error=str(error))
            self.record(event)
        finally:
            self.handle.close()


def latest_executor_trace(project, version, number):
    traces = (project / "traces").glob(f"round_{number}_executor_*.jsonl")
    for path in sorted(traces, reverse=True):
        try:
            with path.open(encoding="utf-8") as handle:
                start = json.loads(handle.readline())
                if start.get("version") != version or start.get("agent") != "executor":
                    continue
                tail = deque(handle, maxlen=1)
            if tail:
                end = json.loads(tail[0])
                if end.get("event") == "run_finished" and end.get("status") == "completed":
                    return path
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
            continue
    return None
