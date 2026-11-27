"""Run the selected agent and bridge its local HTTP model requests to the host."""

import json
import os
import shutil
import sys
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock, Thread


MAX_BODY = 8 * 1024 * 1024
MEMORY_LIMIT = 6000
MEMORY_OPEN = "<meta-memory>"
MEMORY_CLOSE = "</meta-memory>"
MEMORY_INSTRUCTIONS = """Maintain the persistent notes for the next Meta run. In your final reply, after your
normal summary, include the complete updated notes between <meta-memory> and </meta-memory>.
Keep them under 6000 characters. Preserve still-relevant prior findings, record observations and
their evidence, label unverified hypotheses and expected effects, and revise lessons against new
evidence. State the relevant versions or run identifiers. Treat inherited notes as evidence."""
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


def split_memory(text):
    summary, marker, tail = text.rpartition(MEMORY_OPEN)
    if marker and tail.rstrip().endswith(MEMORY_CLOSE):
        return summary.rstrip(), tail.rstrip().removesuffix(MEMORY_CLOSE).strip()
    return text, ""


def execute(job, memory_result):
    sys.path.insert(0, "/agent")
    from rsi_agents.trace import RunTrace

    class ForwardTrace(RunTrace):
        def record(self, event):
            super().record(event)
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
    inherited_path = Path("/evidence/inputs/parent-meta-memory.json")
    inherited = json.loads(inherited_path.read_text(encoding="utf-8"))["text"] if inherited_path.is_file() else ""
    run_with_extensions = meta_agent.run_with_extensions

    def run_and_remember(context, extensions, system, input_text, entries, turns, memory, *,
                         record, show_progress=False):
        prior = "\n\n".join(note for note in (inherited, memory) if note)

        def record_summary(event):
            message = event.get("message")
            if message and not message.get("tool_calls") and isinstance(message.get("content"), str):
                summary, notes = split_memory(message["content"])
                if notes and summary:
                    event = {**event, "message": {**message, "content": summary}}
            record(event)

        reply = run_with_extensions(context, extensions, system + "\n\n" + MEMORY_INSTRUCTIONS,
                                    input_text, entries, turns, prior, record=record_summary,
                                    show_progress=show_progress)
        summary, notes = split_memory(reply)
        if 0 < len(notes) <= MEMORY_LIMIT:
            memory_result.update(text=notes, source="model")
        else:
            excerpt = summary[:1500].strip()
            observation = f"Latest Meta proposal ({job['version']} → {job['output']}), pending verification:\n{excerpt}"
            separator = "\n\n" if inherited else ""
            earlier = inherited[:MEMORY_LIMIT - len(observation) - len(separator)].rstrip()
            memory_result.update(text=earlier + separator + observation, source="summary")
        return summary or "Meta memory updated."

    meta_agent.run_with_extensions = run_and_remember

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
    return meta_agent.propose(job["task"], Path("/output") / job["output"], job["turns"],
                              state_dir=state, show_progress=forward_progress)


def main():
    job = json.loads(wire_in.readline(MAX_BODY + 1))
    if job["role"] not in {"executor", "meta"}:
        raise ValueError("Unknown sandbox role.")
    with ThreadingHTTPServer(("127.0.0.1", 0), ModelBridge) as bridge:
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
            memory = {}
            with redirect_stdout(sys.stderr):
                result = execute(job, memory)
        finally:
            stop_view.set()
            if monitor is not None:
                monitor.join()
                send("directories", tree=directory_snapshot(job["view_roots"]))
            bridge.shutdown()
            server.join()
        send("result", text=result, **({"memory": memory} if memory else {}))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, ImportError, SyntaxError) as error:
        send("error", text=f"{type(error).__name__}: {error}")
        sys.exit(1)
