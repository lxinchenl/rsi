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
.batch-nav { background: #fff; border-bottom: 1px solid #e3e8e4; }
.batch-nav:has(.tabs) { position: sticky; top: 0; z-index: 1; }
.nav-inner { max-width: 1160px; padding: 14px 24px; margin: auto; }
.batch-heading { display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px 16px; margin-bottom: 8px; }
.batch-status, .task-status { color: #58645c; font-size: 13px; }
.batch-runtime, .docker-state { margin: 0 0 8px; line-height: 1.5; color: #4a5b51; font-size: 13px; }
.batch-runtime:empty, .docker-state:empty { display: none; }
.docker-state { border-left: 2px solid #a6bdb0; padding: 6px 9px; margin-bottom: 12px;
    background: #f3f6f4; overflow-wrap: anywhere; }
.docker-state[data-status="running"], [data-status="completed"] { color: #236748; }
.docker-state[data-status$="_failed"] { color: #932f2f; border-color: #cd8787; }
.tabs { display: flex; align-items: stretch; gap: 6px; overflow-x: auto; padding: 3px 2px 5px; }
.tabs a { display: grid; gap: 3px; flex: 0 0 auto; max-width: 248px; padding: 7px 10px; border: 1px solid #dde5df;
    border-radius: 4px; color: #29342d; text-decoration: none; font-size: 13px; overflow-wrap: anywhere; }
.tabs a:hover, .tabs a[aria-current="page"] { border-color: #85a592; background: #eef4f0; }
:focus-visible { outline: 2px solid #45755a; outline-offset: 2px; }
[data-status="failed"] { color: #932f2f; }
h1.task-title { margin-bottom: 6px; }
.task-meta { margin: 0 0 18px; color: #58645c; overflow-wrap: anywhere; font-size: 14px; }
.task-meta:empty { display: none; }
.task-error, .notice { color: #932f2f; overflow-wrap: anywhere; }
.task-error:empty, .notice:empty { display: none; }
.notice { margin: 0; padding: 8px 0 2px; font-size: 13px; }
.run-layout { display: grid; grid-template-columns: 290px minmax(0, 1fr); max-width: 1208px; margin: auto; }
.run-layout main { width: 100%; box-sizing: border-box; }
.directory-pane { position: sticky; top: 0; align-self: start; box-sizing: border-box; height: 100vh;
    overflow: auto; padding: 24px 14px 24px 20px; border-right: 1px solid #e3e8e4; background: #fafbf9; }
.directory-pane h2 { font-size: 14px; margin: 0 0 14px; font-weight: 650; }
.directory-note { font-size: 12px; color: #59665d; margin: 10px 0 0; }
.directory-note:empty { display: none; }
.tree { color: #3f4b42; font: 13px/1.65 Consolas, "Microsoft YaHei UI", monospace; }
.tree details > div { margin-left: 7px; padding-left: 8px; border-left: 1px solid #dae3db; }
.tree summary { cursor: pointer; padding: 2px 4px; overflow-wrap: anywhere; }
.tree summary:hover { background: #edf2ee; }
.tree .file { padding: 2px 4px 2px 16px; overflow-wrap: anywhere; }
.tree .file::before { content: '·'; margin-right: 7px; color: #6b7e71; }
@media (max-width: 740px) {
    .run-layout { grid-template-columns: minmax(0, 1fr); }
    .directory-pane { position: static; height: auto; max-height: 36vh; border-right: 0; border-bottom: 1px solid #e3e8e4; }
}
@media (max-width: 520px) { .nav-inner { padding: 10px 14px; } }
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
    let loaded = false;
    let retries = 0;
    const batchStatus = document.querySelector('.batch-status');
    const runtime = document.querySelector('.batch-runtime');
    const notice = document.querySelector('.notice');
    const tree = document.querySelector('.tree');
    const directoryNote = document.querySelector('.directory-note');
    let treeKey;
    let treeLoaded = false;

    function renderTree(snapshot) {
        if (!tree || !snapshot) return;
        const key = JSON.stringify(snapshot);
        if (key === treeKey) return;
        treeKey = key;
        const expanded = new Set(Array.from(tree.querySelectorAll('details[open]'), item => item.dataset.path));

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
            folder.open = expanded.has(path) || (!treeLoaded && root && ['/workspace', '/output'].includes(name));
            const label = document.createElement('summary');
            label.textContent = name;
            const list = document.createElement('div');
            for (const child of children) list.append(node(child, path));
            folder.append(label, list);
            return folder;
        }

        tree.replaceChildren(...snapshot.roots.map(root => node(root, '', true)));
        directoryNote.textContent = snapshot.truncated ? '目录较大，显示部分条目。' : '';
        treeLoaded = true;
    }

    function choose() {
        const id = location.hash.slice(1);
        const selected = panels.has(id) ? id : currentIds[0];
        for (const [key, panel] of panels) {
            panel.section.hidden = key !== selected;
            if (key === selected) panel.link.setAttribute('aria-current', 'page');
            else panel.link.removeAttribute('aria-current');
        }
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
        renderTree(batch.directories);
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
        if (!loaded) {
            loaded = true;
            choose();
        }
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

    def __enter__(self):
        return self

    def update(self, index_path, index):
        with self.lock:
            first = self.index_path is None
            self.index_path = index_path
            self.index = {**index, "tasks": [entry.copy() for entry in index["tasks"]]}
        if first:
            self.start()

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
            '</aside><main></main></div>' if self.single else '<main></main>'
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
            task = {**self.task, "cursor": count, "reset": reset}
            status = self.task["status"]
            directories = self.directories
            engine = self.engine
            report = self.report_path
        task["html"] = "\n".join(self.display._html_block(*block) for block in blocks)
        return {"version": self.version, "status": status, "tasks": [task], "directories": directories,
                "docker": engine, "report": str(report) if report else None}

    def __exit__(self, exc_type, error, traceback):
        with self.lock:
            self.task["status"] = "interrupted" if exc_type is KeyboardInterrupt else "failed" if error else "completed"
            if error is not None:
                self.task["error"] = str(error)
        super().__exit__(exc_type, error, traceback)
