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

TASK = "T42"
WORKSPACE = "train/kanban-drag-state-L3-042"
VIEWPORT = {"width": 1280, "height": 920}
CHECKS = {
    "columns_and_cards_render": .30,
    "move_card_supported": .30,
    "wip_limit_enforced": .30,
    "state_persistence": .30,
    "observable_state_summary": .20,
    "kanban_visual_integrity": .20,
    "export_state_action_present": .30,
    "wip_warning_uses_aria_live": .30,
    "column_visual_separation": .20,
}


def grade(report, page, workspace, origin):
    page.goto(origin + "/")
    titles = {"a": "Complete login empty state", "b": "Fix billing filter",
              "c": "Update help docs", "d": "Publish rollout notes"}
    columns = {"todo": r"to do|todo", "doing": r"doing|in progress", "done": r"done"}
    expected = {"todo": ("a",), "doing": ("b", "c"), "done": ("d",)}

    def lane(name):
        by_id = page.locator(f'[data-column-id="{name}"]:not([data-task-id]), #lane-{name}')
        by_heading = page.get_by_role("heading", name=re.compile("^(" + columns[name] + ")$", re.I))
        return visible(by_id, by_heading.locator("..").locator(".."))

    def card(container, name):
        return visible(container.locator(f'[data-task-id="{name}"], [data-card-id="{name}"]'),
                       container.get_by_text(titles[name], exact=True))

    def state():
        result = {}
        for name in columns:
            box = lane(name)
            if box is None:
                result[name] = ()
                continue
            content = texts(box)
            result[name] = tuple(sorted((item for item in titles if card(box, item) is not None),
                                        key=lambda item: content.find(titles[item])))
        return result

    def drop(item, start, end):
        source_lane = needed(lane(start), start)
        source = needed(card(source_lane, item), titles[item])
        destination = needed(lane(end), end)
        drop_zone = visible(destination.locator("[data-card-list], [data-dropzone], .card-list, .drop-zone"))
        target = drop_zone if drop_zone is not None else destination
        source.drag_to(target, timeout=1800)
        page.wait_for_timeout(180)
        if item in state()[end]:
            return
        menu = find(page, f'[data-task-id="{item}"] button[aria-label*=Move]', "button", r"move (?:card|task)")
        if menu is not None and end != "doing":
            menu.click()
            choice = find(page, "", "button", columns[end])
            if choice is not None:
                choice.click()

    until(page, lambda: state() == expected)
    seeded = state()
    report.check("columns_and_cards_render", seeded == expected, seeded)
    lanes = [lane(name) for name in columns]
    if all(item is not None for item in lanes):
        geometry = [item.bounding_box() for item in lanes]
        if all(geometry):
            gaps = [next_box["x"] - (box["x"] + box["width"])
                    for box, next_box in zip(geometry, geometry[1:])]
            in_view = all(box["width"] >= 140 and box["x"] + box["width"] <= VIEWPORT["width"] + 1
                          for box in geometry)
            card_bounds = [card(lane(col), item).bounding_box() for col in columns
                           for item in seeded[col]]
            report.check("kanban_visual_integrity", in_view and min(gaps) >= 0 and
                         all(box and box["height"] >= 30 for box in card_bounds),
                         f"Desktop geometry proxy; widths={[round(box['width']) for box in geometry]}")
            colors = [item.evaluate("el => getComputedStyle(el).backgroundColor") for item in lanes]
            borders = [item.evaluate("el => parseFloat(getComputedStyle(el).borderRightWidth)") for item in lanes]
            separated = min(gaps) >= 8 or len(set(colors)) > 1 or all(borders)
            report.check("column_visual_separation", separated,
                         f"Desktop spacing proxy; gaps={[round(gap) for gap in gaps]} px; column borders={borders}")

    def warning():
        alerts = page.locator("[aria-live], [role=alert], [role=status], #board-warning")
        for el in alerts.all()[:30]:
            if el.is_visible() and re.search(r"(limit|full|capacity|cannot move|over limit)", texts(el), re.I):
                return el
        return None

    def wip():
        before = state()
        drop("a", "todo", "doing")
        until(page, lambda: warning() is not None, timeout=720)
        alert = warning()
        limited = len(before["doing"]) == 2 and alert is not None and (
            "a" not in state()["doing"] or len(state()["doing"]) > 2)
        report.check("wip_limit_enforced", limited,
                     texts(alert) if alert is not None else "No visible WIP-limit feedback.")
        live_region = page.locator('[aria-live=polite], [aria-live=assertive], [role=alert], [role=status]')
        report.check("wip_warning_uses_aria_live", live_region.count() > 0,
                     f"Board exposes {live_region.count()} status/alert live region(s).")

    report.run(wip)

    def transition():
        before = state()
        drop("d", "done", "todo")
        moved = until(page, lambda: "d" in state()["todo"] and "d" not in state()["done"])
        current = state()
        report.check("move_card_supported", moved and before != current, current)
        observed = []
        for col in columns:
            section = needed(lane(col), col)
            summary = visible(section.locator("[data-count-badge], .lane-count, [class*=count]"))
            if summary is not None:
                observed.append(bool(re.match(r"\s*" + str(len(current[col])) + r"\b", texts(summary))))
            else:
                label = section.get_attribute("aria-label") or ""
                observed.append(bool(re.search(r"\b" + str(len(current[col])) + r"\s+cards?\b", label)))
        report.check("observable_state_summary", moved and all(observed), f"Current per-column counts={observed}")
        page.reload()
        persistent = moved and until(page, lambda: state() == current)
        report.check("state_persistence", persistent, f"Before refresh={current}; after={state()}")

    report.run(transition)

    def export():
        label = re.compile(r"\bexport\b|copy.*(?:state|json)", re.I)
        control = visible(page.locator("[data-export-state], [data-testid*=export]"),
                          page.get_by_role("button", name=label), page.get_by_role("link", name=label))
        source = (workspace / "www" / "index.html").read_text(encoding="utf-8-sig", errors="replace")
        source_signal = bool(re.search(r"""clipboard\s*\.\s*writeText\s*\(|data-testid\s*=\s*["'][^"']*export""",
                                       source, re.I))
        report.check("export_state_action_present", control is not None or source_signal,
                     f"Visible export/copy action={control is not None}; official HTML source signal={source_signal}")

    report.run(export)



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
