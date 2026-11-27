"""Show model and tool events with terminal colors and an optional HTML report."""

import json
import sys
from html import escape

try:
    from colorama import Back, Fore, Style, just_fix_windows_console
except ImportError:
    COLORS = {}
    RESET = ""
else:
    just_fix_windows_console()
    COLORS = {
        "user": Fore.BLACK + Back.LIGHTWHITE_EX + Style.BRIGHT,
        "turn": Fore.BLACK + Back.LIGHTCYAN_EX + Style.BRIGHT,
        "model": Fore.LIGHTWHITE_EX + Back.BLACK + Style.BRIGHT,
        "call": Fore.BLACK + Back.LIGHTYELLOW_EX,
        "result": Fore.BLACK + Back.LIGHTGREEN_EX,
        "docker": Fore.LIGHTCYAN_EX + Style.BRIGHT,
    }
    RESET = Style.RESET_ALL

LABELS = {"user": "用户输入", "model": "模型输出", "call": "工具调用", "result": "工具返回"}
DOCKER_STATES = {
    "queued": "等待分配容器",
    "starting": "正在启动容器",
    "running": "容器运行中",
    "stopping": "正在回收容器",
    "removed": "容器已回收",
    "startup_failed": "容器启动失败",
    "cleanup_failed": "容器回收失败",
}


def docker_status_text(state):
    label = DOCKER_STATES.get(state["status"], state["status"])
    container = state.get("container")
    return f"{label} · {container}" if container else label


def docker_engine_text(info):
    image_bytes = info.get("image_bytes")
    image_size = f" · 镜像内容 {image_bytes / 1024**2:.0f} MiB" if image_bytes is not None else ""
    return (f"Linux {info['version']} 就绪 · {info['image']}{image_size} · "
            f"单容器 {info['container_cpus']} vCPU / {info['container_memory_bytes'] / 1024**3:g} GiB")

HTML_STYLE = """
:root { color-scheme: light; font-family: "Segoe UI", "Microsoft YaHei UI", sans-serif; }
body { margin: 0; background: #fff; color: #202522; }
main { max-width: 840px; margin: 0 auto; padding: 36px 24px 56px; }
h1 { margin: 0 0 24px; font-size: 25px; font-weight: 650; letter-spacing: -.02em; overflow-wrap: anywhere; }
.turn, .summary {
    display: flex; align-items: center; gap: 14px;
    margin: 24px 0 10px; color: #515c55; font-size: 13px; font-weight: 650;
}
.turn::after, .summary::after { content: ""; flex: 1; height: 1px; background: #e5e9e6; }
.event { padding: 12px 14px; margin: 8px 0; border-radius: 4px; }
.event-label { margin: 0 0 5px; font-size: 13px; font-weight: 700; line-height: 1.45; }
.detail { margin: 0 0 2px; font-family: Consolas, "Microsoft YaHei UI", monospace; }
pre { margin: 0; font: inherit; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.6; }
.user { background: #f3f6f4; color: #202522; font-size: 16px; }
.user .event-label { color: #315943; }
.model { background: #fff; color: #202522; font-size: 15px; }
.model .event-label, .meta { color: #505a53; }
.call, .result {
    display: grid; grid-template-columns: 72px minmax(0, 1fr); gap: 12px;
    margin-left: 14px; padding: 9px 12px; border-left: 2px solid;
    background: #f7f8f7; color: #39443c;
    font: 13px/1.5 Consolas, "Microsoft YaHei UI", monospace;
}
.call { border-color: #bc9d74; }
.result { border-color: #acc3b5; }
.call .event-label, .result .event-label { margin: 0; font-family: "Segoe UI", "Microsoft YaHei UI", sans-serif; }
.call .event-label { color: #765521; }
.result .event-label { color: #335d46; }
.docker { border-left: 2px solid #a6bdb0; background: #f7f8f7; color: #43554a; font-size: 13px; }
.meta { padding: 4px 0 8px; font-size: 14px; }
@media (max-width: 520px) {
    main { padding: 24px 14px 36px; }
    .call, .result { grid-template-columns: minmax(0, 1fr); gap: 4px; margin-left: 8px; }
}
"""


def format_meta_input(text):
    payload_text, separator, prior = text.partition("\n\nPrior experience (evidence):\n")
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError:
        return text
    labels = {
        "trace": "Executor 轨迹", "executor_batch": "Executor 批次索引",
        "parent_diff": "父代 diff", "parent_meta_trace": "父代 Meta 轨迹",
        "scores": "外部评分结果", "parent_memory": "父代记忆",
    }
    if not isinstance(payload, dict) or payload.keys() - (labels.keys() | {"goal"}):
        return text
    goal = payload.get("goal")
    if not isinstance(goal, str):
        return text
    files = []
    for key, label in labels.items():
        if key not in payload:
            continue
        evidence = payload[key]
        if not isinstance(evidence, dict) or not isinstance(evidence.get("path"), str):
            return text
        files.append(f"{label}  {evidence['path']}")
    return goal + ("\n\n" + "\n".join(files) if files else "") + (
        f"\n\n已加载记忆 · {len(prior)} 字" if separator else "")


class RunDisplay:
    def __init__(self, html_path=None, *, replay=False, meta=False, collect_html=False, terminal=True):
        self.html_path = html_path
        self.collect_html = collect_html or html_path is not None
        self.terminal = terminal
        self.replay = replay
        self.meta = meta
        self.blocks = []
        self.calls = {}
        self.final_text = ""
        self.turn = 0
        self.replay_budget = None

    def _print(self, kind, label, text="", detail="", *, stream=None):
        stream = sys.stderr if stream is None else stream
        color = COLORS.get(kind, "") if stream.isatty() else ""
        badge = f"{color} {label} {RESET}" if color else f"[{label}]"
        indent = {"model": "  ", "call": "    ", "result": "    "}.get(kind, "")
        heading = f"{indent}{badge}"
        if detail:
            heading += f"  {detail}"
        lines = [heading]
        if text:
            body_indent = indent + "  "
            lines.extend(f"{body_indent}{line}" if line else "" for line in text.splitlines())
        value = "\n".join(lines)
        encoding = getattr(stream, "encoding", None)
        if encoding:
            value = value.encode(encoding, errors="replace").decode(encoding)
        if kind in {"turn", "summary"}:
            value = "\n" + value
        print(value, file=stream, flush=True)

    def start_turn(self, max_turns=None):
        self.turn += 1
        number = f"{self.turn} / {max_turns}" if max_turns is not None else str(self.turn)
        self._show("turn", "", label=f"第 {number} 轮")

    def _show(self, kind, text, detail="", *, label=None, terminal=True):
        label = LABELS[kind] if label is None else label
        text = str(text).replace("\x1b", "")
        detail = detail.replace("\x1b", "")
        if self.collect_html:
            self.blocks.append((kind, label, text, detail))
        if terminal and self.terminal:
            self._print(kind, label, text, detail)

    def record(self, event):
        if event.get("event") == "docker_status":
            self._show("docker", docker_status_text(event), label="Docker")
            return
        if event.get("event") == "meta_memory_saved":
            self._show("summary", event["path"], label="已保存 Meta 记忆")
            return
        if event.get("event") == "run_started":
            self.replay_budget = event.get("turns")
            self.meta = event.get("agent") == "meta"
        if event.get("event") == "context_compaction":
            if self.replay:
                self.start_turn(self.replay_budget)
            if event.get("status") == "completed":
                text = f"已摘要 {event['older_rounds']} 个较早轮次，原样保留最近 {event['kept_rounds']} 轮。"
            else:
                text = f"压缩失败，保留原有历史。{event.get('error', '')}"
            self._show("model", text, label="上下文压缩")
            return
        if "message" in event:
            if self.replay:
                self.start_turn(self.replay_budget)
            message = event["message"]
            calls = message.get("tool_calls") or []
            if message.get("content"):
                self._show("model", message["content"], terminal=bool(calls) or self.replay)
                if not calls:
                    self.final_text = message["content"]
            for call in calls:
                function = call["function"]
                name = function["name"]
                self.calls[call["id"]] = name
                arguments = str(function.get("arguments", "")).replace("\r", "\\r").replace("\n", "\\n")
                preview = arguments[:240] + ("…" if len(arguments) > 240 else "")
                self._show("call", preview, name)
        elif event.get("role") == "user":
            text = event["content"]
            self._show("user", format_meta_input(text) if self.meta else text)
        elif event.get("role") == "tool":
            text = event["content"]
            label = self.calls.get(event.get("tool_call_id"), "")
            if len(text) > 100:
                label += (" · " if label else "") + f"前 100 / {len(text)} 字"
            self._show("result", text[:100], label)

    def finish(self, summary):
        text = self.final_text
        details = summary
        model_in_summary = False
        if text and summary.startswith(text):
            details = summary.removeprefix(text)
            model_in_summary = True
        elif text and summary.endswith(text):
            details = summary.removesuffix(text)
            model_in_summary = True
        details = details.strip()
        if details:
            self._show("summary", details, label="运行结果", terminal=False)
        if not sys.stdout.isatty():
            print(summary)
            return
        if model_in_summary:
            self._print("model", LABELS["model"], text.replace("\x1b", ""), stream=sys.stdout)
        if details:
            self._print("summary", "运行结果", details.replace("\x1b", ""), stream=sys.stdout)

    @staticmethod
    def _html_block(kind, label, text, detail):
        heading = escape(label)
        if kind == "turn":
            return f'<h2 class="turn">{heading}</h2>'
        if kind == "summary":
            return f'<h2 class="summary">{heading}</h2><div class="meta"><pre>{escape(text)}</pre></div>'
        context = f'<pre class="detail">{escape(detail)}</pre>' if detail else ""
        return (
            f'<div class="event {kind}"><p class="event-label">{heading}</p>'
            f'<div>{context}<pre>{escape(text)}</pre></div></div>'
        )

    def save_html(self, title):
        if self.html_path is None:
            return
        self.html_path.parent.mkdir(parents=True, exist_ok=True)
        sections = "\n".join(self._html_block(*block) for block in self.blocks)
        safe_title = escape(title)
        with self.html_path.open("x", encoding="utf-8") as handle:
            handle.write(
                f'<!doctype html><html lang="zh"><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width, initial-scale=1">'
                f"<title>{safe_title}</title><style>{HTML_STYLE}</style>"
                f"<main><h1>{safe_title}</h1>{sections}</main></html>\n"
            )


def view_trace(path, display):
    with path.open(encoding="utf-8-sig") as handle:
        for line in handle:
            if line.strip():
                display.record(json.loads(line))
