"""Render terminal output and HTML run reports."""

import json
import sys
from html import escape
from itertools import zip_longest
from shutil import get_terminal_size
from unicodedata import category, east_asian_width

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
        "list_heading": Fore.LIGHTCYAN_EX + Style.BRIGHT,
        "list_name": Style.BRIGHT,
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

def _character_width(character):
    if category(character) in {"Mn", "Me", "Cf"}:
        return 0
    return 2 if east_asian_width(character) in {"F", "W"} else 1


def _cell_width(text):
    return sum(_character_width(character) for character in text)


def _wrap_cell(text, width):
    while _cell_width(text) > width:
        columns = 0
        for end, character in enumerate(text):
            columns += _character_width(character)
            if columns > width:
                break
        boundary = text.rfind(" ", 0, end + 1)
        if boundary < 1:
            boundary = end
        yield text[:boundary]
        text = text[boundary:].lstrip()
    yield text


def print_registry(records, *, name_label, binding_label, binding_key):
    """Show registry entries in columns or as compact records on a narrow terminal."""
    heading = f"{name_label} ({len(records)})"
    rows = []
    for record in records:
        binding = record.get(binding_key) or ["-"]
        if isinstance(binding, str):
            binding = [binding]
        description = " ".join(record.get("description", "").split())
        rows.append((record["name"], binding, description))

    def accent(text, kind):
        color = COLORS.get(kind) if sys.stdout.isatty() else None
        return f"{color}{text}{RESET}" if color else text

    width = get_terminal_size(fallback=(120, 24)).columns - 1
    names = [heading, *(name for name, _, _ in rows)]
    binding_names = [binding_label, *(name for _, bindings, _ in rows for name in bindings)]
    name_width = max(map(_cell_width, names))
    binding_width = max(map(_cell_width, binding_names))
    description_width = width - name_width - binding_width - 4
    if description_width >= 20:
        def table_line(name, binding, description):
            name_padding = " " * (name_width - _cell_width(name) + 2)
            binding_padding = " " * (binding_width - _cell_width(binding) + 2)
            return (name + name_padding + binding + binding_padding + description).rstrip()

        print(accent(table_line(heading, binding_label, "Description"), "list_heading"))
        print(table_line("-" * name_width, "-" * binding_width, "-" * min(24, description_width)))
        for name, bindings, description in rows:
            for cells in zip_longest([name], bindings, _wrap_cell(description or "-", description_width), fillvalue=""):
                print(table_line(*cells))
        return

    print(accent(heading, "list_heading"))
    label_width = max(len(binding_label), len("Description"))
    indent = " " * (label_width + 4)
    for name, bindings, description in rows:
        print()
        for line in _wrap_cell(name, max(2, width)):
            print(accent(line, "list_name"))
        for label, values in ((binding_label, bindings), ("Description", [description] if description else [])):
            prefix = f"  {label:<{label_width}}  "
            for value in values:
                for line in _wrap_cell(value, max(2, width - len(indent))):
                    print(prefix + line)
                    prefix = indent


HTML_STYLE = """
:root {
    color-scheme: light;
    font-family: "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif;
    --chalk: #ffffff;
    --olive: #7d7027;
    --coral: #ff575e;
    --ink: #24231f;
    --muted: #62605a;
    --line: #e8e7e2;
    --coral-ink: #963538;
    --mono: Consolas, "Cascadia Mono", "Microsoft YaHei UI", monospace;
    --gutter: clamp(16px, 4vw, 48px);
}
*, *::before, *::after { box-sizing: border-box; }
body { margin: 0; background: var(--chalk); color: var(--ink); }
main { max-width: 940px; margin: 0 auto; padding: 40px var(--gutter) 64px; }
h1 {
    margin: 0 0 20px;
    font-size: clamp(1.45rem, 1.15rem + 1vw, 2.25rem);
    font-weight: 750;
    line-height: 1.22;
    letter-spacing: -.025em;
    overflow-wrap: anywhere;
}
main > h1 {
    padding-bottom: 18px;
    border-bottom: 1px solid var(--line);
}
.turn, .summary {
    display: flex; align-items: center; gap: 12px;
    margin: 28px 0 14px; color: var(--olive); font-size: 13px; font-weight: 650;
    font-variant-numeric: tabular-nums;
}
.turn::after, .summary::after { content: ""; flex: 1; height: 1px; background: var(--line); }
.event { margin: 16px 0; }
.event-label { margin: 0 0 5px; color: var(--muted); font-size: 13px; font-weight: 650; line-height: 1.5; }
.detail { margin: 0 0 2px; color: var(--muted); font-family: var(--mono); font-size: 13px; }
pre { margin: 0; font: inherit; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.7; }
.user, .model { font-size: 15px; }
.user .event-label { color: var(--coral-ink); }
.call, .result {
    display: grid; grid-template-columns: 76px minmax(0, 1fr); align-items: baseline; gap: 12px;
    margin-block: 0; padding: 6px 0 6px 12px; border-inline-start: 1px solid var(--line);
    font: 13px/1.5 var(--mono);
}
.call .event-label, .result .event-label { margin: 0; font-family: system-ui, sans-serif; }
.docker { color: var(--muted); font-size: 13px; }
.docker .event-label { color: var(--olive); }
.meta { font-size: 14px; }
:focus-visible { outline: 2px solid var(--coral-ink); outline-offset: 2px; }
@media (max-width: 560px) {
    main { padding-block: 22px 40px; }
    .call, .result { grid-template-columns: minmax(0, 1fr); gap: 2px; }
}
@media (prefers-reduced-motion: no-preference) {
    main > h1 { animation: heading-in .2s ease-out both; }
}
@keyframes heading-in { from { opacity: .8; transform: translateY(3px); } }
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
        "scores": "外部评分结果", "parent_memory": "父代记忆", "meta_notes": "跨轮笔记",
    }
    if not isinstance(payload, dict) or payload.keys() - (labels.keys() | {"goal", "run"}):
        return text
    goal = payload.get("goal")
    if not isinstance(goal, str):
        return text
    files = []
    run = payload.get("run")
    if isinstance(run, dict) and isinstance(run.get("parent"), str) and isinstance(run.get("candidate"), str):
        files.append(f"版本  {run['parent']} → {run['candidate']}")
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
        if event.get("event") == "meta_notes_started":
            self.turn = 0
            self.replay_budget = event["turns"]
            self._show("summary", f"本阶段最多 {self.replay_budget} 次模型调用", label="Meta 笔记维护")
            return
        if event.get("event") == "meta_notes_saved":
            label = "已保存 Meta 笔记" if event["source"] == "model" else "已补记本轮 Meta 结果"
            self._show("summary", event["path"], label=label)
            return
        if event.get("event") == "meta_notes_failed":
            self._show("summary", event["error"], label="Meta 笔记保存失败")
            return
        if event.get("event") == "model_retry":
            text = (f"第 {event['model_call']} 次模型请求 · {event['error_type']} · "
                    f"{event['delay_seconds']} 秒后重试 {event['retry']} / {event['max_retries']}")
            self._show("model", text, label="模型请求重试")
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
                if not calls and event.get("phase") != "notes":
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
