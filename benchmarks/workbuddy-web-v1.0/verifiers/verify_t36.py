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

TASK = "T36"
WORKSPACE = "holdout/mobile-booking-flow-L4-036"
VIEWPORT = {"width": 390, "height": 844}
CHECKS = {
    "service_and_slot_data_used": .30,
    "sold_out_slot_disabled": .30,
    "form_validation": .30,
    "review_step_correct": .20,
    "submitted_payload_correct": .30,
    "mobile_visual_finish": .20,
    "submit_booking_id_visible": .20,
    "mobile_safe_area_inset": .10,
    "review_edit_updates_payload": .30,
    "duplicate_submit_prevented": .20,
    "post_submit_slot_reserved_state": .30,
    "compound_review_edit_reprices_and_submits_latest_state": .30,
    "fresh_booking_resets_contact_but_preserves_reserved_slot": .20,
    "validation_errors_clear_after_correction": .30,
    "reserved_slot_survives_review_restart_path": .30,
}
CONTACT_NAME = "Morgan Workbuddy"
CONTACT_PHONE = "13855550127"
CATALOG = {"haircut": ("Basic Haircut", 45, 98), "color": ("Hair Coloring and Care", 120, 328),
           "spa": ("Scalp Care", 60, 168)}
SLOTS = {"s1": "10:00", "s2": "13:30", "s3": "16:00"}


def grade(report, page, workspace, origin):
    page.goto(origin + "/")

    def control(css, name, roles=("button", "link")):
        groups = [page.locator(css)] if css else []
        groups += [page.get_by_role(role, name=re.compile(name, re.I)) for role in roles]
        return visible(*groups)

    def advance():
        return control("[data-action=next], #next, #to-review", r"^next|continue|review booking|review appointment|review details|^review$")

    def confirm():
        return control("[data-action=confirm], #confirm-booking, #confirm",
                       r"^confirm(?: (?:booking|appointment|reservation|details))?$|^submit booking$|^book now$|^finalize")

    def restart():
        return control("[data-action=restart], #book-again, #new-booking",
                       r"book another|new booking|start (?:a )?new|book again|start over|make another")

    def back():
        return control("[data-action=back], #back",
                       r"\bback\b|^previous$|^edit$|edit (?:booking|selection|details)")

    def booking_option(key, title, kind):
        css = (f'button[data-{kind}-id="{key}"], [role=radio][data-{kind}-id="{key}"],'
               f' label[for="{key}"], label[data-{kind}-id="{key}"], [data-testid="{kind}-{key}"],'
               f' [data-{kind}-id="{key}"][tabindex]')
        item = control(css, re.escape(title), ("button", "radio", "option"))
        if item is not None:
            return item
        return visible(page.locator(f'[data-{kind}-id="{key}"], label').filter(has_text=re.compile(re.escape(title), re.I)))

    def service(key):
        return booking_option(key, CATALOG[key][0], "service")

    def slot(key):
        return booking_option(key, SLOTS[key], "slot")

    def body():
        return texts(page.locator("body"))

    def choose(check, label):
        item = needed(check(), label)
        if item.get_attribute("type") == "radio":
            item.check()
        else:
            item.click()

    def off(item, unavailable=False):
        if item is None:
            return unavailable
        label = (item.get_attribute("aria-label") or "") + " " + texts(item)
        label += item.evaluate("el => ' ' + Array.from(el.labels || []).map(label => label.innerText).join(' ')")
        nested_disabled = item.locator("input:disabled, button:disabled").count() > 0
        is_blocked = item.is_disabled() or nested_disabled or item.get_attribute("aria-disabled") == "true"
        return is_blocked and bool(re.search(r"sold\s*out|unavailable|reserved|booked|full|0 left", label, re.I))

    def contact():
        name = visible(page.locator("input[name*=name i], #customer-name, #name"),
                       page.get_by_role("textbox", name=re.compile("name", re.I)))
        phone = visible(page.locator("input[type=tel], input[name*=phone i], #phone"),
                        page.get_by_role("textbox", name=re.compile("phone|mobile", re.I)))
        return name, phone

    def progress_until(predicate, description, max_steps=5):
        for _ in range(max_steps):
            if predicate():
                return
            needed(advance(), "continue to " + description).click()
        if not predicate():
            raise ValueError("workflow did not reach " + description)

    def review_text():
        box = visible(page.locator("#review, #booking-review, [data-step=review], [data-testid=booking-review]"))
        return texts(box or page.locator("body"))

    def summary(content, chosen_service, chosen_slot):
        title, duration, price = CATALOG[chosen_service]
        expected = (title, SLOTS[chosen_slot], CONTACT_NAME, CONTACT_PHONE)
        return all(item.casefold() in content.casefold() for item in expected) and \
            all(re.search(r"(?<!\d)" + str(number) + r"(?!\d)", content) for number in (duration, price))

    def field_error(item, pattern):
        message = visible(page.locator("[role=alert], [aria-live], .error, .field-error, [class*=error-message]"))
        phrase = texts(message) + " " + body()
        return item.get_attribute("aria-invalid") == "true" or \
            bool(item.evaluate("el => !el.validity.valid && !!el.validationMessage")) or \
            bool(re.search(pattern, phrase, re.I))

    def mobile_geometry():
        return page.evaluate("""() => {
            const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
            const actions = [...document.querySelectorAll('button, input[type=submit]')].filter(visible);
            const actionable = actions.filter(el => !el.disabled && el.getAttribute('aria-disabled') !== 'true');
            const root = document.scrollingElement;
            const x = root.scrollLeft, y = root.scrollTop;
            root.scrollTop = root.scrollHeight;
            const footers = [...document.querySelectorAll('body *')].filter(el => {
                if (!visible(el)) return false;
                const css = getComputedStyle(el), rect = el.getBoundingClientRect();
                return ['fixed', 'sticky'].includes(css.position) && rect.top >= innerHeight / 2
                    && rect.bottom >= innerHeight - 36 && rect.width >= innerWidth * .55
                    && !!el.querySelector('button, input[type=submit]');
            });
            const fields = [...document.querySelectorAll('main input, main [role=alert], main p, main li, main dt, main dd, form input')]
                .filter(el => visible(el) && !footers.some(footer => footer.contains(el)));
            const tail = fields.length ? fields.at(-1).getBoundingClientRect() : null;
            const clear = !tail || !footers.length || tail.bottom <= Math.min(...footers.map(el => el.getBoundingClientRect().top)) + 2;
            const result = {fits: root.scrollWidth <= innerWidth + 2,
                usable: actionable.some(el => el.getBoundingClientRect().height >= 39), clear,
                footer: footers.length > 0};
            root.scrollTo(x, y);
            return result;
        }""")

    facts = {"first_review": False, "edited_review": False}
    geometry = [mobile_geometry()]

    def initial_review():
        catalog = {key: service(key) is not None for key in CATALOG}
        catalog_details = all(re.search(r"(?<!\d)" + str(number) + r"(?!\d)", body())
                              for _, duration, price in CATALOG.values() for number in (duration, price))
        entry_action = advance()
        if entry_action is not None and entry_action.is_enabled():
            entry_action.click()
        absence = re.compile(r"(?:select|choose|required|pick).{0,38}(?:service|slot|time)|(?:service|slot|time).{0,30}required", re.I)
        missing = bool(absence.search(body())) and confirm() is None
        if service("haircut") is None:
            candidate = back()
            if candidate is not None:
                candidate.click()
        choose(lambda: service("haircut"), "Basic Haircut")
        progress_until(lambda: slot("s1") is not None, "slots")
        in_stock = [slot(key) is not None for key in SLOTS]
        soldout = off(slot("s2"))
        report.check("service_and_slot_data_used", all(catalog.values()) and catalog_details and all(in_stock),
                     f"Catalog options={catalog}; prices/durations visible={catalog_details}; inventory controls={in_stock}")
        report.check("sold_out_slot_disabled", soldout, "13:30 visibly sold out and disabled.")
        choose(lambda: slot("s1"), "10:00")
        progress_until(lambda: all(item is not None for item in contact()), "contact")
        name, phone = contact()
        name.fill("")
        phone.fill("123")
        invalid = needed(advance(), "review action")
        if invalid.is_enabled():
            invalid.click()
        no_review = confirm() is None
        name_error = field_error(name, r"(?:name.{0,30}(?:required|missing)|(?:enter|provide).{0,20}name)")
        phone_error = field_error(phone, r"(?:invalid phone|phone.{0,35}(?:11 digits|invalid|required))")
        report.check("form_validation", missing and no_review and name_error and phone_error,
                     f"Missing choice blocked with guidance={missing}; incorrect contact blocked={no_review}; errors={name_error, phone_error}")
        geometry.append(mobile_geometry())
        name.fill(CONTACT_NAME)
        phone.fill(CONTACT_PHONE)
        needed(advance(), "review after correcting contact").click()
        good = confirm() is not None and summary(review_text(), "haircut", "s1") and back() is not None
        facts["first_review"] = good
        report.check("review_step_correct", good, "Initial review shows service, time, contact, duration, price, and edit action.")
        error_text = re.search(r"invalid phone|phone.{0,25}must be 11|name is required", review_text(), re.I)
        report.check("validation_errors_clear_after_correction", no_review and name_error and phone_error and good and not error_text,
                     "Invalid contact is blocked; the corrected draft reaches review without visible stale errors.")
        geometry.append(mobile_geometry())

    report.run(initial_review)

    def edit_review():
        needed(back(), "edit/back from review").click()
        for _ in range(4):
            if service("color") is not None:
                break
            needed(back(), "back to service selection").click()
        choose(lambda: service("color"), "Hair Coloring and Care")
        progress_until(lambda: slot("s3") is not None, "edit slots")
        choose(lambda: slot("s3"), "16:00")
        progress_until(lambda: all(item is not None for item in contact()) or confirm() is not None, "edited review")
        if confirm() is None:
            name, phone = contact()
            name.fill(CONTACT_NAME)
            phone.fill(CONTACT_PHONE)
            needed(advance(), "review latest choices").click()
        text = review_text()
        facts["edited_review"] = confirm() is not None and summary(text, "color", "s3") and \
            CATALOG["haircut"][0] not in text and SLOTS["s1"] not in text
        geometry.append(mobile_geometry())

    report.run(edit_review)

    def payloads():
        raw = page.evaluate("""() => {
            const displayed = [...document.querySelectorAll('pre, script[type="application/json"], [data-booking-payload], output')]
                .filter(el => el.tagName === 'SCRIPT' || el.getClientRects().length)
                .flatMap(el => [el.textContent, el.getAttribute('data-booking-payload')]);
            for (const storage of [localStorage, sessionStorage]) {
                for (let n = 0; n < storage.length; n++) displayed.push(storage.getItem(storage.key(n)));
            }
            return displayed.filter(s => s && s.length < 100000);
        }""")
        records = []
        for value in raw:
            try:
                records.extend(booking_records(json.loads(value)))
            except ValueError:
                pass
        return records

    def id_text():
        content = body()
        text_id = re.search(r"\b(?:booking|appointment|reference|order)\s*(?:id|number|no\.?|#)\s*[:#]?\s*([A-Za-z0-9_-]{3,})", content, re.I)
        if text_id and re.search(r"[0-9_-]", text_id.group(1)):
            return text_id.group(1)
        code = visible(page.locator("[data-booking-id], #booking-id, [data-testid=booking-id]"))
        return (code.get_attribute("data-booking-id") or texts(code)) if code is not None else None

    def submit():
        action = needed(confirm(), "booking confirmation")
        before = {item["id"] for item in payloads()}
        action.click()
        repeat = confirm()
        if repeat is not None and repeat.is_enabled():
            repeat.click()
        until(page, lambda: bool(id_text() or payloads()))
        first = id_text()
        confirm_again = confirm()
        if confirm_again is not None and confirm_again.is_enabled():
            confirm_again.click()
        page.wait_for_timeout(250)
        records = [item for item in payloads() if item["id"] not in before]
        current = [item for item in records if item["service"] == "color" and item["slot"] == "s3" and
                   item["name"] == CONTACT_NAME and str(item["phone"]) == CONTACT_PHONE and
                   as_number(item["duration"]) == 120 and as_number(item["price"]) == 328]
        unique_ids = {record["id"] for record in records}
        payload_ok = len(unique_ids) == 1 and bool(current) and (not first or first == current[0]["id"])
        report.check("submitted_payload_correct", payload_ok,
                     f"New observable booking IDs={len(unique_ids)}; latest service, slot, contact and price match={bool(current)}")
        stable = bool(first and first == id_text())
        matches = summary(body(), "color", "s3")
        report.check("submit_booking_id_visible", stable and matches, f"Booking ID stable and summary visible={stable, matches}")
        no_duplicate = stable and len(unique_ids) <= 1 and (
            len({json.dumps(item, sort_keys=True) for item in records}) <= 1
            and all(number <= 1 for number in booking_array_counts(page)))
        report.check("duplicate_submit_prevented", no_duplicate,
                     f"Confirmation cannot add a second booking ID={stable}; observed new IDs={len(unique_ids)}")
        edit_ok = facts["first_review"] and facts["edited_review"] and payload_ok
        report.check("review_edit_updates_payload", edit_ok,
                     "Latest choices propagate from edited review to submitted payload.")
        report.check("compound_review_edit_reprices_and_submits_latest_state", edit_ok,
                     "Service and slot both changed, with updated duration and price in review and submitted payload.")
        geometry.append(mobile_geometry())

    report.run(submit)

    def restart_flow():
        if id_text() is None and not payloads():
            raise ValueError("no observable completed booking before restart")
        fresh = restart()
        needed(fresh or back(), "start new booking").click()
        if slot("s1") is None and service("haircut") is not None:
            choose(lambda: service("haircut"), "service for new booking")
        progress_until(lambda: slot("s1") is not None, "new slots")
        reserved = off(slot("s3"), unavailable=True)
        report.check("post_submit_slot_reserved_state", reserved, "16:00 remains blocked after completing the booking.")
        choose(lambda: slot("s1"), "available replacement slot")
        progress_until(lambda: all(item is not None for item in contact()), "fresh contact")
        name, phone = contact()
        reset = not name.input_value() and not phone.input_value()
        report.check("fresh_booking_resets_contact_but_preserves_reserved_slot", reserved and reset,
                     f"Contact cleared={reset}; previous slot unavailable={reserved}")
        report.check("reserved_slot_survives_review_restart_path", reserved and reset,
                     f"Returning to slot selection in a fresh booking kept the previous reservation={reserved}.")

    report.run(restart_flow)
    report.check("mobile_visual_finish", len(geometry) >= 3 and all(g["fits"] and g["clear"] for g in geometry)
                 and sum(g["usable"] for g in geometry) >= 2,
                 f"Mobile layout proxy across {len(geometry)} screens; no horizontal overflow={all(g['fits'] for g in geometry)}")
    report.check("mobile_safe_area_inset", len(geometry) >= 3 and all(g["clear"] for g in geometry),
                 f"Mobile geometry proxy; last visible content clears fixed/sticky action area={all(g['clear'] for g in geometry)}")


def as_number(value):
    match = re.search(r"\d+(?:\.\d+)?", str(value))
    return float(match.group()) if match else None


def booking_records(value):
    if isinstance(value, list):
        return [record for item in value for record in booking_records(item)]
    if not isinstance(value, dict):
        return []
    result = [record for item in value.values() for record in booking_records(item)]
    flat = {}
    for key, item in value.items():
        if isinstance(item, dict):
            flat.update({re.sub(r"[^a-z0-9]", "", subkey.lower()): subvalue for subkey, subvalue in item.items()})
    flat.update({re.sub(r"[^a-z0-9]", "", key.lower()): item for key, item in value.items()})
    keys = {"id": ("bookingid", "appointmentid", "orderid", "id"), "service": ("serviceid", "service"),
            "slot": ("slotid", "slot"), "name": ("customername", "fullname", "contactname", "name"),
            "phone": ("customerphone", "contactphone", "phonenumber", "phone", "mobile"),
            "duration": ("durationmin", "durationminutes", "duration"),
            "price": ("totalprice", "serviceprice", "price", "amount")}
    record = {field: next((flat[key] for key in aliases if key in flat and isinstance(flat[key], (str, int, float))), None)
              for field, aliases in keys.items()}
    if record["id"] is not None and record["service"] is not None and record["slot"] is not None:
        record["id"] = str(record["id"])
        result.append(record)
    return result


def booking_array_counts(page):
    return page.evaluate("""() => {
        const result = [];
        for (const storage of [localStorage, sessionStorage]) {
            for (let i = 0; i < storage.length; i++) {
                let value;
                try { value = JSON.parse(storage.getItem(storage.key(i))); } catch { continue; }
                for (const list of [value, value?.bookings, value?.submittedBookings]) {
                    if (!Array.isArray(list)) continue;
                    const ids = list.map(row => row?.bookingId ?? row?.booking_id ?? row?.id).filter(Boolean);
                    for (const id of new Set(ids)) result.push(ids.filter(other => other === id).length);
                }
            }
        }
        return result;
    }""")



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
