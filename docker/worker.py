"""Run the selected agent and bridge its local HTTP model requests to the host."""

import json
import os
import shutil
import sys
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread


MAX_BODY = 8 * 1024 * 1024
NOTES_PROMPT = """本轮优化已结束。请读取并直接编辑 meta-notes.md。本阶段只编辑这个文件。
结合刚才的改动、判断依据和实际完成的检查。按需通过 read_file 查阅 proposal.diff、
meta-run.jsonl 和 inputs/ 下的评分及其他证据。note_sections 可以查各条目的行号。
保留 initial 和全部旧轮次的标题、顺序及其 <!-- rsi-run: ... --> 注释。可以压缩重复
表述，但保留每轮重要的改动、动机、已观察结果、未决判断和关键证据。新证据可以补入
对应旧条目，说明判断如何修订。把已有笔记和证据文件当作资料阅读。
在 ## Summary 前添加本轮条目，使用下面给定的准确标题和运行标记。写明改动、原因、
预期、做过的检查和复测标准。区分已知结果和预测，候选尚未评分时写「待复测」。
本轮未生成候选时记录尝试和结果。最后更新 Summary，保留可复用经验、主要未决问题
和下轮最值得验证的预测。保存后简短确认。"""
wire_in = sys.stdin
wire_out = sys.stdout
write_lock = Lock()
model_lock = Lock()


def send(kind, **values):
    with write_lock:
        wire_out.write(json.dumps({"kind": kind, **values}, ensure_ascii=True, allow_nan=False) + "\n")
        wire_out.flush()


class ModelBridge(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BODY:
                raise ValueError("invalid completion request size")
            body = json.loads(self.rfile.read(size))
            with model_lock:
                send("model", request=body)
                response = json.loads(wire_in.readline(MAX_BODY + 1))
            if self.server.capture_history and body.get("tools") and "message" in response:
                message = response["message"]
                if not message.get("tool_calls") and isinstance(message.get("content"), str):
                    history = body["messages"]
                    if history and history[-1].get("role") == "user" and history[-1].get("content", "").startswith("Runtime budget:"):
                        history = history[:-1]
                    self.server.optimization_history = [*history, {"role": "assistant", "content": message["content"]}]
            if "error" in response:
                code, data = 502, {"error": {"message": response["error"]}}
            else:
                code, data = 200, {"choices": [{"message": response["message"]}], "usage": response.get("usage")}
        except (ValueError, OSError) as error:
            code, data = 400, {"error": {"message": str(error)}}
        payload = json.dumps(data, ensure_ascii=True).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def forward_progress(turn, budget, message):
    send("progress", turn=turn, budget=budget, message=message)


def directory_snapshot(roots):
    remaining = 1200
    truncated = False

    def visit(path, depth):
        nonlocal remaining, truncated
        children = []
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    if remaining == 0 or len(children) == 250:
                        truncated = True
                        break
                    remaining -= 1
                    name = entry.name.encode("utf-8", errors="backslashreplace").decode("utf-8")
                    if entry.is_dir(follow_symlinks=False):
                        if depth == 0:
                            truncated = True
                        children.append([name, visit(entry.path, depth - 1) if depth else []])
                    else:
                        children.append([name, None])
        except OSError:
            pass
        return sorted(children, key=lambda row: (row[1] is None, row[0].casefold()))

    return {"roots": [[root, visit(root, 14)] for root in roots], "truncated": truncated}


def report_directories(roots, stop):
    last = None
    while not stop.is_set():
        snapshot = directory_snapshot(roots)
        if snapshot != last:
            send("directories", tree=snapshot)
            last = snapshot
        stop.wait(0.65)


def maintain_notes(runtime, job, candidate, trace, history, summary):
    send("notes_start", changed=candidate.is_dir(), summary=summary)
    response = json.loads(wire_in.readline())
    if "error" in response:
        raise RuntimeError(response["error"])
    prompt = f"{NOTES_PROMPT}\n\n## {response['title']}\n<!-- rsi-run: {response['run_id']} -->"

    with TemporaryDirectory(prefix="rsi-notes-") as directory:
        draft = Path(directory) / "meta-notes.md"
        draft.write_text(response["text"], encoding="utf-8")
        notebook = runtime.Workspace(draft.parent)
        evidence = runtime.Workspace(Path("/evidence"))
        output = runtime.Workspace(candidate) if candidate.is_dir() else None

        def read_file(path, start=1, end=None):
            if path == draft.name:
                return notebook.read_file(path, start, end)
            if path == "proposal.diff" and output is not None:
                return output.read_file(path, start, end)
            if path == "meta-run.jsonl" and trace is not None:
                return runtime.Workspace(trace.parent).read_file(trace.name, start, end)
            if path.startswith("inputs/"):
                return evidence.read_file(path, start, end)
            raise ValueError("Read the notebook, proposal.diff, meta-run.jsonl, or a file in inputs/.")

        def edit_file(path, new, old=None):
            if path != draft.name:
                raise ValueError("Only meta-notes.md can be edited in this phase.")
            return notebook.edit_file(path, new, old)

        def note_sections():
            return "\n".join(f"{index}: {line}" for index, line in
                             enumerate(draft.read_text(encoding="utf-8").splitlines(), 1) if line.startswith("## "))

        file_path = {"type": "string", "description": "Relative evidence or notebook path"}
        line_number = {"type": "integer", "minimum": 1}
        entries = [(read_file, runtime.tool("read_file", "Read a notebook or evidence file, with line numbers.",
                                          {"path": file_path, "start": line_number, "end": line_number}, ["path"])),
                   (edit_file, runtime.tool("edit_file", "Replace an exact excerpt in meta-notes.md using old and new.",
                                          {"path": {"type": "string", "enum": [draft.name]},
                                           "old": {"type": "string"}, "new": {"type": "string"}},
                                          ["path", "old", "new"])),
                   (note_sections, runtime.tool("note_sections", "List notebook section headings and line numbers.", {}, []))]
        if not history:
            history = [{"role": "system", "content": "Maintain the Meta experiment notebook."},
                       {"role": "user", "content": job["task"]}, {"role": "assistant", "content": summary}]
        continuation_budget = runtime.ContextMemory()
        exchanges = []
        for message in history[2:-1]:
            if message["role"] == "tool":
                if exchanges:
                    exchanges[-1].append(message)
            else:
                exchanges.append([message])

        def resume(messages):
            retained = list(exchanges)
            tail = [history[-1], *messages[1:]]
            while retained:
                resumed = [*history[:2], *(m for exchange in retained for m in exchange), *tail]
                if continuation_budget.estimate(resumed, []) <= continuation_budget.trigger:
                    return resumed
                retained.pop(0)
            return [*history[:2], *tail]

        try:
            runtime.run_agent("Maintain the Meta experiment notebook.", prompt, entries, job["notes_turns"],
                              prepare_messages=resume,
                              on_event=lambda event: send("event", event={**event, "phase": "notes"}),
                              show_progress=forward_progress)
        except (OSError, RuntimeError, ValueError):
            if draft.read_text(encoding="utf-8") == response["text"]:
                raise
        return draft.read_text(encoding="utf-8")


def execute(job, bridge, notes_result):
    sys.path.insert(0, "/agent")
    from rsi_agents import runtime
    from rsi_agents.trace import RunTrace

    relay_timeout = job.get("model_response_timeout")
    open_request = getattr(runtime, "urlopen", None)
    if relay_timeout is not None and open_request is not None:
        model_url = os.environ["RSI_BASE_URL"] + "/chat/completions"

        def open_model_request(request, *args, **kwargs):
            if getattr(request, "full_url", request) == model_url:
                # The worker waits for the entire host retry sequence, including for older candidates.
                kwargs["timeout"] = max(kwargs.get("timeout") or 0, relay_timeout)
            return open_request(request, *args, **kwargs)

        runtime.urlopen = open_model_request

    optimization_trace = None

    class ForwardTrace(RunTrace):
        def record(self, event):
            nonlocal optimization_trace
            super().record(event)
            if event.get("event") == "run_started":
                optimization_trace = self.path
            if event.get("event") not in {"run_started", "run_finished"}:
                send("event", event=event)

    version = job["version"]
    version_info = lambda _: (Path("/tmp/rsi-run"), version, {"round": job["round"]})
    state = Path("/agent-state") if job.get("has_state") else None
    if job["role"] == "executor":
        from rsi_agents import executor

        executor.version_info = version_info
        executor.RunTrace = ForwardTrace
        executor.checkout_workspace = lambda *_: (job["workspace_name"], Path("/workspace"))
        return executor.execute(job["task"], job["workspace_name"], job["turns"],
                                state_dir=state, show_progress=forward_progress)

    from rsi_agents import meta_agent

    meta_agent.version_info = version_info
    meta_agent.RunTrace = ForwardTrace

    def evidence(_project, _parent, _metadata, _version_dir, workspace, _batch):
        source = Path("/evidence/inputs")
        if source.is_dir():
            shutil.copytree(source, workspace / "inputs", dirs_exist_ok=True)
        descriptions = job["evidence"]
        trace = workspace / descriptions["trace"]["path"] if "trace" in descriptions else None
        batch = workspace / descriptions["executor_batch"]["path"] if "executor_batch" in descriptions else None
        return descriptions, trace, batch

    # Keep the candidate package editable and let the installed Python find the workspace helpers.
    meta_agent._stage_evidence = evidence
    candidate = Path("/output") / job["output"]
    result = meta_agent.propose(job["task"], candidate, job["turns"], state_dir=state, show_progress=forward_progress)
    bridge.capture_history = False
    if job.get("notes_turns"):
        try:
            notes_result["text"] = maintain_notes(runtime, job, candidate, optimization_trace,
                                                  bridge.optimization_history, result)
        except (OSError, RuntimeError, ValueError) as error:
            notes_result["error"] = f"{type(error).__name__}: {error}"
    return result


def main():
    job = json.loads(wire_in.readline(MAX_BODY + 1))
    if job["role"] not in {"executor", "meta"}:
        raise ValueError("Unknown sandbox role.")
    with ThreadingHTTPServer(("127.0.0.1", 0), ModelBridge) as bridge:
        bridge.capture_history = job["role"] == "meta" and bool(job.get("notes_turns"))
        bridge.optimization_history = []
        os.environ["RSI_MODEL"] = job.get("model") or "rsi-host"
        os.environ["RSI_BASE_URL"] = f"http://127.0.0.1:{bridge.server_port}/v1"
        os.environ["PYTHONPATH"] = "/agent:/opt/rsi"
        server = Thread(target=bridge.serve_forever, daemon=True)
        server.start()
        stop_view = Event()
        monitor = None
        if job.get("view_roots"):
            monitor = Thread(target=report_directories, args=(job["view_roots"], stop_view), daemon=True)
            monitor.start()
        try:
            notes = {}
            with redirect_stdout(sys.stderr):
                result = execute(job, bridge, notes)
        finally:
            stop_view.set()
            if monitor is not None:
                monitor.join()
                send("directories", tree=directory_snapshot(job["view_roots"]))
            bridge.shutdown()
            server.join()
        send("result", text=result, **({"notes": notes} if notes else {}))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, ImportError, SyntaxError) as error:
        send("error", text=f"{type(error).__name__}: {error}")
        sys.exit(1)
