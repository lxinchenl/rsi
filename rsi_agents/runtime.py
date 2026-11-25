"""Shared model loop and workspace tools."""

import json
import os
import subprocess
from contextlib import nullcontext
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


OPENAI_URL = "https://api.openai.com/v1"
KEY_NAMES = {"RSI_API_KEY", "OPENAI_API_KEY"}


def chat(messages, tools):
    model = os.environ.get("RSI_MODEL")
    if not model:
        raise RuntimeError("Set RSI_MODEL to your model name.")

    base_url = (os.environ.get("RSI_BASE_URL") or OPENAI_URL).rstrip("/")
    key = os.environ.get("RSI_API_KEY")
    if base_url == OPENAI_URL:
        key = key or os.environ.get("OPENAI_API_KEY")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"

    body = json.dumps({"model": model, "messages": messages, "tools": tools})
    request = Request(
        f"{base_url}/chat/completions", data=body.encode("utf-8"), headers=headers
    )
    try:
        with urlopen(request, timeout=120) as response:
            result = json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"Model request failed (HTTP {error.code} {error.reason}).") from error
    try:
        return result["choices"][0]["message"], result.get("usage")
    except (KeyError, IndexError, TypeError) as error:
        raise RuntimeError("The model endpoint returned no assistant message.") from error


def tool(name, description, properties, required):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


class Workspace:
    def __init__(self, root):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError(f"Workspace must be a directory: {self.root}")

    def _path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root):
            raise ValueError("Use a path inside the workspace.")
        if any(part.casefold() == ".git" for part in path.relative_to(self.root).parts):
            raise ValueError("Use a path inside the workspace, outside .git.")
        return path

    def list_files(self, path="."):
        entries = sorted(self._path(path).iterdir(), key=lambda item: item.name)
        names = [item.name + ("/" if item.is_dir() else "") for item in entries]
        return "\n".join(names[:200] + (["[more entries]"] if len(names) > 200 else []))

    def read_file(self, path, start=1, end=None):
        if start < 1 or (end is not None and end < start):
            raise ValueError("Use a valid 1-based line range.")
        lines = self._path(path).read_text(encoding="utf-8").splitlines()
        stop = min(len(lines), end or start + 199, start + 199)
        excerpt = "\n".join(f"{index + 1:>5} {lines[index]}" for index in range(start - 1, stop))
        if stop < len(lines):
            excerpt += f"\n[Read again starting at line {stop + 1}.]"
        return excerpt

    def edit_file(self, path, new, old=None):
        file = self._path(path)
        if old is None:
            file.parent.mkdir(parents=True, exist_ok=True)
            with file.open("x", encoding="utf-8", newline="") as handle:
                handle.write(new)
            return f"Created {path}."
        with file.open(encoding="utf-8", newline="") as handle:
            source = handle.read()
        if "\r\n" in source:
            old = old.replace("\r\n", "\n").replace("\n", "\r\n")
            new = new.replace("\r\n", "\n").replace("\n", "\r\n")
        if not old or source.count(old) != 1:
            raise ValueError("The old text must occur exactly once. Read the file and retry.")
        file.write_text(source.replace(old, new, 1), encoding="utf-8", newline="")
        return f"Updated {path}."

    def run_command(self, argv):
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            raise ValueError("argv must be a nonempty list of strings.")
        env = {name: value for name, value in os.environ.items() if name.upper() not in KEY_NAMES}
        completed = subprocess.run(
            argv,
            cwd=self.root,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
        )
        return (
            f"Exit code {completed.returncode}\n"
            f"stdout:\n{completed.stdout[-5000:]}\nstderr:\n{completed.stderr[-5000:]}"
        )

    def tools(self, *, commands=False):
        string = {"type": "string"}
        integer = {"type": "integer"}
        entries = [
            (self.list_files, tool("list_files", "List a workspace directory.",
                                   {"path": string}, [])),
            (self.read_file, tool("read_file", "Read a UTF-8 file by 1-based line range.",
                                  {"path": string, "start": integer, "end": integer}, ["path"])),
            (self.edit_file, tool("edit_file", "Replace one exact match. Omit old to create a file.",
                                  {"path": string, "old": string, "new": string}, ["path", "new"])),
        ]
        if commands:
            entries.append((self.run_command, tool(
                "run_command", "Run a program in the workspace. Supply the program and arguments separately.",
                {"argv": {"type": "array", "items": string}}, ["argv"],
            )))
        return entries


def run_agent(system, task, entries, max_turns, trace=None):
    if max_turns < 1:
        raise ValueError("The turn budget must be positive.")
    actions = {spec["function"]["name"]: action for action, spec in entries}
    specs = [spec for _, spec in entries]
    messages = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    trace_context = trace.open("x", encoding="utf-8") if trace else nullcontext()
    with trace_context as log:
        if log:
            log.write(json.dumps(messages[-1], ensure_ascii=False) + "\n")
            log.flush()
        for _ in range(max_turns):
            reply, usage = chat(messages, specs)
            calls = reply.get("tool_calls") or []
            message = {"role": "assistant", "content": reply.get("content")}
            if calls:
                message["tool_calls"] = calls
            messages.append(message)
            if log:
                log.write(json.dumps({"message": message, "usage": usage}, ensure_ascii=False) + "\n")
                log.flush()
            if not calls:
                if not isinstance(message["content"], str) or not message["content"].strip():
                    raise RuntimeError("The model finished without a text response.")
                return message["content"]

            for call in calls:
                function = call["function"]
                try:
                    arguments = json.loads(function["arguments"])
                    output = actions[function["name"]](**arguments)
                except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.TimeoutExpired) as error:
                    output = f"Tool error: {error}"
                tool_message = {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": output[:14000],
                }
                messages.append(tool_message)
                if log:
                    log.write(json.dumps(tool_message, ensure_ascii=False) + "\n")
                    log.flush()
    raise RuntimeError(f"Agent stopped at its {max_turns}-turn budget.")
