"""Shared model loop and workspace tools."""

import json
import os
import platform
import subprocess
import sys
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .context import ContextMemory


OPENAI_URL = "https://api.openai.com/v1"
MODEL_REQUEST_TIMEOUT = 120
KEY_NAMES = {"RSI_API_KEY", "OPENAI_API_KEY"}
COMMAND_STREAM_LIMIT = 5_000
TOOL_OUTPUT_LIMIT = 14_000


def chat(messages, tools, *, timeout=MODEL_REQUEST_TIMEOUT):


    #模型配置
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




    #构建请求
    body = json.dumps({"model": model, "messages": messages, "tools": tools})
    request = Request(
        f"{base_url}/chat/completions", data=body.encode("utf-8"), headers=headers
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.load(response)
            
            
    #提取回复
    except HTTPError as error:
        raise RuntimeError(f"Model request failed (HTTP {error.code} {error.reason}).") from error
    try:
        return result["choices"][0]["message"], result.get("usage")
    except (KeyError, IndexError, TypeError) as error:
        raise RuntimeError("The model endpoint returned no assistant message.") from error

#工具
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


def _truncate_output(output, limit):
    length = len(output)
    if length <= limit:
        return output

    marker = "\n[... {} characters omitted ...]\n"
    # The full length reserves enough digits for any omitted count.
    kept = limit - len(marker.format(length))
    head_end = (kept + 1) // 2
    tail_start = length - kept // 2
    return output[:head_end] + marker.format(tail_start - head_end) + output[tail_start:]


class Workspace:
    def __init__(self, root, *, writable_root=None):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError(f"Workspace must be a directory: {self.root}")
        self.writable_root = writable_root.resolve(strict=True) if writable_root is not None else self.root
        if not self.writable_root.is_relative_to(self.root) or not self.writable_root.is_dir():
            raise ValueError("The writable directory must be inside the workspace.")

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
        if len(names) > 200:
            names = [*names[:100], f"[... {len(names) - 200} entries omitted ...]", *names[-100:]]
        return "\n".join(names)

    def read_file(self, path, start=1, end=None):
        if start < 1 or (end is not None and end < start):
            raise ValueError("Use a valid 1-based line range.")
        lines = self._path(path).read_text(encoding="utf-8").splitlines()
        stop = min(len(lines), end or start + 199, start + 199)
        excerpt = "\n".join(f"{index + 1:>5} {lines[index]}" for index in range(start - 1, stop))
        if stop < len(lines):
            excerpt += f"\n[{len(lines) - stop} more lines follow. Read again starting at line {stop + 1}.]"
        return excerpt

    def edit_file(self, path, new, old=None):
        file = self._path(path)
        if not file.is_relative_to(self.writable_root):
            raise ValueError(f"Edits are limited to {self.writable_root.relative_to(self.root)}.")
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
        stdout = _truncate_output(completed.stdout, COMMAND_STREAM_LIMIT)
        stderr = _truncate_output(completed.stderr, COMMAND_STREAM_LIMIT)
        return f"Exit code {completed.returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}"

    def tools(self, *, commands=False):
        string = {"type": "string"}
        integer = {"type": "integer"}
        entries = [
            (self.list_files, tool("list_files", "List a workspace directory.",
                                   {"path": string}, [])),
            (self.read_file, tool(
                "read_file", "Read up to 200 lines of a UTF-8 file by 1-based line range. "
                "Request a narrower range to recover text omitted from the middle.",
                {"path": string, "start": integer, "end": integer}, ["path"],
            )),
            (self.edit_file, tool("edit_file", "Replace one exact match. Omit old to create a file.",
                                  {"path": string, "old": string, "new": string}, ["path", "new"])),
        ]
        if commands:
            entries.append((self.run_command, tool(
                "run_command", "Run a program in the workspace. Supply the program and arguments separately.",
                {"argv": {"type": "array", "items": string}}, ["argv"],
            )))
        return entries


def print_progress(turn, max_turns, text):
    print(f"[{turn}/{max_turns}] {text}", file=sys.stderr, flush=True)


def progress_preview(text, limit):
    one_line = str(text).replace("\x1b", "").replace("\r", "\\r").replace("\n", "\\n")
    return one_line[:limit] + ("…" if len(one_line) > limit else "")


def agent_request(prefix, memory, turn, max_turns, prepare_messages):
    history = memory.messages(prefix)
    if prepare_messages is not None:
        history = prepare_messages(deepcopy(history))
    remaining = max_turns - turn
    budget = f"Runtime budget: model call {turn} of {max_turns}. Calls left after this response: {remaining}."
    if remaining == 0:
        budget += " This is your last response. Tool calls made now cannot be followed by another model response."
    return [*history, {"role": "user", "content": budget}]


def compact_context(memory, request, call_model, turn, estimated_input, keep):
    event = {
        "event": "context_compaction",
        "timestamp": datetime.now().astimezone().isoformat(),
        "turn": turn,
        "estimated_input_before": estimated_input,
        "older_rounds": len(memory.recent) - keep,
        "kept_rounds": keep,
        "usage": None,
    }
    try:
        reply, usage = call_model(request, [])
        event["usage"] = usage
        memory.observe_usage(request, [], usage)
        if not isinstance(reply, dict):
            raise ValueError("Compaction returned no usable summary.")
        summary = reply.get("content")
        if reply.get("tool_calls") or not isinstance(summary, str) or not summary.strip():
            raise ValueError("Compaction returned no usable summary.")
        summary = summary.strip()
        before = memory.estimate(memory.messages([]), [])
        after = memory.estimate(memory.messages([], proposed_summary=summary, keep=keep), [])
        if after >= before:
            raise ValueError("Compaction did not reduce the working memory.")
    except (OSError, RuntimeError, ValueError) as error:
        return {**event, "status": "failed", "error": str(error)}
    memory.apply_summary(summary, keep)
    return {
        **event,
        "status": "completed",
        "summary": summary,
        "estimated_memory_before": before,
        "estimated_memory_after": after,
    }


def run_agent(system, task, entries, max_turns, *,
              model=None, prepare_messages=None, on_event=None, show_progress=False):
    if max_turns < 1:
        raise ValueError("The turn budget must be positive.")
    actions = {spec["function"]["name"]: action for action, spec in entries}
    if len(actions) != len(entries):
        raise ValueError("Each tool must have a unique name.")
    specs = [spec for _, spec in entries]
    call_model = model if model is not None else chat
    custom_progress = callable(show_progress)
    progress = show_progress if custom_progress else print_progress if show_progress else None
    host = platform.system()
    system += (
        f"\n\nRuntime environment: {host}. The total budget is {max_turns} model calls. "
        "Use the remaining budget to plan tool calls, complete required outputs, and finish with a summary."
    )
    if host == "Windows":
        system += (
            "\nUse Windows-compatible commands and paths. Prefer python to python3 and use "
            "python -X utf8 for Unicode output. Do not assume Unix utilities are installed."
        )
    prefix = [{"role": "system", "content": system}, {"role": "user", "content": task}]
    memory = ContextMemory()

    def record(event):
        if on_event is not None:
            on_event(event)

    record(prefix[-1])
    turn = 1
    while turn <= max_turns:
        request_messages = agent_request(prefix, memory, turn, max_turns, prepare_messages)
        estimated_input = memory.estimate(request_messages, specs)
        over_budget = estimated_input > memory.input_limit
        if (over_budget or estimated_input >= memory.trigger) and turn < max_turns:
            keep = 1 if over_budget else memory.keep
            compact_request = memory.summary_request(task, keep, allow_excerpts=over_budget)
            if compact_request:
                if progress is not None:
                    progress(turn, max_turns, "压缩上下文")
                record(compact_context(memory, compact_request, call_model, turn, estimated_input, keep))
                turn += 1
                request_messages = agent_request(prefix, memory, turn, max_turns, prepare_messages)
                estimated_input = memory.estimate(request_messages, specs)

        if estimated_input > memory.input_limit:
            before = estimated_input

            def fits():
                nonlocal request_messages, estimated_input
                request_messages = agent_request(prefix, memory, turn, max_turns, prepare_messages)
                estimated_input = memory.estimate(request_messages, specs)
                return estimated_input <= memory.input_limit

            recovered = memory.fit(fits)
            record({
                "event": "context_memory_fallback",
                "turn": turn,
                "status": "completed" if recovered else "failed",
                "estimated_input_before": before,
                "estimated_input_after": estimated_input,
                "kept_rounds": len(memory.recent),
            })
            if progress is not None:
                progress(turn, max_turns, "收缩工作记忆")
            if not recovered:
                raise RuntimeError(
                    "The task, tool definitions and minimum tool-call history exceed the available context "
                    f"(estimated input {estimated_input:,}, input limit {memory.input_limit:,})."
                )
        if progress is not None:
            progress(turn, max_turns, "请求模型")
        reply, usage = call_model(request_messages, specs)
        memory.observe_usage(request_messages, specs, usage)
        calls = reply.get("tool_calls") or []
        message = {"role": "assistant", "content": reply.get("content")}
        if calls:
            message["tool_calls"] = calls
        record({"message": message, "usage": usage})
        if progress is not None and message["content"] and (calls or custom_progress):
            progress(turn, max_turns, f"模型输出  {progress_preview(message['content'], 200)}")
        if not calls:
            if not isinstance(message["content"], str) or not message["content"].strip():
                raise RuntimeError("The model finished without a text response.")
            return message["content"]

        exchange = [message]
        for call in calls:
            function = call["function"]
            if progress is not None:
                arguments = progress_preview(function.get("arguments", ""), 200)
                progress(turn, max_turns, f"工具调用  {function['name']} {arguments}")
            try:
                arguments = json.loads(function["arguments"])
                output = actions[function["name"]](**arguments)
            except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.TimeoutExpired) as error:
                output = f"Tool error: {error}"
            tool_message = {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": _truncate_output(output, TOOL_OUTPUT_LIMIT),
            }
            exchange.append(tool_message)
            record(tool_message)
            if progress is not None:
                preview = progress_preview(tool_message["content"], 100)
                progress(turn, max_turns, f"工具返回  {function['name']} {preview}")
        memory.recent.append(exchange)
        turn += 1
    raise RuntimeError(f"Agent stopped at its {max_turns}-turn budget.")
