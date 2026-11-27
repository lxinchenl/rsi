import json
import os
import re
from argparse import ArgumentParser
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

TASK = "T11"
WORKSPACE = "train/search-suggest-error-handling-L3-011"
VIEWPORT = {"width": 1240, "height": 900}
CHECKS = {
    "html_error_no_blank_page": .30,
    "normal_result_still_works": .30,
    "render_failure_fallback_present": .30,
    "defensive_content_type_and_parse": .30,
    "error_state_visually_distinct": .10,
}


def grade(report, page, workspace, origin):
    page.goto(origin + "/")
    editor = needed(find(page, "#suggest-input, input[type=search]", "textbox", "search|query"),
                    "suggest search input")
    scope = find(page, "#scope-select, select[name*=scope]", "combobox", "scope")
    mode = find(page, "#sim-mode, select[name*=mode]", "combobox", "mode|response")
    repro = find(page, "#run-repro", "button", "reproduce|run repro")
    panel = find(page, "#suggest-panel, [data-state]", "region", "suggestions")
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    requests = []
    response_kind = {"value": "ok"}

    def fake_suggest(route):
        kind = response_kind["value"]
        if kind == "ok":
            route.continue_()
            return
        requests.append(kind)
        responses = {
            "html-502": (502, "text/html", "<html><body>Bad Gateway</body></html>"),
            "malformed-json": (200, "application/json", '{"results": [}'),
            "wrong-content-type": (200, "text/html", '{"results": []}'),
        }
        status, mime, body = responses[kind]
        route.fulfill(status=status, content_type=mime, body=body)

    page.route(re.compile(r"^" + re.escape(origin) + r"/(?:api/.*suggest|suggest(?:/|\?|$))", re.I),
               fake_suggest)

    def retry():
        return find(page, '[data-action=retry]', "button", r"^retry$|try again")

    def snapshot():
        region = panel or page.locator("body")
        return region.evaluate("""el => {
            const state = el.querySelector('[role=alert], .state, .state-card, [class*=error], [class*=empty]') || el;
            const style = getComputedStyle(state);
            return [state.className, state.getAttribute('role'), style.color, style.backgroundColor,
                    style.borderColor, !!state.querySelector('svg, [aria-hidden=true]')];
        }""")

    def search(query, scope_value, kind, settled):
        response_kind["value"] = kind
        if scope is not None:
            choices = scope.locator("option").evaluate_all("els => els.map(e => e.value)")
            if scope_value in choices:
                scope.select_option(scope_value)
        simulated = False
        if mode is not None:
            choices = mode.locator("option").evaluate_all("els => els.map(e => e.value)")
            if kind in choices:
                mode.select_option(kind)
                simulated = True
        before = len(requests)
        editor.fill(query)
        if kind == "html-502" and repro is not None and not simulated:
            repro.click()
            simulated = True
        else:
            editor.press("Enter")
        passed = until(page, settled)
        return passed, (kind == "ok" or simulated or kind in requests[before:])

    def fallback():
        content = texts(panel or page.locator("body"))
        message = re.search(r"temporarily unavailable|search (?:failed|error)|could not (?:load|search)|something went wrong|service unavailable", content, re.I)
        return bool(message and retry() and not re.search(r"<(?:html|body)\b", content, re.I))

    def normal():
        found, _ = search("ops-alert", "notification_rule", "ok",
                          lambda: "Ops Alert Default" in texts(panel or page.locator("body")))
        option = find(page, ".result[data-id]", "option", "Ops Alert Default")
        chosen = False
        if found and option is not None:
            option.click()
            chosen = (option.get_attribute("aria-selected") == "true" or
                      bool(re.search(r"Selected Ops Alert|Ops Alert.*details", texts(page.locator("body")), re.I)))
        names = texts(panel or page.locator("body"))
        report.check("normal_result_still_works",
                     found and "Ops Alert Pager" in names and "Ops Alert Escalation" in names and chosen,
                     f"ops-alert returned expected suggestions; selection observable={chosen}")

    report.run(normal)

    def faults():
        empty, _ = search("ops-alert-west", "notification_rule", "ok",
                          lambda: bool(re.search(r"no (?:matches|suggestions|results)|0 results",
                                                 texts(panel or page.locator("body")), re.I)))
        empty_style = snapshot()
        empty = empty and not fallback()
        page.reload()
        shown, probed = search("channel:webhook", "integration_endpoint", "html-502", fallback)
        error_style = snapshot()
        shell = editor.is_visible() and bool(texts(page.locator("body")))
        report.check("html_error_no_blank_page", probed and shell,
                     f"HTML 502 exercised={probed}; search shell remains visible={shell}")
        report.check("render_failure_fallback_present", probed and shown,
                     "Failure needs a visible service error and Retry action.")
        report.check("error_state_visually_distinct", empty and shown and error_style != empty_style,
                     f"Empty and error states have different visible treatments={error_style != empty_style}")
        failures = []
        for kind in ("malformed-json", "wrong-content-type"):
            page.reload()
            ok, tested = search("channel:webhook", "integration_endpoint", kind, fallback)
            failures.append(ok and tested)
        report.check("defensive_content_type_and_parse", empty and shown and probed and all(failures) and not errors,
                     f"valid empty={empty}; HTML 502={shown and probed}; malformed/content-type={failures}")

    report.run(faults)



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
