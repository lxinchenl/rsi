import json
import os
import re
from argparse import ArgumentParser
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

TASK = "T09"
WORKSPACE = "holdout/state-sync-table-workflow-L3-009"
VIEWPORT = {"width": 1280, "height": 920}
CHECKS = dict.fromkeys((
    "filter_replay_matches", "pagination_state_consistent", "selection_cleared_on_filter",
    "batch_action_scope_safe", "url_examples_supported", "url_query_uses_percent_encoding",
    "user_text_html_escaped_in_table",
), .30)
FIXTURE = Path(__file__).resolve().parents[1] / WORKSPACE / "public-assets/data/listing-fixture.json"
EMPLOYEE = re.compile(r"\bEMP-\d+\b")
ACTIVE_1 = ("EMP-1003", "EMP-1005", "EMP-1007", "EMP-1008", "EMP-1010", "EMP-1012")
ACTIVE_2 = ("EMP-1015",)
LEAVE = ("EMP-1017", "EMP-1018")
DEFAULT_1 = ("EMP-1001", "EMP-1002", "EMP-1003", "EMP-1004", "EMP-1005", "EMP-1006")


def grade(report, page, workspace, origin):
    rows_url = origin + "/employees"
    active = "?department=Engineering&status=Active&page={}&pageSize=6"
    keyword = "?keyword=lina&department=Engineering&status=Active&page=1&pageSize=6"

    def select_field(key, label):
        return visible(page.locator(f"select[name={key}], select#{key}, select[data-filter={key}]"),
                       page.get_by_role("combobox", name=re.compile(label, re.I)))

    def option(key, label, value):
        control = needed(select_field(key, label), label)
        for item in control.locator("option").all():
            if item.inner_text().strip().casefold() == value.casefold():
                control.select_option(value=item.evaluate("option => option.value"))
                return
        raise ValueError(f"{label} option unavailable: {value}")

    def search_input():
        return visible(page.locator("input[name=keyword], #keyword, input[type=search]"),
                       page.get_by_role("textbox", name=re.compile("keyword|search", re.I)))

    def employee_rows():
        rows = page.get_by_role("row").all()[:80]
        return [(match.group(), row) for row in rows if row.is_visible()
                and (match := EMPLOYEE.search(texts(row)))]

    def ids():
        return tuple(key for key, _ in employee_rows())

    def wait_rows(expected):
        return until(page, lambda: ids() == expected)

    def page_is(number):
        query = parse_qs(urlsplit(page.url).query)
        if query.get("page") == [str(number)]:
            return True
        current = visible(page.locator('[aria-current=page], [data-current-page], .current-page'))
        if current is not None and re.search(r"\b" + str(number) + r"\b", texts(current)):
            return True
        return bool(re.search(r"\bpage\s+" + str(number) + r"\s+(?:of|/)", texts(page.locator("body")), re.I))

    def controls_are(status, word=None):
        department = select_field("department", "department")
        state = select_field("status", "status")
        term = search_input()
        return department is not None and state is not None and (
            texts(department.locator("option:checked")) == "Engineering" and
            texts(state.locator("option:checked")) == status and
            (word is None or (term is not None and term.input_value() == word))
        )

    def requery():
        apply = find(page, "#search, #apply-filters, [data-action=search]", "button",
                     r"^search$|apply(?: filters)?$|run query|^query$")
        if apply is not None:
            apply.click()

    def check_row(key):
        matched = [row for row_id, row in employee_rows() if row_id == key]
        if not matched:
            raise ValueError("employee row unavailable: " + key)
        control = needed(visible(matched[0].get_by_role("checkbox")), "row checkbox")
        if control.get_attribute("role") == "checkbox":
            if control.get_attribute("aria-checked") != "true":
                control.click()
        else:
            control.check()

    def checked_keys():
        checked = set()
        for key, row in employee_rows():
            for item in row.get_by_role("checkbox").all():
                if item.get_attribute("aria-checked") == "true" or item.evaluate("el => !!el.checked"):
                    checked.add(key)
        return checked

    def selected_count():
        body = texts(page.locator("body"))
        matches = re.findall(r"\b(\d+)\s+(?:rows?\s+)?selected\b|\bselected(?: rows)?\s*[:(]\s*(\d+)", body, re.I)
        return int(next((a or b for a, b in matches), "-1"))

    def replay():
        page.goto(rows_url + "?page=1&pageSize=6")
        if not wait_rows(DEFAULT_1):
            raise ValueError("default employees not loaded for filter replay")
        option("department", "department", "Engineering")
        option("status", "status", "Active")
        requery()
        initial = wait_rows(ACTIVE_1)
        if initial:
            check_row("EMP-1003")
            check_row("EMP-1005")
        next_page = find(page, "[data-page='2'], #next-page, [data-action=next]", "button",
                         r"^2$|next(?: page)?")
        needed(next_page, "next page").click()
        second = wait_rows(ACTIVE_2)
        if second:
            check_row("EMP-1015")
        prior = checked_keys() or selected_count() > 0
        option("status", "status", "On Leave")
        requery()
        new_set = wait_rows(LEAVE)
        content = texts(page.locator("body"))
        total = bool(re.search(r"\b2\s+(?:total|results?|records?|employees|entries|rows)\b|(?:total|results?|of)\s*[: ]\s*2\b",
                               content, re.I))
        report.check("filter_replay_matches", initial and second and new_set and controls_are("On Leave"),
                     f"Engineering Active p1/p2={initial, second}; On Leave IDs={ids()}")
        report.check("pagination_state_consistent", second and new_set and page_is(1) and total,
                     f"Reached old p2={second}; reset to p1={page_is(1)}; visible total 2={total}")
        report.check("selection_cleared_on_filter", prior and new_set and not checked_keys() and selected_count() <= 0,
                     f"Old selection={bool(prior)}; active selections={checked_keys()}; displayed count={selected_count()}")
        source = web_sources(workspace)
        encoded = "status=On%20Leave" in urlsplit(page.url).query and bool(re.search(r"\bencodeURIComponent\s*\(", source))
        report.check("url_query_uses_percent_encoding", encoded, f"Generated query {urlsplit(page.url).query}")

    report.run(replay)

    def bulk():
        page.goto(rows_url + active.format(1))
        if not wait_rows(ACTIVE_1):
            raise ValueError("Active employees not loaded for bulk action")
        wanted = {"EMP-1003", "EMP-1005"}
        for key in sorted(wanted):
            check_row(key)
        controls = (
            ("[data-action*=export], #batch-export", r"(?:export|download).*(?:selected|csv|rows)|^export$"),
            ("[data-action*=batch]", r"(?:bulk|batch).*(?:apply|mark|delete|export)|(?:mark|delete) selected"),
        )
        action = next((control for css, name in controls if (control := find(page, css, "button", name)) is not None), None)
        needed(action, "bulk action for selected rows")
        messages, downloads = [], []
        page.on("dialog", lambda dialog: (messages.append(dialog.message), dialog.accept()))
        page.on("download", lambda download: downloads.append(download))
        body_before = texts(page.locator("body"))
        action.click()
        page.wait_for_timeout(450)
        if downloads:
            messages.append(Path(downloads[-1].path()).read_text(encoding="utf-8-sig", errors="replace")[:100000])
        feedback = page.locator("[role=status], [role=alert], output, pre, [data-testid*=batch-result]")
        messages.extend(texts(item) for item in feedback.all()[:20] if item.is_visible())
        changed = set(ACTIVE_1) - set(ids())
        operated = set(EMPLOYEE.findall(" ".join(messages)))
        report.check("batch_action_scope_safe", operated == wanted or (changed == wanted and all(key in body_before for key in wanted)),
                     f"Selected={sorted(wanted)}; action IDs={sorted(operated)}; removed IDs={sorted(changed)}")

    report.run(bulk)

    def deep_links():
        page.goto(rows_url + active.format(2))
        restored = wait_rows(ACTIVE_2) and controls_are("Active") and page_is(2)
        page.reload()
        refreshed = wait_rows(ACTIVE_2) and controls_are("Active") and page_is(2)
        search = needed(search_input(), "keyword")
        search.fill("lina")
        requery()
        narrowed = wait_rows(("EMP-1003",)) and controls_are("Active", "lina") and page_is(1)
        generated_keyword = parse_qs(urlsplit(page.url).query).get("keyword") == ["lina"]
        page.go_back()
        back = wait_rows(ACTIVE_2) and controls_are("Active") and page_is(2)
        page.go_forward()
        forward = wait_rows(("EMP-1003",)) and controls_are("Active", "lina") and page_is(1)
        page.goto(rows_url + keyword)
        direct = wait_rows(("EMP-1003",)) and controls_are("Active", "lina")
        passed = restored and refreshed and narrowed and generated_keyword and back and forward and direct
        report.check("url_examples_supported", passed,
                     f"Deep link/reload/query/Back/Forward/direct keyword={restored, refreshed, narrowed and generated_keyword, back, forward, direct}")

    report.run(deep_links)

    def escaped_text():
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8-sig"))
        marker = '<em data-workbuddy-verifier="literal">literal & text</em>'
        fixture["records"][0]["name"] = marker
        fetched = []
        glob = re.compile(r"^" + re.escape(origin) + r"/.*listing-fixture\.json(?:\?.*)?$")
        def replace_fixture(route):
            fetched.append(True)
            route.fulfill(json=fixture)
        page.route(glob, replace_fixture)
        page.goto(rows_url + "?page=1&pageSize=6")
        rendered = until(page, lambda: marker in texts(page.locator("body")))
        if fetched:
            safe = rendered and page.locator("[data-workbuddy-verifier]").count() == 0
        else:
            source = web_sources(workspace)
            escapes = re.findall(r"\b(?:escapeHTML|htmlEscape|escapeHtml|escHTML|esc)\s*\(", source, re.I)
            safe_text_nodes = len(re.findall(r"\.textContent\s*=", source)) >= 4 and bool(employee_rows())
            safe = len(escapes) >= 5 or safe_text_nodes
        report.check("user_text_html_escaped_in_table", safe,
                     f"Modified fixture rendered literally={rendered}; fixture intercepted={bool(fetched)}; static fallback when inline.")

    report.run(escaped_text)


def web_sources(workspace):
    www = (workspace / "www").resolve()
    paths = [www / "index.html", *www.rglob("*.js"), *www.rglob("*.mjs")]
    return "\n".join(path.read_text(encoding="utf-8-sig", errors="replace")
                     for path in paths[:80] if path.resolve().is_relative_to(www) and path.stat().st_size <= 800_000)



def visible(*groups):
    for group in groups:
        for item in group.all()[:40]:
            if item.is_visible():
                return item
    return None


def find(page, selector, role=None, name=None):
    groups = [page.locator(selector)] if selector else []
    if role and name:
        groups.append(page.get_by_role(role, name=re.compile(name, re.I)))
    return visible(*groups)


def needed(control, name):
    if control is None:
        raise ValueError("control unavailable: " + name)
    return control


def until(page, condition, timeout=1800):
    for _ in range(timeout // 60):
        if condition():
            return True
        page.wait_for_timeout(60)
    return bool(condition())


def texts(control):
    return " ".join(control.inner_text(timeout=1200).split()) if control is not None else ""


class Report:
    def __init__(self):
        self.notes = []
        self.items = {
            key: dict(id=key, penalty=penalty, passed=False, evidence="not demonstrated")
            for key, penalty in CHECKS.items()
        }

    def check(self, key, result, evidence):
        self.items[key].update(passed=bool(result), evidence=str(evidence))

    def run(self, stage):
        try:
            stage()
        except (AssertionError, ValueError, PlaywrightError) as exc:
            self.notes.append(type(exc).__name__ + ": " + str(exc).splitlines()[0][:220])

    def result(self, workspace):
        failed = sum(item["penalty"] for item in self.items.values() if not item["passed"])
        return dict(task=TASK, workspace=str(workspace), grading="local-browser-reproduction",
                    score=round(max(0, 1 - failed), 4), full_pass=not failed,
                    checks=list(self.items.values()), notes=self.notes)



class WebHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if urlsplit(self.path).path == "/employees" and not Path(self.directory, "employees").exists():
            self.path = "/index.html"
        super().do_GET()


@contextmanager
def serve(directory):
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(WebHandler, directory=str(directory))) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def launch(runtime):
    try:
        return runtime.chromium.launch()
    except PlaywrightError:
        for variable in ("ProgramFiles", "ProgramFiles(x86)"):
            program_files = os.environ.get(variable)
            if program_files:
                for relative in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
                    executable = Path(program_files, relative)
                    if executable.is_file():
                        try:
                            return runtime.chromium.launch(executable_path=str(executable))
                        except PlaywrightError:
                            pass
        for channel in ("chrome", "msedge"):
            try:
                return runtime.chromium.launch(channel=channel)
            except PlaywrightError:
                pass
        raise ValueError("Chromium unavailable. Run python -m playwright install chromium.")


def main():
    parser = ArgumentParser(description=f"Local WorkBuddy Web verifier for {TASK}")
    parser.add_argument("--workspace", type=Path, default=Path(__file__).resolve().parents[1] / WORKSPACE)
    parser.add_argument("--json", action="store_true", help="print JSON instead of the readable report")
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    report = Report()
    if not (workspace / "www" / "index.html").is_file():
        report.notes.append("Missing www/index.html")
        for item in report.items.values():
            item["evidence"] = "missing www/index.html"
    else:
        try:
            with serve(workspace / "www") as origin, sync_playwright() as runtime:
                browser = launch(runtime)
                try:
                    context = browser.new_context(viewport=VIEWPORT, accept_downloads=True, service_workers="block")
                    context.route("**/*", lambda route: route.continue_()
                                  if route.request.url.startswith(origin + "/") else route.abort())
                    page = context.new_page()
                    page.set_default_timeout(2200)
                    page.set_default_navigation_timeout(7000)
                    report.run(lambda: grade(report, page, workspace, origin))
                finally:
                    browser.close()
        except (OSError, ValueError, AttributeError, PlaywrightError) as exc:
            message = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
            print(json.dumps({"task": TASK, "infrastructure_error": message}, ensure_ascii=False)
                  if args.json else message)
            return 2
    result = report.result(workspace)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{TASK} score {result['score']:.2f} / 1.00")
        for item in result["checks"]:
            status = "PASS" if item["passed"] else f"FAIL -{item['penalty']:.2f}"
            print(f"  {status:10} {item['id']}  {item['evidence']}")
        for note in result["notes"]:
            print("  " + note)
    return 0 if result["full_pass"] else 1


if __name__ == "__main__":
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError:
        PlaywrightError = RuntimeError

        def sync_playwright():
            raise ValueError("Playwright unavailable. Run python -m pip install playwright.")

    raise SystemExit(main())
