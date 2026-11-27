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

TASK = "T37"
WORKSPACE = "train/csv-import-mapping-wizard-L4-037"
VIEWPORT = {"width": 1280, "height": 900}
CHECKS = {
    "upload_or_sample_loaded": .30,
    "field_mapping_controls": .20,
    "required_mapping_validation": .30,
    "error_rows_detected": .30,
    "preview_matches_golden": .30,
    "wizard_layout_readability": .20,
    "remapping_recomputes_preview_and_error_rows": .30,
    "export_payload_reflects_latest_valid_mapping_only": .30,
    "invalid_mapping_blocks_export_then_recovery_exports_current_rows": .30,
    "type_and_rule_errors_reference_source_rows": .20,
    "alternate_schema_mapping_path_is_not_hardcoded_to_sample_headers": .20,
    "export_import_roundtrip_or_copy_payload_is_machine_parseable": .20,
}
FIELDS = {"fullName": "Name", "phone": "Mobile", "signupDate": "Signup Date", "plan": "Plan", "owner": "Owner"}
LABELS = {"fullName": r"full\s*name", "phone": r"phone", "signupDate": r"signup\s*date", "plan": r"plan", "owner": r"owner"}
SAMPLE = Path(__file__).resolve().parents[1] / WORKSPACE / "public-assets/data/customer-upload.csv"
ALTERNATE = """Person,Mobile,Joined,Tier,Manager,Alt Phone
Alice Zhang,13800001111,2026/05/01,Pro,Lina,13911110001
Bob Li,,2026/05/03,Free,Ken,13911110002
Chen Wei,13600002222,not-a-date,Team,Ken,13911110003
Dana Xu,13700003333,2026/05/04,Pro,Mia,
"""


def grade(report, page, workspace, origin):
    page.add_init_script("""() => {
        window.copiedByVerifier = '';
        if (navigator.clipboard) Object.defineProperty(navigator.clipboard, 'writeText',
            {configurable:true, value: async value => { window.copiedByVerifier = value; }});
    }""")
    page.goto(origin + "/")

    def button(css, name):
        return find(page, css, "button", name)

    def select(field):
        associated = page.get_by_label(re.compile(LABELS[field], re.I))
        return visible(page.locator(f'select[data-field={field}], select[name={field}], select#{field}'),
                       associated.and_(page.locator("select")),
                       page.get_by_role("row", name=re.compile(LABELS[field], re.I)).locator("select"))

    def choose(field, label):
        control = needed(select(field), "mapping " + field)
        for option in control.locator("option").all():
            if label is None:
                matches = (option.get_attribute("value") in ("", "-1") or
                           re.search(r"unmapped|ignore|^[- ]*(?:select|choose)", option.inner_text(), re.I))
            else:
                matches = option.inner_text().strip().casefold() == label.casefold()
            if matches:
                control.select_option(value=option.evaluate("item => item.value"))
                return
        raise ValueError("mapping option unavailable: " + str(label))

    def open_mapping():
        if select("phone") is None:
            control = button("#to-mapping", r"continue|next|start mapping")
            if control is not None and control.is_enabled():
                control.click()
        return until(page, lambda: select("phone") is not None)

    def load_csv(payload, use_sample=False):
        files = page.locator("input[type=file]")
        if files.count():
            files.first.set_input_files(payload)
        elif use_sample:
            needed(button("#sample-btn", r"sample|bundled"), "sample CSV").click()
        else:
            raise ValueError("alternative CSV needs a file input")
        return open_mapping()

    def preview():
        needed(button("#to-preview", r"validat.*preview|continue.*preview|^preview$"), "preview action").click()
        return visible(page.locator("#preview-cards, #valid-table-wrap"),
                       page.get_by_role("heading", name=re.compile("preview", re.I)))

    def preview_text():
        region = visible(page.locator("#step-preview, [data-step=preview], #panel-preview"))
        return texts(region or page.locator("body"))

    def preview_decisions(valid, invalid):
        accepted = visible(page.locator("#valid-table-wrap, [data-testid*=valid-rows]:not([data-testid*=invalid])"))
        rejected = visible(page.locator("#error-table-wrap, [data-testid*=error-rows]"))
        if accepted is None or rejected is None:
            all_text = preview_text()
            return bool(re.search(r"valid rows\s+" + str(len(valid)), all_text, re.I)
                        and re.search(r"error rows\s+" + str(len(invalid)), all_text, re.I)
                        and all(token in all_text for token in (*valid, *invalid)))
        return all(token in texts(accepted) for token in valid) and all(token in texts(rejected) for token in invalid)

    def not_exportable():
        advance = button("#to-preview", r"validat.*preview|continue.*preview|^preview$")
        if advance is not None and advance.is_enabled():
            advance.click()
        explanation = texts(page.locator("body"))
        missing = bool(re.search(r"(required mappings?|incomplete|unmapped|required field|missing)", explanation, re.I))
        export = button("#to-export, #download-btn", r"continue.*export|download.*json|^export$")
        shown_preview = visible(page.locator("#valid-table-wrap, #preview-cards")) is not None
        return missing and not shown_preview and (export is None or not export.is_enabled())

    def payload():
        control = button("#to-export", r"continue.*export")
        if control is not None:
            control.click()
        download = button("#download-btn", r"download.*(?:json|import)|export.*json")
        if download is not None:
            try:
                with page.expect_download(timeout=1600) as event:
                    download.click()
                return json.loads(Path(event.value.path()).read_text(encoding="utf-8-sig"))
            except PlaywrightError:
                pass
        copy = needed(button("#copy-btn, #copy-json-preview", r"copy.*(?:json|payload)"), "download or copy JSON")
        copy.click()
        if until(page, lambda: bool(page.evaluate("window.copiedByVerifier")), timeout=900):
            return json.loads(page.evaluate("window.copiedByVerifier"))
        raise ValueError("exported JSON was not observable")

    def record_rows(data, group):
        if not isinstance(data, dict):
            return []
        alternatives = {"validRows": ("validRows", "valid_rows", "records"),
                        "errorRows": ("errorRows", "error_rows", "invalidRows")}
        candidate = next((data[key] for key in alternatives[group] if isinstance(data.get(key), list)), [])
        return [row for row in candidate if isinstance(row, dict)]

    def field(row, target):
        record = row.get("record", row.get("normalized", row))
        return record.get(target) if isinstance(record, dict) else None

    def latest(data):
        accepted = record_rows(data, "validRows")
        invalid = record_rows(data, "errorRows")
        actual = [(field(row, "fullName"), field(row, "phone"), field(row, "signupDate")) for row in accepted]
        expected = [("Alice Zhang", "13911110001", "2026-05-01"), ("Bob Li", "13911110002", "2026-05-03")]
        mappings = data.get("mapping")
        mapping = mappings.get("phone") if isinstance(mappings, dict) else None
        source = mapping.get("sourceColumn") if isinstance(mapping, dict) else mapping
        errors = {field(row, "fullName") for row in invalid}
        correct = len(actual) == 2 and all(row in actual for row in expected) and \
            errors == {"Chen Wei", "Dana Xu"} and source == "Alt Phone"
        return correct, actual

    def sample_workflow():
        loaded = load_csv(str(SAMPLE), use_sample=True)
        report.check("upload_or_sample_loaded", loaded, "Bundled CSV reached field mapping.")
        options = [select(key) is not None and len(select(key).locator("option").all()) >= 3 for key in FIELDS]
        report.check("field_mapping_controls", all(options), f"Required and optional selectors={options}")
        for target, label in FIELDS.items():
            choose(target, label)
        choose("phone", None)
        blocked = not_exportable()
        report.check("required_mapping_validation", blocked, "Unmapped required phone cannot enter preview/export.")
        choose("phone", "Mobile")
        preview()
        body = preview_text()
        decisions = preview_decisions(("Alice Zhang", "Dana Xu"), ("Bob Li", "Chen Wei"))
        phone_error = bool(re.search(r"phone.{0,90}(?:empty|required|missing)", body, re.I))
        date_error = "not-a-date" in body and bool(re.search(r"date|cannot be parsed", body, re.I))
        report.check("error_rows_detected", decisions and phone_error and date_error,
                     f"Row-level phone and date errors={phone_error, date_error}")
        report.check("preview_matches_golden", decisions and "2026-05-01" in body and "2026-05-04" in body,
                     "Sample preview contains the expected valid/error rows and normalized dates.")
        geometry = page.evaluate("""() => ({
            noOverflow: document.documentElement.scrollWidth <= innerWidth + 2,
            tables: [...document.querySelectorAll('table')].filter(el => el.getClientRects().length)
                .filter(el => el.getBoundingClientRect().height >= 35).length
        })""")
        report.check("wizard_layout_readability", loaded and all(options) and geometry["noOverflow"]
                     and geometry["tables"] >= 2 and button("#to-export", r"export") is not None,
                     f"Desktop layout proxy; visible preview tables={geometry['tables']}; page fits={geometry['noOverflow']}")

    report.run(sample_workflow)

    def alternate_workflow():
        page.reload()
        upload = {"name": "alternate.csv", "mimeType": "text/csv", "buffer": ALTERNATE.encode("utf-8")}
        if not load_csv(upload):
            raise ValueError("alternate upload did not reach mapping")
        for target, label in {"fullName": "Person", "phone": "Mobile", "signupDate": "Joined",
                              "plan": "Tier", "owner": "Manager"}.items():
            choose(target, label)
        preview()
        original = preview_decisions(("Alice Zhang", "Dana Xu"), ("Bob Li", "Chen Wei"))
        needed(button("#preview-back", r"back.*mapping|edit.*mapping"), "back to mapping").click()
        choose("phone", None)
        blocked = not_exportable()
        choose("phone", "Alt Phone")
        preview()
        body = preview_text()
        remapped = preview_decisions(("Alice Zhang", "Bob Li", "13911110002"), ("Chen Wei", "Dana Xu"))
        report.check("remapping_recomputes_preview_and_error_rows", original and remapped,
                     "Changing phone mapping moves Bob into valid rows and Dana into error rows.")
        row_context = bool(re.search(r"(?:source )?(?:line|row)\s*(?:#\s*)?5\b", body, re.I)
                           and re.search(r"(?:source )?(?:line|row)\s*(?:#\s*)?4\b", body, re.I))
        report.check("type_and_rule_errors_reference_source_rows", remapped and row_context and "not-a-date" in body,
                     f"Remapped date/phone errors retain source-line context={row_context}")
        data = payload()
        if not isinstance(data, dict):
            raise ValueError("expected a structured JSON export object")
        current, rows = latest(data)
        report.check("alternate_schema_mapping_path_is_not_hardcoded_to_sample_headers", remapped and current,
                     "Renamed headers and an alternate phone column drive preview and export.")
        report.check("export_payload_reflects_latest_valid_mapping_only", current, f"Exported normalized records={rows}")
        report.check("invalid_mapping_blocks_export_then_recovery_exports_current_rows", blocked and current,
                     f"Invalid state blocked={blocked}; recovered export matches current rows={current}")
        valid = record_rows(data, "validRows")
        invalid = record_rows(data, "errorRows")
        parseable = bool(data.get("mapping") and valid and invalid and
                         all(isinstance(row.get("sourceRowNumber", row.get("sourceLine")), int) for row in valid + invalid) and
                         all(row.get("errors") or row.get("reason") for row in invalid))
        report.check("export_import_roundtrip_or_copy_payload_is_machine_parseable", parseable,
                     "Actual download/copy parses and includes mappings, source rows, and error reasons.")

    report.run(alternate_workflow)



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
