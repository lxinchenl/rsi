"""Live, loopback-only batch view and an offline HTML report."""

import json
import secrets
import sys
import webbrowser
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from urllib.parse import parse_qs, urlsplit

from rsi_console import HTML_STYLE, RunDisplay


BATCH_STYLE = """
.batch-nav { background: var(--chalk); border-bottom: 1px solid var(--line); }
.batch-nav:has(.tabs) { position: sticky; top: 0; z-index: 1; }
.nav-inner, .run-layout { max-width: 1200px; margin: auto; padding-inline: var(--gutter); }
.nav-inner { padding-block: 18px 12px; }
.batch-nav:has(.tabs) .nav-inner { padding-bottom: 0; }
.batch-heading { display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px 14px; overflow-wrap: anywhere; }
.batch-heading strong { font-size: clamp(1.15rem, 1.05rem + .45vw, 1.5rem); font-weight: 750; }
.batch-status, .task-status { font-size: 12px; font-variant-numeric: tabular-nums; }
.batch-status { color: var(--olive); font-weight: 600; }
.batch-status:empty { display: none; }
.batch-runtime, .docker-state, .task-meta { color: var(--muted); line-height: 1.5; font-size: 13px; overflow-wrap: anywhere; }
.batch-runtime { margin: 4px 0 0; }
.batch-runtime:empty, .docker-state:empty { display: none; }
.docker-state { margin: 0 0 4px; }
.docker-state[data-status$="_failed"] { color: var(--coral-ink); }
.tabs {
    display: flex; align-items: stretch; gap: clamp(12px, 2.5vw, 30px); overflow-x: auto;
    margin: 8px -3px 0; padding: 0 3px;
    scrollbar-color: var(--line) var(--chalk); scrollbar-width: thin;
}
.tabs a {
    display: grid; align-content: center; gap: 2px; flex: 0 0 auto;
    min-height: 44px; max-width: min(248px, 75vw); padding: 4px 0 6px;
    border-bottom: 2px solid transparent; color: var(--muted);
    text-decoration: none; font-size: 13px; font-weight: 650; overflow-wrap: anywhere;
}
.tabs a:hover { color: var(--olive); }
.tabs a[aria-current="page"] { border-color: var(--coral); color: var(--ink); }
.tabs a:focus-visible { outline-offset: -2px; }
.task-status { color: var(--muted); font-weight: 400; }
.task-status:is([data-status="running"], [data-status="completed"]) { color: var(--olive); }
.task-status:is([data-status="failed"], [data-status="interrupted"]) { color: var(--coral-ink); }
h1.task-title { margin-bottom: 10px; }
.task-meta { margin: 0 0 22px; padding-bottom: 16px; border-bottom: 1px solid var(--line); }
.task-meta:empty { display: none; }
.task-error, .notice { color: var(--coral-ink); overflow-wrap: anywhere; }
.task-error:empty, .notice:empty { display: none; }
.task-error { margin: 0 0 18px; padding-inline-start: 10px; border-inline-start: 2px solid var(--coral); }
.notice { margin: 10px 0; font-size: 13px; }
.run-layout { display: grid; grid-template-columns: minmax(172px, 20%) minmax(0, 1fr); gap: clamp(24px, 4vw, 52px); }
.run-layout main { width: 100%; max-width: none; padding-inline: 0; }
.directory-pane {
    position: sticky; top: 20px; align-self: start; max-height: calc(100vh - 40px);
    margin-top: 40px; overflow: auto; padding: 4px 18px 4px 0; border-inline-end: 1px solid var(--line);
}
.directory-pane h2 { margin: 0 0 8px; font-size: 13px; font-weight: 700; }
.directory-note { margin: 10px 0 0; color: var(--muted); font-size: 12px; }
.directory-note:empty { display: none; }
.tree { color: var(--muted); font: 13px/1.65 var(--mono); }
.tree details > div { margin-inline-start: 7px; padding-inline-start: 8px; border-inline-start: 1px solid var(--line); }
.tree summary { cursor: pointer; padding: 2px 3px; color: var(--ink); overflow-wrap: anywhere; }
.tree summary::marker { color: var(--olive); }
.tree summary:hover, .tree summary:focus-visible { color: var(--olive); }
.tree summary:focus-visible { outline-offset: -2px; }
.tree .file { padding: 2px 4px 2px 14px; overflow-wrap: anywhere; }
.tree .file::before { content: '·'; margin-inline-end: 7px; }
@media (min-width: 741px) {
    .batch-nav:has(.tabs) + .run-layout .directory-pane {
        top: calc(var(--nav-height, 0px) + 20px);
        max-height: calc(100vh - var(--nav-height, 0px) - 40px);
    }
}
@media (max-width: 740px) {
    .nav-inner { padding-top: 12px; }
    .run-layout { grid-template-columns: minmax(0, 1fr); gap: 0; }
    .directory-pane {
        position: static; margin-top: 12px; max-height: 36vh; padding: 4px 0 12px;
        border-inline-end: 0; border-bottom: 1px solid var(--line);
    }
    .run-layout main { padding-top: 24px; }
}
@media (prefers-reduced-motion: no-preference) {
    .batch-heading { animation: heading-in .2s ease-out both; }
    .tabs a, .tree summary { transition: color .15s ease-out; }
}
"""

BATCH_SCRIPT = """
(() => {
    const config = JSON.parse(document.getElementById('batch-data').textContent);
    const labels = {pending: '排队中', running: '运行中', completed: '已完成', failed: '失败',
        cancelled: '已取消', finished: '已结束', interrupted: '已中断'};
    const dockerLabels = {queued: '等待分配容器', starting: '正在启动容器', running: '容器运行中',
        stopping: '正在回收容器', removed: '容器已回收', startup_failed: '容器启动失败',
        cleanup_failed: '容器回收失败'};
    const tabs = document.querySelector('.tabs');
    const main = document.querySelector('main');
    const panels = new Map();
    let currentIds = [];
    let retries = 0;
    const batchStatus = document.querySelector('.batch-status');
    const runtime = document.querySelector('.batch-runtime');
    const notice = document.querySelector('.notice');
    const tree = document.querySelector('.tree');
    const directoryNote = document.querySelector('.directory-note');
    let treeTask;
    let treeKey;
    const expandedFolders = new Map();

    function renderTree(taskId, snapshot, status) {
        const key = snapshot ? JSON.stringify(snapshot) : status;
        if (treeTask === taskId && key === treeKey) return;
        if (treeTask !== undefined && tree.querySelector('details')) {
            expandedFolders.set(treeTask, new Set(Array.from(
                tree.querySelectorAll('details[open]'), item => item.dataset.path)));
        }
        treeTask = taskId;
        treeKey = key;
        if (!snapshot) {
            tree.textContent = ['pending', 'running'].includes(status) ? '等待容器启动' : '没有可用的目录快照';
            directoryNote.textContent = '';
            return;
        }
        const expanded = expandedFolders.get(taskId);

        function node([name, children], prefix, root = false) {
            if (!Array.isArray(children)) {
                const file = document.createElement('div');
                file.className = 'file';
                file.textContent = name;
                return file;
            }
            const folder = document.createElement('details');
            const path = root ? name : prefix + '/' + name;
            folder.dataset.path = path;
            folder.open = expanded ? expanded.has(path) : root && ['/workspace', '/output'].includes(name);
            const label = document.createElement('summary');
            label.textContent = name;
            const list = document.createElement('div');
            for (const child of children) list.append(node(child, path));
            folder.append(label, list);
            return folder;
        }

        tree.replaceChildren(...snapshot.roots.map(root => node(root, '', true)));
        directoryNote.textContent = snapshot.truncated ? '目录较大，显示部分条目。' : '';
    }

    function choose() {
        const id = location.hash.slice(1);
        const selected = panels.has(id) ? id : currentIds[0];
        for (const [key, panel] of panels) {
            panel.section.hidden = key !== selected;
            if (key === selected) panel.link.setAttribute('aria-current', 'page');
            else panel.link.removeAttribute('aria-current');
        }
        const panel = panels.get(selected);
        if (panel) renderTree(selected, panel.directories, panel.status);
    }

    function makePanel(task) {
        const link = document.createElement('a');
        link.href = '#' + task.id;
        const name = document.createElement('span');
        name.textContent = task.id;
        const badge = document.createElement('span');
        badge.className = 'task-status';
        link.append(name, badge);
        if (tabs) tabs.append(link);

        const section = document.createElement('section');
        section.hidden = true;
        const heading = document.createElement('h1');
        heading.className = 'task-title';
        heading.textContent = task.title || task.id;
        const meta = document.createElement('p');
        meta.className = 'task-meta';
        const docker = document.createElement('p');
        docker.className = 'docker-state';
        const error = document.createElement('p');
        error.className = 'task-error';
        const events = document.createElement('div');
        section.append(heading, docker, meta, error, events);
        main.append(section);
        const panel = {link, badge, section, docker, meta, error, events, cursor: 0};
        panels.set(task.id, panel);
        return panel;
    }

    function render(batch) {
        currentIds = batch.tasks.map(task => task.id);
        const done = batch.tasks.filter(task => task.status !== 'pending' && task.status !== 'running').length;
        batchStatus.textContent = batch.version + ' · ' + labels[batch.status]
            + (config.single ? '' : ' · ' + done + ' / ' + batch.tasks.length);
        if (batch.docker) {
            const engine = batch.docker;
            const running = batch.tasks.filter(task => task.docker?.status === 'running').length;
            runtime.textContent = 'Docker Linux ' + engine.version + ' · ' + running + ' 个容器运行中 · 单容器 '
                + engine.container_cpus + ' vCPU / ' + (engine.container_memory_bytes / 1073741824) + ' GiB';
        }
        for (const task of batch.tasks) {
            const panel = panels.get(task.id) || makePanel(task);
            panel.badge.textContent = labels[task.status];
            panel.badge.dataset.status = task.status;
            panel.directories = task.directories;
            panel.status = task.status;
            if (task.docker) {
                const state = task.docker;
                panel.docker.textContent = 'Docker · ' + (dockerLabels[state.status] || state.status)
                    + (state.container ? ' · ' + state.container : '');
                panel.docker.dataset.status = state.status;
            }
            const progress = task.status === 'running' && task.turn
                ? '第 ' + task.turn + ' / ' + task.turn_budget + ' 轮 · ' + task.phase
                : labels[task.status];
            const usage = task.model_calls == null ? '' : ' · ' + task.model_calls + ' 次模型调用'
                + (task.reported_tokens == null ? '' : ' · ' + task.reported_tokens.toLocaleString() + ' tokens');
            panel.meta.textContent = progress + usage + (task.workspace ? ' · ' + task.workspace : '');
            panel.error.textContent = task.error || '';
            if (task.reset) panel.events.replaceChildren();
            if (task.html) panel.events.insertAdjacentHTML('beforeend', task.html);
            panel.cursor = task.cursor;
        }
        choose();
    }

    async function poll() {
        try {
            const cursors = currentIds.map(id => panels.get(id).cursor).join(',');
            const response = await fetch('state?cursors=' + encodeURIComponent(cursors), {cache: 'no-store'});
            if (!response.ok) throw new Error('HTTP ' + response.status);
            const batch = await response.json();
            render(batch);
            retries = 0;
            notice.textContent = batch.status !== 'running' && config.single && batch.report
                ? '离线报告 ' + batch.report : '';
            if (batch.status === 'running') setTimeout(poll, 650);
        } catch {
            if (++retries <= 3) {
                notice.textContent = '正在重新连接实时页面…';
                setTimeout(poll, 850);
            } else {
                notice.textContent = '实时连接已断开。' + (config.report ? '离线报告 ' + config.report : '');
            }
        }
    }

    window.addEventListener('hashchange', () => {
        choose();
        window.scrollTo(0, 0);
    });
    if (tabs) {
        const nav = tabs.closest('.batch-nav');
        new ResizeObserver(() => {
            document.documentElement.style.setProperty('--nav-height', nav.offsetHeight + 'px');
        }).observe(nav);
    }
    render(config.batch);
    if (config.live) poll();
})();
"""


class TaskTrace:
    def __init__(self):
        self.path = None
        self.position = 0
        self.display = RunDisplay(replay=True, collect_html=True, terminal=False)
        self.html = []
        self.workspace = None

    def refresh(self, path):
        if path != self.path:
            self.__init__()
            self.path = path
        if path is None:
            return
        try:
            with path.open("rb") as handle:
                handle.seek(self.position)
                while line := handle.readline():
                    if not line.endswith(b"\n"):
                        break
                    if line.strip():
                        event = json.loads(line.decode("utf-8-sig"))
                        if event.get("event") == "run_started":
                            self.workspace = event.get("workspace")
                        self.display.record(event)
                    self.position = handle.tell()
        except (FileNotFoundError, PermissionError):
            return
        self.html.extend(self.display._html_block(*block) for block in self.display.blocks)
        self.display.blocks.clear()


class BatchView:
    title = "Executor 批次"
    single = False

    def __init__(self, *, open_browser=True):
        self.open_browser = open_browser
        self.lock = Lock()
        self.delivered = Event()
        self.server = None
        self.index_path = None
        self.tasks = {}
        self.task_directories = {}

    def __enter__(self):
        return self

    def update(self, index_path, index):
        with self.lock:
            first = self.index_path is None
            self.index_path = index_path
            self.index = {**index, "tasks": [entry.copy() for entry in index["tasks"]]}
        if first:
            self.start()

    def set_task_directories(self, task_id, snapshot):
        with self.lock:
            self.task_directories[task_id] = snapshot

    @property
    def report_path(self):
        return self.index_path.with_name("batch.html")

    def snapshot(self, cursors=(), *, full=False):
        with self.lock:
            rows = []
            trace_root = self.index_path.parent.parent.resolve()
            for number, entry in enumerate(self.index["tasks"]):
                key = entry["id"]
                if key not in self.tasks:
                    self.tasks[key] = TaskTrace()
                task = self.tasks[key]
                trace = entry.get("trace")
                path = (self.index_path.parent / trace).resolve() if trace else None
                if path is not None and (path.parent != trace_root or path.suffix != ".jsonl"):
                    path = None
                task.refresh(path)
                cursor = cursors[number] if number < len(cursors) else 0
                reset = not 0 <= cursor <= len(task.html)
                start = 0 if full or reset else cursor
                rows.append({**entry, "workspace": entry.get("workspace") or task.workspace,
                             "directories": self.task_directories.get(key),
                             "cursor": len(task.html), "reset": reset,
                             "html": "\n".join(task.html[start:])})
            return {**self.index, "tasks": rows}

    def document(self, *, live):
        config = json.dumps({"batch": self.snapshot(full=True), "live": live,
                             "single": self.single,
                             "report": str(self.report_path) if self.report_path else ""},
                            ensure_ascii=False).replace("<", "\\u003c")
        tabs = '' if self.single else '<nav class="tabs" aria-label="批次任务"></nav>'
        layout = (
            '<div class="run-layout"><aside class="directory-pane" aria-label="容器目录">'
            '<h2>容器目录</h2><div class="tree">等待容器启动</div><p class="directory-note"></p>'
            '</aside><main></main></div>'
        )
        title = escape(self.title)
        return (
            '<!doctype html><html lang="zh"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
            'script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; connect-src \'self\'; base-uri \'none\'">'
            f'<title>{title}</title><style>{HTML_STYLE}{BATCH_STYLE}</style></head><body>'
            f'<header class="batch-nav"><div class="nav-inner"><div class="batch-heading"><strong>{title}</strong>'
            f'<span class="batch-status"></span></div><p class="batch-runtime"></p>{tabs}'
            f'<p class="notice" role="status"></p></div></header>{layout}'
            f'<script id="batch-data" type="application/json">{config}</script>'
            f'<script>{BATCH_SCRIPT}</script></body></html>\n'
        )

    def start(self):
        route = "/" + secrets.token_urlsafe(24) + "/"
        view = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send_content(self, content, mime):
                payload = content.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", mime + "; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    return False
                return True

            def do_GET(self):
                request = urlsplit(self.path)
                if request.path == route:
                    self.send_content(view.document(live=True), "text/html")
                elif request.path == route + "state":
                    values = parse_qs(request.query).get("cursors", [""])[0].split(",")
                    cursors = [int(value) if value.isascii() and value.isdigit() and len(value) <= 9 else 0
                               for value in values]
                    batch = view.snapshot(cursors)
                    sent = self.send_content(json.dumps(batch, ensure_ascii=False), "application/json")
                    if sent and batch["status"] != "running":
                        view.delivered.set()
                else:
                    self.send_error(404)

        try:
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        except OSError as error:
            print(f"Live view unavailable: {error}", file=sys.stderr, flush=True)
            return
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}{route}"
        print(f"Live {'run' if self.single else 'batch'} {self.url}", file=sys.stderr, flush=True)
        if self.open_browser:
            Thread(target=webbrowser.open, args=(self.url,), kwargs={"new": 2}, daemon=True).start()

    def __exit__(self, exc_type, error, traceback):
        try:
            path = self.report_path if self.single or self.index_path is not None else None
            if path is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x" if self.single else "w", encoding="utf-8") as handle:
                    handle.write(self.document(live=False))
                print(f"HTML report {path}", file=sys.stderr, flush=True)
        except OSError as report_error:
            print(f"HTML report unavailable: {report_error}", file=sys.stderr, flush=True)
        finally:
            if self.server is not None:
                if self.open_browser:
                    self.delivered.wait(1.5)
                self.server.shutdown()
                self.server.server_close()
                self.thread.join()


class RunView(BatchView):
    single = True

    def __init__(self, title, version, heading, display, *, open_browser=True):
        super().__init__(open_browser=open_browser)
        self.title = title
        self.version = version
        self.display = display
        self.trace = None
        self.directories = None
        self.engine = None
        self.task = {"id": "run", "title": heading, "status": "running"}

    def __enter__(self):
        self.start()
        return self

    @property
    def report_path(self):
        return self.display.html_path or (self.trace.with_suffix(".html") if self.trace else None)

    def trace_started(self, path):
        with self.lock:
            self.trace = path

    def record(self, event):
        with self.lock:
            if event.get("event") == "docker_status":
                self.task["docker"] = event
            self.display.record(event)

    def progress(self, turn, budget, message):
        with self.lock:
            self.task.update(turn=turn, turn_budget=budget, phase=message.split("  ", 1)[0])
            if message in {"请求模型", "压缩上下文"}:
                self.display.start_turn(budget)

    def set_directories(self, snapshot):
        with self.lock:
            self.directories = snapshot

    def snapshot(self, cursors=(), *, full=False):
        with self.lock:
            count = len(self.display.blocks)
            cursor = cursors[0] if cursors else 0
            reset = not 0 <= cursor <= count
            blocks = self.display.blocks[0 if full or reset else cursor:count]
            task = {**self.task, "cursor": count, "reset": reset, "directories": self.directories}
            status = self.task["status"]
            engine = self.engine
            report = self.report_path
        task["html"] = "\n".join(self.display._html_block(*block) for block in blocks)
        return {"version": self.version, "status": status, "tasks": [task],
                "docker": engine, "report": str(report) if report else None}

    def __exit__(self, exc_type, error, traceback):
        with self.lock:
            self.task["status"] = "interrupted" if exc_type is KeyboardInterrupt else "failed" if error else "completed"
            if error is not None:
                self.task["error"] = str(error)
        super().__exit__(exc_type, error, traceback)
