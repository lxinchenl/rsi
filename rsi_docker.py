"""Trusted Docker launcher and model relay for RSI worker processes."""

import csv
import hashlib
import io
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import sys
from collections import deque
from http.client import IncompleteRead
from pathlib import Path
from queue import Empty, Full, Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from urllib.error import HTTPError, URLError
from uuid import uuid4

from rsi_agents.runtime import MODEL_REQUEST_TIMEOUT


MAX_FRAME = 8 * 1024 * 1024
CONTAINER_CPUS = 1
CONTAINER_MEMORY = 1024 ** 3
STOP = object()
MODEL_RETRY_DELAYS = (1, 2, 4)
MODEL_RELAY_TIMEOUT = MODEL_REQUEST_TIMEOUT * (1 + len(MODEL_RETRY_DELAYS)) + sum(MODEL_RETRY_DELAYS) + 5


def transient_model_error(error):
    if isinstance(error, HTTPError):
        return None
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, (IncompleteRead, ConnectionError, TimeoutError, ssl.SSLEOFError)):
        return reason
    if isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_AGAIN:
        return reason
    return None


def checked_tree(root):
    """Reject host-followable links and special files at a container boundary."""
    pending = [root]
    while pending:
        path = pending.pop()
        info = path.lstat()
        reparse = getattr(info, "st_reparse_tag", None)
        if stat.S_ISLNK(info.st_mode) or reparse == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1):
            raise ValueError(f"Sandbox inputs and outputs must not contain links: {path}")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError(f"Unsupported sandbox file: {path}")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())


def mount_arg(source, target, read_only):
    value = io.StringIO()
    fields = ["type=bind", f"source={source.resolve(strict=True)}", f"target={target}"]
    if read_only:
        fields.append("readonly")
    csv.writer(value, lineterminator="").writerow(fields)
    return value.getvalue()


class DockerBackend:
    def __init__(self, project):
        self.project = project
        self.docker = shutil.which("docker")
        if not self.docker:
            raise RuntimeError("Docker CLI was not found. Install and start Docker Desktop.")
        self.cancelled = Event()
        engine_format = ('{"os":{{json .OSType}},"version":{{json .ServerVersion}},'
                         '"cpus":{{json .NCPU}},"memory_bytes":{{json .MemTotal}}}')
        try:
            info = self.command("info", "--format", engine_format, timeout=15)
            engine = json.loads(info.stdout) if info.returncode == 0 else {}
        except (subprocess.SubprocessError, OSError, ValueError) as error:
            raise RuntimeError("Docker Linux engine is unavailable. Start Docker Desktop and retry.") from error
        if engine.get("os") != "linux":
            raise RuntimeError("Docker Linux engine is unavailable. Start Docker Desktop in Linux container mode.")
        self.image = self.prepare_image()
        self.info = {**engine, "image": self.image, "container_cpus": CONTAINER_CPUS,
                     "container_memory_bytes": CONTAINER_MEMORY}
        size = self.command("image", "inspect", "--format", "{{.Size}}", self.image).stdout.strip()
        if size.isdigit():
            self.info["image_bytes"] = int(size)

    def command(self, *arguments, timeout=30):
        return subprocess.run([self.docker, *arguments], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)

    def prepare_image(self):
        files = [self.project / "docker" / name for name in ("Dockerfile", "worker.py")]
        files.append(self.project / "rsi_workspaces.py")
        fingerprint = hashlib.sha256(b"\0".join(file.read_bytes() for file in files)).hexdigest()[:16]
        image = f"rsi-worker:{fingerprint}"
        if self.command("image", "inspect", image).returncode == 0:
            return image
        print(f"[Docker] Building worker image {image}", file=sys.stderr, flush=True)
        with TemporaryDirectory(prefix="rsi-docker-build-") as directory:
            for file in files:
                shutil.copy2(file, Path(directory) / file.name)
            try:
                build = self.command("build", "--tag", image, directory, timeout=600)
            except subprocess.TimeoutExpired as error:
                raise RuntimeError("Docker worker image build timed out.") from error
        if build.returncode:
            message = (build.stderr.strip() or build.stdout.strip())[-2500:]
            raise RuntimeError(f"Docker worker image build failed. {message}")
        return image

    def run_args(self, name, mounts):
        args = [self.docker, "run", "--rm", "--name", name, "--network", "none", "--read-only",
                "--user", "10001:10001", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit", "128", "--memory", str(CONTAINER_MEMORY), "--cpus", str(CONTAINER_CPUS),
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=128m"]
        for variable in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            args.extend(["--env", f"{variable}="])
        args.extend(["--env", "NO_PROXY=127.0.0.1,localhost", "--env", "no_proxy=127.0.0.1,localhost"])
        for source, target, read_only in mounts:
            checked_tree(source)
            args.extend(["--mount", mount_arg(source, target, read_only)])
        return args

    def remove(self, name):
        try:
            result = self.command("rm", "-f", name, timeout=12)
            return result.returncode == 0 or "no such container" in result.stderr.lower()
        except (OSError, subprocess.SubprocessError):
            return False

    def request_model(self, request, call, deadline, record):
        from rsi_agents.runtime import chat

        max_retries = len(MODEL_RETRY_DELAYS)
        for attempt in range(max_retries + 1):
            remaining = deadline - monotonic()
            if self.cancelled.is_set() or remaining <= 0:
                raise RuntimeError("Docker worker cancelled or exceeded its time limit.")
            try:
                return chat(request["messages"], request.get("tools", []), timeout=min(MODEL_REQUEST_TIMEOUT, remaining))
            except (OSError, IncompleteRead) as error:
                reason = transient_model_error(error)
                if reason is None:
                    raise
                if attempt == max_retries or monotonic() + MODEL_RETRY_DELAYS[attempt] >= deadline:
                    count = attempt + 1
                    raise RuntimeError(f"Model request failed after {count} attempt(s): {type(reason).__name__}: {reason}") from error
                delay = MODEL_RETRY_DELAYS[attempt]
                record({"event": "model_retry", "model_call": call, "retry": attempt + 1,
                        "max_retries": max_retries, "delay_seconds": delay, "error_type": type(reason).__name__})
                if self.cancelled.wait(delay):
                    raise RuntimeError("Docker worker cancelled during model retry.") from error

    def run_agent(self, job, mounts, record, progress, *, on_container=None, on_directories=None,
                  on_notes_start=None, on_notes_result=None):
        name = "rsi-" + uuid4().hex
        args = self.run_args(name, mounts) + ["-i", self.image]
        deadline = monotonic() + max(180, job["turns"] * 150)
        frames = Queue(maxsize=32)
        stderr = deque(maxlen=8)
        done = Event()

        def report(status):
            if on_container is not None:
                on_container({"status": status, "container": name})

        def enqueue(item):
            while not done.is_set():
                try:
                    frames.put(item, timeout=0.2)
                    return
                except Full:
                    continue

        def read_frames(pipe):
            try:
                while line := pipe.readline(MAX_FRAME + 1):
                    if len(line) > MAX_FRAME:
                        raise ValueError("Worker sent an oversized message.")
                    frame = json.loads(line)
                    if not isinstance(frame, dict):
                        raise ValueError("Worker sent an invalid message.")
                    if (frame.get("kind") == "directories" and on_directories is not None
                            and isinstance(frame.get("tree"), dict)):
                        on_directories(frame["tree"])
                    else:
                        enqueue(frame)
            except (OSError, ValueError) as error:
                enqueue(error)
            finally:
                enqueue(STOP)

        def drain_errors(pipe):
            while chunk := pipe.read(1024):
                stderr.append(chunk)

        report("starting")
        try:
            process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       encoding="utf-8", errors="replace")
        except OSError:
            report("startup_failed")
            raise
        calls = 0
        phase_calls = 0
        phase_budget = job["turns"]
        summary = None
        notes = None
        taking_notes = False
        running = False
        try:
            Thread(target=read_frames, args=(process.stdout,), daemon=True).start()
            Thread(target=drain_errors, args=(process.stderr,), daemon=True).start()

            def send(payload):
                process.stdin.write(json.dumps(payload, ensure_ascii=True, allow_nan=False) + "\n")
                process.stdin.flush()

            request = {**job, "model": os.environ.get("RSI_MODEL"), "model_response_timeout": MODEL_RELAY_TIMEOUT}
            if on_directories is not None:
                request["view_roots"] = [target for _, target, _ in mounts] + ["/opt/rsi", "/tmp"]
            send(request)
            while True:
                if self.cancelled.is_set() or monotonic() >= deadline:
                    raise RuntimeError("Docker worker cancelled or exceeded its time limit.")
                try:
                    frame = frames.get(timeout=0.2)
                except Empty:
                    continue
                if frame is STOP:
                    break
                if isinstance(frame, Exception):
                    raise frame
                kind = frame.get("kind")
                if not running and kind in {"model", "event", "progress", "result"}:
                    running = True
                    report("running")
                if kind == "model":
                    request = frame.get("request")
                    if not isinstance(request, dict) or not isinstance(request.get("messages"), list) \
                            or not isinstance(request.get("tools", []), list):
                        raise ValueError("Worker sent an invalid model request.")
                    if phase_calls >= phase_budget:
                        raise RuntimeError("Docker worker exceeded its model call budget.")
                    phase_calls += 1
                    calls += 1
                    try:
                        message, usage = self.request_model(request, calls, deadline, record)
                        send({"message": message, "usage": usage})
                    except (OSError, RuntimeError, ValueError) as error:
                        if not taking_notes or self.cancelled.is_set():
                            raise
                        send({"error": str(error)})
                elif kind == "notes_start" and not taking_notes and on_notes_start is not None:
                    if not isinstance(frame.get("changed"), bool) or not isinstance(frame.get("summary"), str):
                        raise ValueError("Worker sent an invalid notebook request.")
                    phase_budget = job["notes_turns"]
                    phase_calls = 0
                    taking_notes = True
                    try:
                        response = on_notes_start(frame["changed"], frame["summary"])
                    except (OSError, ValueError) as error:
                        response = {"error": str(error)}
                    deadline = monotonic() + max(180, phase_budget * 150)
                    send(response)
                elif kind == "event" and isinstance(frame.get("event"), dict):
                    event = frame["event"]
                    if event.get("event") not in {"run_started", "run_finished", "docker_status", "meta_memory_saved",
                                                 "meta_notes_started", "meta_notes_saved", "meta_notes_failed", "model_retry"}:
                        record(event)
                elif kind == "progress":
                    turn, budget, message = frame.get("turn"), frame.get("budget"), frame.get("message")
                    if isinstance(turn, int) and isinstance(budget, int) and isinstance(message, str) and progress:
                        progress(turn, budget, message)
                elif kind == "result" and isinstance(frame.get("text"), str):
                    summary = frame["text"]
                    notes = frame.get("notes")
                elif kind == "error" and isinstance(frame.get("text"), str):
                    raise RuntimeError(frame["text"])
                else:
                    raise ValueError(f"Unknown sandbox message: {kind!r}")
            if process.wait(timeout=10) != 0 or summary is None:
                raise RuntimeError(f"Docker worker did not finish successfully. {''.join(stderr).strip()[-1500:]}")
            if on_notes_result is not None:
                on_notes_result(notes)
            return summary
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("Docker worker did not exit after reporting its result.") from error
        finally:
            done.set()
            removed = True
            if process.poll() is None:
                report("stopping")
                removed = self.remove(name)
                if process.poll() is None:
                    process.kill()
                process.wait()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
            report("cleanup_failed" if not removed else "removed" if running else "startup_failed")

    def grade(self, workspace, verifier_dir, logs, *, command=None, on_container=None):
        name = "rsi-grade-" + uuid4().hex
        mounts = [(workspace, "/workspace", False), (verifier_dir, "/verifier", True), (logs, "/logs", False)]
        args = self.run_args(name, mounts) + [
            "-e", "WORKSPACE=/workspace", "-e", "LOG_DIR=/logs", "-e", "SCORE_PATH=/logs/score.json",
        ]
        if command is None:
            args += ["--entrypoint", "python", self.image, "-X", "utf8", "-B", "/verifier/verifier.py"]
        else:
            args += ["--workdir", "/logs", "--entrypoint", command[0], self.image, *command[1:], "/workspace"]
        def report(status):
            if on_container is not None:
                on_container({"status": status, "container": name})

        report("starting")
        try:
            result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=70)
        except subprocess.TimeoutExpired as error:
            report("stopping")
            report("removed" if self.remove(name) else "cleanup_failed")
            raise RuntimeError("Docker verifier timed out.") from error
        except KeyboardInterrupt:
            report("stopping")
            report("removed" if self.remove(name) else "cleanup_failed")
            raise
        except OSError:
            report("startup_failed")
            raise
        report("startup_failed" if result.returncode in {125, 126, 127} else "removed")
        return result
