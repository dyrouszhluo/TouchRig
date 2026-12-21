#!/usr/bin/env python3
"""Optional headless check of the local AppLoop Studio UI."""

from argparse import ArgumentParser
import base64
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
from select import select
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from apploop.core import Engine
from apploop.sessions import call


class CheckFailed(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise CheckFailed(message)


def wait_for(check, message, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.2)
    raise CheckFailed(message)


@contextmanager
def phase(label):
    print(label, flush=True)
    try:
        yield
    except CheckFailed:
        raise
    except Exception as error:
        # Playwright exceptions can contain navigation URLs and request data.
        raise CheckFailed(f"{label} failed ({type(error).__name__}).") from None


def loopback_port(url):
    parts = urlsplit(url)
    require(parts.scheme == "http" and parts.hostname == "127.0.0.1" and parts.port
            and not parts.username and not parts.password and parts.fragment.startswith("token="),
            "Expected a loopback launch link.")
    return parts.port


@contextmanager
def studio(project, *, pencil=False):
    command = [sys.executable, str(ROOT / "bin/apploop"), "--project", str(project), "canvas", "--no-open"]
    if pencil:
        command.append("--pencil")
    with subprocess.Popen(command, cwd=project, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True) as process:
        try:
            require(select([process.stdout], [], [], 15)[0], "Studio did not announce readiness.")
            url = process.stdout.readline().strip()
            require(url, "Studio exited before it was ready.")
            loopback_port(url)
            yield url
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def guard_requests(context, simulator):
    started = False

    def route_request(route):
        nonlocal started
        route_name = urlsplit(route.request.url).path
        body = route.request.post_data_json or {}
        if route_name == "/api/start":
            allowed = (simulator and not started and body.get("demo") is True
                       and body.get("model") == "ipad" and body.get("allowPreview") is True
                       and body.get("camera") == body.get("microphone") == "off")
            started |= allowed
        elif route_name == "/api/pad":
            allowed = simulator and (body.get("action") in {"status", "stop"}
                                     or (body.get("action") == "start" and body.get("bind") == "127.0.0.1"
                                         and body.get("allowLan") is False))
        else:
            allowed = False
        if allowed:
            route.continue_()
        else:
            route.abort()

    context.route("**/api/{start,source,pad}", route_request)


@contextmanager
def studio_page(browser, url, size=(1440, 900), simulator=False):
    context = browser.new_context(viewport={"width": size[0], "height": size[1]}, locale="zh-CN",
                                  reduced_motion="reduce")
    try:
        guard_requests(context, simulator)
        page = context.new_page()
        page.set_default_timeout(12_000)
        errors = []
        page.on("pageerror", lambda _: errors.append(True))
        page.goto(url, wait_until="domcontentloaded")
        page.get_by_text("本地已连接", exact=True).wait_for()
        require(not urlsplit(page.url).fragment, "Studio kept the launch fragment.")
        yield page
        require(not errors, "Studio raised an uncaught browser error.")
    finally:
        context.close()


def layout_check(browser, project, expect):
    path = Engine(project).root / "studio-layout.json"
    name = "Studio QA iPhone"
    with phase("Editing the Studio canvas"), studio(project) as url, studio_page(browser, url) as page:
        devices = page.locator(".device")
        expect(devices).to_have_count(2)
        phone = page.locator(".phone .device-screen")
        box = phone.bounding_box()
        require(box, "The iPhone screen did not render.")
        x, y = box["x"] + box["width"] * 0.45, box["y"] + box["height"] * 0.25
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x - 52, y - 25, steps=6)
        page.mouse.up()
        require(abs(phone.bounding_box()["x"] - box["x"] + 52) < 4, "Device drag did not move the phone.")
        zoom = page.locator("#zoom-reset").inner_text()
        page.locator("#zoom-in").click()
        require(page.locator("#zoom-reset").inner_text() != zoom, "Zoom did not change.")

        page.locator("#add").click()
        page.locator('[data-model="iphone"]').click()
        expect(devices).to_have_count(3)
        page.locator("#options").click()
        page.locator("#edit").click()
        page.locator("#config-name").fill(name)
        page.locator('#configuration button[value="save"]').click()
        expect(page.locator("#device-name")).to_have_text(name)
        page.locator("#zoom-fit").click()
        page.locator("#zoom-out").click()
        page.locator("#timeline-toggle").click()
        before = devices.first.bounding_box()

        def layout_saved():
            if path.exists():
                layout = json.loads(path.read_text())
                return (len(layout["configurations"]) == 3 and layout["timeline"] and layout["view"]
                        and any(device["name"] == name for device in layout["configurations"]))

        wait_for(layout_saved, "The edited layout was never saved.")

    with phase("Reopening the Studio layout"), studio(project) as url:
        with studio_page(browser, url) as page:
            devices = page.locator(".device")
            expect(devices).to_have_count(3)
            expect(page.locator("#timeline-body")).to_be_visible()
            expect(page.locator("#device-name")).to_have_text(name)
            restored = devices.first.bounding_box()
            require(before and restored and all(abs(before[key] - restored[key]) < 1 for key in before),
                    "Device position or zoom changed after reopening Studio.")
            page.locator("#options").click()
            page.locator("#remove").click()
            expect(devices).to_have_count(2)
            wait_for(lambda: len(json.loads(path.read_text())["configurations"]) == 2,
                     "The deletion was never saved.")

        with phase("Checking the compact viewport"), studio_page(browser, url, size=(390, 844)) as page:
            expect(page.locator(".device")).to_have_count(2)
            page.locator("#zoom-fit").click()
            require(page.locator(".device").evaluate_all("""devices => devices.every(device => {
                const canvas = document.querySelector('#viewport').getBoundingClientRect();
                const box = device.getBoundingClientRect();
                return box.left >= canvas.left && box.right <= canvas.right &&
                       box.top >= canvas.top && box.bottom <= canvas.bottom;
            })"""), "Fit did not bring all devices into the compact canvas.")
            expect(page.locator("#inspector-toggle")).to_have_attribute("aria-expanded", "false")
            page.locator("#inspector-toggle").click()
            expect(page.locator("#inspector")).to_be_visible()
            require(page.evaluate("document.documentElement.scrollWidth === innerWidth"),
                    "Studio overflowed the compact viewport horizontally.")
            page.locator("#close-inspector").click()
            expect(page.locator("#inspector-toggle")).to_have_attribute("aria-expanded", "false")


def scratch_check(browser, project, expect):
    with phase("Trying the mouse Pencil locally"), studio(project, pencil=True) as url, studio_page(browser, url) as page:
        sheet = page.locator("#vp-ink")
        expect(sheet).to_be_visible()
        expect(page.locator("#vp-mode")).to_have_text("本地试写")
        box = sheet.bounding_box()
        x, y = box["x"] + box["width"] * .3, box["y"] + box["height"] * .5
        page.mouse.move(x, y)
        expect(page.locator("#vp-tip")).to_be_visible()
        page.mouse.down()
        page.mouse.wheel(0, -120)
        expect(page.locator("#vp-force")).to_have_value("58")
        page.mouse.move(x + 120, y - 20, steps=6)
        page.mouse.up()
        page.mouse.click(x + 150, y)
        count = page.locator("#vp-count")
        expect(count).to_have_text("2 笔")
        page.keyboard.press("Control+z")
        expect(count).to_have_text("1 笔")
        page.mouse.down()
        page.mouse.move(x + 50, y)
        page.keyboard.press("Escape")
        page.mouse.up()
        expect(sheet).to_be_visible()
        expect(count).to_have_text("1 笔")
        page.mouse.down()
        page.evaluate("window.dispatchEvent(new Event('blur'))")
        page.mouse.up()
        expect(count).to_have_text("1 笔")
        page.locator("#vp-altitude").fill("35")
        page.locator("#vp-azimuth").fill("230")
        page.locator("#vp-reset").click()
        for name, value in (("force", "52"), ("altitude", "90"), ("azimuth", "0")):
            expect(page.locator("#vp-" + name)).to_have_value(value)
        page.keyboard.press("Escape")
        expect(sheet).not_to_be_visible()
        page.keyboard.press("Shift+p")
        expect(sheet).to_be_visible()
        expect(count).to_have_text("1 笔")
        page.locator("#vp-clear").click()
        expect(count).to_have_text("0 笔")
        page.set_viewport_size({"width": 390, "height": 844})
        expect(sheet).to_be_in_viewport()
        require(page.locator("#virtual-pencil").evaluate("d => d.scrollWidth <= d.clientWidth"),
                "The compact Pencil sheet overflowed.")
        page.locator("#vp-close").click()
        require(not session_request(project, "list")["sessions"], "Local trial unexpectedly started a simulator.")


def session_request(project, action, session_id=None):
    args = {"sessionId": session_id} if session_id else {}
    result = call(project, action, args)
    require(result.get("ok"), f"Session {action} failed.")
    return result


def sheet_guard_check(browser, project, expect):
    """Keep a moving or unavailable preview from misdirecting mouse input."""
    with phase("Checking preview, queue and disconnect guards"), studio(project) as url, studio_page(browser, url) as page:
        jpeg = base64.b64decode(page.evaluate("""() => {
            const canvas = document.createElement('canvas');
            return canvas.toDataURL('image/jpeg').split(',')[1];
        }"""))
        rect = {"x": .45, "y": .1, "width": .75, "height": .8}
        receipt = {"layer": "pencilkit-document", "canvasFound": True, "canvasRect": rect,
                   "injectedStrokeCount": 1, "strokeCount": 1, "nativePencil": False}
        session = {"id": "a" * 32, "name": "Pencil QA", "model": "ipad", "state": "running",
                   "stage": "running", "demo": False, "createdAt": int(time.time()),
                   "allowPreview": False, "pencil": receipt, "media": {"camera": "off", "microphone": "off"}}
        previews, writes, held = [], [], []
        disconnected = False

        def api(route):
            path = urlsplit(route.request.url).path
            if path == "/api/list":
                if disconnected:
                    return route.fulfill(status=503, json={"ok": False})
                return route.fulfill(json={"ok": True, "sessions": [session]})
            if path == "/api/events":
                return route.fulfill(json={"ok": True, "events": []})
            if path.startswith("/api/preview/"):
                previews.append(True)
                return route.fulfill(content_type="image/jpeg", body=jpeg)
            if path == "/api/pencil":
                body = route.request.post_data_json
                action = body["action"]
                if action == "stroke":
                    action = body["points"][-1]["phase"]
                if action in {"up", "clear", "undo"}:
                    writes.append(action)
                    if action == "up":
                        held.append(route)
                        return
                return route.fulfill(json={"ok": True, "receipt": receipt})
            if path in {"/api/start", "/api/stop", "/api/source", "/api/pad"}:
                return route.abort()
            route.continue_()

        page.route("**/api/**", api)
        page.locator(".tablet .device-label").filter(has_text="Pencil QA").wait_for()
        page.locator("#mouse-pencil").click()
        wait = page.locator("#vp-wait")
        expect(wait).to_contain_text("没有预览权限")
        require(not previews, "An unauthorized preview was requested.")
        session["allowPreview"] = True
        expect(wait).to_contain_text("完整可见")
        rect["x"] = .1
        page.locator("#vp-refresh").click()
        sheet = page.locator("#vp-ink")
        expect(sheet).to_be_visible()
        expect(page.locator("#vp-session")).not_to_be_visible()
        sheet.hover()
        page.mouse.down()
        # Move the crop without changing its aspect ratio while the pen is down.
        image = page.locator("#vp-image")
        original = image.evaluate("img => img.style.left")
        rect["x"] = .15
        page.wait_for_function("old => document.getElementById('vp-image').style.left !== old", arg=original)
        page.mouse.up()
        require(not writes, "Moving the target committed stale input.")
        with page.expect_request(lambda r: urlsplit(r.url).path == "/api/pencil" and
                                 (r.post_data_json.get("points") or [{}])[-1].get("phase") == "up"):
            sheet.click()
        expect(page.locator("#vp-count")).to_have_text("发送中…")
        page.keyboard.press("Control+z")
        held.pop().fulfill(status=409, json={"ok": False, "error": {"message": "Simulated write failure"}})
        expect(page.locator("#vp-error")).to_contain_text("排队操作已取消")
        sheet.hover()
        page.mouse.down()
        disconnected = True
        expect(wait).to_contain_text("已断开")
        page.mouse.up()
        expect(sheet).not_to_be_visible()
        require(not image.get_attribute("src") and writes == ["up"], "Stale preview or unintended write after failure.")


def clean_sessions(project):
    # Studio may have accepted a start even if the browser missed its response.
    sessions = session_request(project, "list")["sessions"]
    for session in sessions:
        session_request(project, "stop", session["id"])
    for session in sessions:
        wait_for(lambda: session_request(project, "status", session["id"])["session"]["cleanup"] == "complete",
                 "Simulator cleanup did not complete.", timeout=120)


def check_ipad(page, project, expect):
    tablet = page.locator(".tablet")
    page.locator("#mouse-pencil").click()
    page.locator("#vp-ink").click()
    expect(page.locator("#vp-count")).to_have_text("1 笔")
    with page.expect_response("**/api/start", timeout=18_000) as started:
        page.locator("#vp-session").click()
    require(started.value.ok, "Studio could not start iPad InputLab.")
    item = started.value.json()["session"]
    require(item["demo"] and item["model"] == "ipad" and item["allowPreview"]
            and item["media"]["camera"] == item["media"]["microphone"] == "off",
            "Studio started an unexpected session.")
    session_id = item["id"]

    def status():
        session = session_request(project, "status", session_id)["session"]
        require(session["state"] not in {"error", "stopped"}, "The iPad session ended early.")
        require(session["media"]["camera"] == session["media"]["microphone"] == "off",
                "An input source was enabled.")
        return session

    def ready():
        session = status()
        return (session["state"] == "running" and session["media"]["videoReady"]
                and session["pencil"].get("canvasRect") and "lab" in session and session)

    session = wait_for(ready, "iPad InputLab did not expose its preview or canvas.", timeout=420)
    with phase("Checking mouse pressure, direction, hover, cancellation and undo in PencilKit"):
        check_mouse_sheet(page, expect, status)
        page.locator("#vp-close").click()
    image = tablet.locator(".live-image")
    image.wait_for(timeout=45_000)
    expect(page.locator("#pad-open")).to_be_visible()

    with phase("Drawing and clearing with the Studio mouse"):
        # Aim inside the app's reported canvas in the letterboxed preview.
        rect = session["pencil"]["canvasRect"]
        box = image.bounding_box()
        ratio = image.evaluate("image => image.naturalWidth / image.naturalHeight")
        require(box and ratio > 0, "The iPad preview did not decode.")
        width = min(box["width"], box["height"] * ratio)
        height = min(box["height"], box["width"] / ratio)
        left = box["x"] + (box["width"] - width) / 2
        top = box["y"] + (box["height"] - height) / 2
        x = left + width * (rect["x"] + rect["width"] * 0.25)
        y = top + height * (rect["y"] + rect["height"] * 0.55)
        page.locator("#pencil-mode").click()
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + width * rect["width"] * 0.5, y - height * rect["height"] * 0.18, steps=20)
        page.mouse.up()
        wait_for(lambda: status()["lab"]["strokeCount"] == 1, "Studio mouse stroke did not reach InputLab.")
        page.locator("#pencil-clear").click()
        wait_for(lambda: status()["lab"]["strokeCount"] == 0, "InputLab did not clear its canvas.")

    with phase("Pairing a loopback iPad pen and revoking it"):
        pair_check(page, expect, lambda: status()["lab"])
        require(len(session_request(project, "list")["sessions"]) == 1,
                "Studio started more than one simulator session.")


def check_mouse_sheet(page, expect, status):
    expect(page.locator("#vp-mode")).to_have_text("PencilKit", timeout=30_000)
    expect(page.locator("#vp-image")).to_be_visible()
    require(status()["lab"]["strokeCount"] == 0, "Scratch ink leaked into the app.")
    for name, value in (("force", "26"), ("altitude", "36"), ("azimuth", "124")):
        page.locator("#vp-" + name).fill(value)
    box = page.locator("#vp-ink").bounding_box()
    x, y = box["x"] + box["width"] * .2, box["y"] + box["height"] * .6
    page.mouse.move(x, y)
    wait_for(lambda: status()["pencil"].get("cursorVisible"), "App did not display simulated hover.")
    page.mouse.move(1, 1)
    wait_for(lambda: not status()["pencil"].get("cursorVisible"), "Leaving the sheet did not end hover.")
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 100, y - 60, steps=10)
    page.mouse.wheel(0, -200)
    expect(page.locator("#vp-force")).to_have_value("36")
    page.mouse.move(x + 230, y - 80, steps=10)
    page.mouse.up()
    wait_for(lambda: status()["lab"]["strokeCount"] == 1, "Mouse ink did not reach InputLab.")
    sample = status()
    lab = sample["lab"]
    require(sample["pencil"].get("nativePencil") is False and lab["nativePencilCount"] == 0
            and lab["pointCount"] >= 12 and lab["forceMaxPermille"] == 360
            and lab["altitudeMinMrad"] == lab["altitudeMaxMrad"] == 628
            and lab["azimuthMinMrad"] == lab["azimuthMaxMrad"] == 2164,
            "InputLab readback did not match virtual pressure and angles.")
    for field, value in (("peak", "36%"), ("angle", "36°"), ("bearing", "124°")):
        expect(page.locator("#vp-" + field)).to_have_text(value, timeout=10_000)
    page.mouse.move(x + 50, y + 60)
    page.mouse.down()
    page.mouse.move(x + 130, y + 30, steps=5)
    with page.expect_response(lambda response: urlsplit(response.url).path == "/api/pencil" and
                              (response.request.post_data_json.get("points") or [{}])[-1].get("phase") == "cancel") as cancelled:
        page.keyboard.press("Escape")
        page.mouse.up()
    require(cancelled.value.ok and cancelled.value.json()["receipt"]["strokeCount"] == 1,
            "Cancelling committed an extra stroke.")
    expect(page.locator("#vp-ink")).to_be_visible()
    page.locator("#vp-azimuth").fill("318")
    for offset in (0, 50, 100):
        page.mouse.click(x + offset, y + 100)
    page.keyboard.press("Control+z")
    wait_for(lambda: status()["lab"]["strokeCount"] == 3, "Fast writing and undo were reordered.")
    expect(page.locator("#vp-count")).to_have_text("3 笔")
    expect(page.locator("#vp-bearing")).to_have_text("318°", timeout=10_000)
    require(abs(status()["lab"]["azimuthMaxMrad"] - 5550) <= 1,
            "Signed PencilKit azimuth was clipped instead of wrapped.")
    page.locator("#vp-clear").click()
    wait_for(lambda: status()["lab"]["strokeCount"] == 0, "Mouse Pencil did not clear.")
    expect(page.locator("#vp-count")).to_have_text("0 笔")
    expect(page.locator("#vp-readback")).not_to_be_visible()
    page.locator("#vp-reset").click()
    page.mouse.click(x, y)
    expect(page.locator("#vp-bearing")).to_have_text("0°", timeout=10_000)
    page.locator("#vp-clear").click()
    wait_for(lambda: status()["lab"]["strokeCount"] == 0, "The zero-degree test dot remained.")


def pair_check(page, expect, lab_status):
    # Opening the dialog sends a status request to this same endpoint. Its
    # asynchronous reply must not be mistaken for a start or stop response.
    def pad_response(action):
        def matches(response):
            return (urlsplit(response.url).path == "/api/pad" and response.request.method == "POST"
                    and response.request.post_data_json.get("action") == action)
        return page.expect_response(matches, timeout=18_000)

    page.locator("#pad-open").click()
    expect(page.locator("#pad-lan")).not_to_be_checked()
    with pad_response("start") as started:
        page.locator("#pad-start").click()
    require(started.value.ok, "Studio could not start loopback pairing.")
    pair = started.value.json()
    require(pair["active"] and 1 <= pair["remainingSeconds"] <= 600, "Pairing did not become active.")
    port = loopback_port(pair["url"])
    qr = page.locator("#pad-qr")
    expect(qr).to_be_visible()
    page.wait_for_function("document.querySelector('#pad-qr').naturalWidth > 150")

    pad = page.context.new_page()
    try:
        pad.goto(pair["url"], wait_until="domcontentloaded")
        expect(pad.get_by_text("Paired", exact=True)).to_be_visible()
        require(not urlsplit(pad.url).fragment, "The pad kept its launch fragment.")
        page.locator("#pad-close").click()
        require(not qr.get_attribute("src") and not page.locator("#pad-link").input_value(),
                "Studio retained pairing material after closing the dialog.")
        pad.bring_to_front()
        draw_pen(pad)
        expect(pad.get_by_text("Stroke delivered.", exact=True)).to_be_visible()

        def received():
            lab = lab_status()
            return (lab["strokeCount"] == 1 and lab["pointCount"] >= 42 and lab["nativePencilCount"] == 0
                    and lab["forceMaxPermille"] > lab["forceMinPermille"]
                    and lab["altitudeMaxMrad"] > lab["altitudeMinMrad"])

        wait_for(received, "InputLab did not record changing pen pressure and tilt.")
        page.bring_to_front()
        page.locator("#pad-open").click()
        expect(page.locator("#pad-stop")).to_be_enabled()
        expect(qr).to_be_hidden()
        with pad_response("stop") as stopped:
            page.locator("#pad-stop").click()
        require(stopped.value.ok and not stopped.value.json()["active"], "Studio did not revoke pairing.")
        with socket.socket() as listener_probe:
            listener_probe.settimeout(1)
            require(listener_probe.connect_ex(("127.0.0.1", port)) != 0, "The revoked pad is still listening.")
        page.locator("#pad-close").click()
    finally:
        pad.close()


def draw_pen(pad):
    box = pad.locator("#pad").bounding_box()
    require(box, "The paired pen surface did not render.")
    cdp = pad.context.new_cdp_session(pad)
    try:
        for step in range(45):
            progress = step / 44
            end = step == 44
            cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseReleased" if end else "mousePressed" if step == 0 else "mouseMoved",
                "pointerType": "pen", "button": "left", "buttons": 0 if end else 1, "clickCount": 1,
                "x": box["x"] + (0.12 + 0.76 * progress) * box["width"],
                "y": box["y"] + (0.48 + 0.29 * math.sin(2 * math.pi * progress)) * box["height"],
                "force": 0 if end else 0.1 + 0.9 * progress,
                "tiltX": -42 + step, "tiltY": 5 + int(16 * math.cos(math.pi * progress)),
            })
    finally:
        cdp.detach()


def run(simulator, webkit):
    try:
        from playwright.sync_api import expect, sync_playwright
    except ImportError:
        raise CheckFailed("Install Playwright and the selected browser as described in the Studio integration README.") from None

    with TemporaryDirectory(prefix="apploop-studio-qa-") as scratch:
        root = Path(scratch)
        project = root / "layout-project"
        project.mkdir()
        with patch.dict(os.environ, APPLOOP_HOME=str(root / "state"), DEBUG="", PWDEBUG=""):
            with sync_playwright() as playwright:
                with phase("Launching headless WebKit" if webkit else "Launching headless Chromium"):
                    if webkit:
                        browser = playwright.webkit.launch()
                    else:
                        browser = playwright.chromium.launch(
                            executable_path=os.environ.get("APPLOOP_STUDIO_CHROMIUM") or None,
                            args=["--disable-background-networking", "--no-proxy-server"],
                        )
                try:
                    layout_check(browser, project, expect)
                    scratch_check(browser, project, expect)
                    guard_project = root / "pencil-guards"
                    guard_project.mkdir()
                    sheet_guard_check(browser, guard_project, expect)
                    if simulator:
                        project = root / "simulator-project"
                        project.mkdir()
                        os.environ["APPLOOP_HOME"] = str(root / "simulator-state")
                        try:
                            with phase("Starting iPad InputLab"), studio(project) as url:
                                with studio_page(browser, url, simulator=True) as page:
                                    check_ipad(page, project, expect)
                        finally:
                            with phase("Cleaning up iPad InputLab"):
                                clean_sessions(project)
                finally:
                    browser.close()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--webkit", action="store_true", help="Run layout and connection checks in WebKit.")
    mode.add_argument("--simulator", action="store_true", help="Also start one dedicated iPad InputLab.")
    options = parser.parse_args()
    try:
        run(options.simulator, options.webkit)
    except CheckFailed as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        sys.exit("Studio check interrupted.")
    except Exception as error:
        sys.exit(f"Studio check failed ({type(error).__name__}).")
    print("Studio check passed.")
