"""Exercise the supervised dual demo with synthetic inputs on local, newly created devices."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
from select import select
import subprocess
import sys
from urllib.parse import urlsplit

from check import CheckFailed, ROOT, loopback_port, phase, require
from mobile import LOGIN, SIGNED_IN, click_api, local_blob


@contextmanager
def launch(avd):
    tool = os.environ.get("APPLOOP") or str(ROOT / "bin/apploop")
    cmd = [tool, "canvas", "--mobile-demo", avd, "--no-open"]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
                          text=True, start_new_session=True) as process:
        try:
            require(select([process.stdout], [], [], 1600)[0], "Timed out waiting for the demo.")
            url = process.stdout.readline().strip()
            loopback_port(url)
            yield url
            require(process.wait(timeout=240) == 0, "The demo did not confirm cleanup.")
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                process.wait(timeout=1000)


def check_journeys(page, expect, screenshot, report_path):
    received = []
    page.on("response", lambda reply: received.append(reply)
            if urlsplit(reply.url).path == "/api/lab_check" else None)
    page.locator("#lab-check").click()
    dialog = page.locator("#lab-check-dialog")
    expect(dialog).to_be_visible()
    require(not received, "Regression started without confirmation.")
    page.locator("#lab-check-run").click()
    page.locator("#lab-check-summary:is([data-state=passed], [data-state=failed])").wait_for(timeout=485_000)
    expect(page.locator("#lab-check-summary")).to_contain_text("160 / 160")
    require(len(received) == 2, "Expected exactly one request per bundled journey.")
    checks = 0
    reports = []
    for reply, (name, length, count) in zip(received, [("runtime-login", 9, 35), ("runtime-recovery", 11, 45)]):
        result = reply.json()["report"]
        reports.append(result)
        require(reply.ok and result["ok"] and result["journey"] == name and result["bundled"]
                and not result["replayed"], "Expected a new passing bundled run.")
        require([t["platform"] for t in result["targets"]] == ["ios", "android"], "Both targets required.")
        for target in result["targets"]:
            steps = target["steps"]
            flags = [check["passed"] for step in steps for check in step["checks"]]
            require(target["exitCode"] == 0 and target["cleanup"]["status"] == "passed"
                    and len(steps) == length and all(s["passed"] for s in steps)
                    and len(flags) == count and all(flags), "Unexpected assertion, step or reset result.")
            checks += len(flags)
    with page.expect_download(timeout=10_000) as pending:
        page.locator("#lab-check-save").click()
    download = pending.value
    data = download.path().read_text()
    require(json.loads(data) == dict(ok=True, measured=160, expected=160, reports=reports) and
            all(word not in data for word in ("leaseId", "sessionId", "emulator-", "/Users/", "token=")),
            "Expected an anonymous two-target JSON download.")
    download.delete()
    if report_path:
        with report_path.open("x", encoding="utf-8") as file:
            file.write(data)
    if screenshot:
        page.screenshot(path=str(screenshot.with_name(screenshot.stem + "-results.png")), animations="disabled")
    page.set_viewport_size({"width": 390, "height": 844})
    require(dialog.evaluate("d => d.scrollWidth <= d.clientWidth + 1 && d.getBoundingClientRect().right <= innerWidth"),
            "Narrow-screen results overflowed.")
    page.locator("#lab-check-close").click()
    page.set_viewport_size({"width": 1500, "height": 950})
    return checks


def exercise(url, screenshot=None, webkit=False, report_path=None):
    from playwright.sync_api import sync_playwright, expect
    loopback_port(url)
    preview = "/api/android_preview"
    errors, frames = [], []
    with sync_playwright() as play:
        browser = (play.webkit.launch() if webkit else play.chromium.launch(
            executable_path=os.environ.get("APPLOOP_STUDIO_CHROMIUM") or None,
            args=["--disable-background-networking", "--no-proxy-server"]))
        try:
            page = browser.new_page(viewport={"width": 1500, "height": 950}, locale="zh-CN",
                                    service_workers="block", reduced_motion="reduce")
            origin = urlsplit(url).netloc
            page.set_default_timeout(35_000)
            page.on("pageerror", lambda _: errors.append("browser"))

            def filter_requests(route):
                req = route.request
                if local_blob(req, origin):
                    return route.continue_()
                dst = urlsplit(req.url)
                if dst.scheme == "http" and dst.netloc == origin:
                    if req.method == "GET" and (not dst.path.startswith("/api/") or
                            dst.path in ("/api/info", "/api/layout") or dst.path.startswith("/api/preview/")):
                        return route.continue_()
                    if req.method == "POST" and dst.path == "/api/stream":
                        body = req.post_data_json
                        # The supervised server independently enforces the single lab session.
                        if set(body) == {"sessionId", "operation"} and body["operation"] == "snapshot":
                            return route.continue_()
                    if req.method == "POST" and dst.path == "/api/android_stream":
                        body = req.post_data_json
                        if (set(body) == {"serial", "leaseId", "package", "operation"}
                                and body["package"] == "dev.apploop.androidlab" and body["operation"] == "snapshot"):
                            return route.continue_()
                    if req.method == "POST" and dst.path in ("/api/layout", "/api/list", "/api/events",
                            "/api/devices_list", "/api/android_snapshot", "/api/android_tap",
                            "/api/pencil", "/api/lab_end", "/api/lab_check", preview):
                        if dst.path == preview:
                            frames.append(1)
                        return route.continue_()
                errors.append("unexpected request")
                route.abort()

            page.route("**/*", filter_requests)
            page.goto(url, wait_until="domcontentloaded")
            page.get_by_text("本地已连接", exact=True).wait_for()
            require(not urlsplit(page.url).fragment, "The launch fragment was not removed.")
            expect(page.locator(".device")).to_have_count(2)
            expect(page.locator("#add")).to_be_hidden()
            expect(page.locator("#attached-app")).to_be_hidden()
            expect(page.locator("#attached-shutdown")).to_be_hidden()
            expect(page.locator("#lab-end")).to_be_visible()
            phone = page.locator(".device.attached")
            ipad = page.locator(".device.tablet")
            image = phone.locator(".live-image")
            expect(image).to_be_visible(timeout=30_000)
            expect(ipad.locator(".live-image")).to_be_visible(timeout=30_000)
            expect(phone.locator(".preview-badge")).to_have_text("单帧预览")
            expect(page.locator("#attached-runtime-list")).to_contain_text("dev.apploop.androidlab")
            expect(page.locator("#attached-runtime-list")).to_contain_text("已连接 · 最新")
            expect(page.locator("#attached-runtime-login")).to_have_text("未登录", timeout=15_000)
            require(len(frames) == 1, "Expected a single initial Android preview.")
            first = click_api(page, "#attached-nodes", "/api/android_snapshot")["nodes"]
            require(any(n.get("resourceId") == LOGIN for n in first)
                    and all(n.get("resourceId") != SIGNED_IN for n in first), "Expected a signed-out demo.")
            page.locator("#attached-select").select_option(LOGIN)
            toggle = page.locator("#attached-watch")
            click_api(page, "#attached-watch", preview)
            expect(phone.locator(".preview-badge")).to_have_text("自动刷新")
            image.evaluate("img => {img.beforeLogin = img.src;}")
            tap = click_api(page, "#attached-tap", "/api/android_tap")
            require(tap.get("tapped"), "Login was not tapped.")
            after = click_api(page, "#attached-nodes", "/api/android_snapshot")["nodes"]
            require(any(n.get("resourceId") == SIGNED_IN for n in after), "Login did not change the UI.")
            expect(page.locator("#attached-runtime-login")).to_contain_text("已登录 (demo-a)", timeout=15_000)
            page.wait_for_event("response", predicate=lambda res: urlsplit(res.url).path == preview)
            page.wait_for_function("""() => {
                const active = document.querySelectorAll('.device .live-image:not([hidden])');
                const android = document.querySelector(".device.attached .live-image");
                return android.src !== android.beforeLogin && active.length === 2 &&
                    Array.from(active).every(img => img.complete && img.naturalWidth);
            }""")
            image.evaluate("img => {delete img.beforeLogin;}")
            ipad.locator(".device-label").click()
            expect(page.locator("#runtime-connection")).to_contain_text("已连接 · 最新")
            expect(page.locator("#session-action")).to_be_hidden()
            expect(page.locator("#pad-open")).to_be_hidden()
            expect(page.locator('#camera option[value="device"]')).to_have_count(0)
            page.locator("#pencil-test").click()
            expect(page.locator("#pencil-status")).to_contain_text("已送达 1 笔", timeout=20_000)
            phone.locator(".device-label").click()
            expect(page.locator("#attached-runtime-login")).to_contain_text("已登录 (demo-a)", timeout=15_000)
            expect(page.locator("#attached-runtime-route")).to_contain_text("home")
            expect(page.locator("#attached-runtime-storage")).to_contain_text("profileResult")
            expect(toggle).to_have_attribute("aria-pressed", "true")
            page.wait_for_timeout(1200)
            if screenshot:
                page.screenshot(path=str(screenshot), animations="disabled")
            toggle.click()
            expect(image).to_be_hidden()
            count = len(frames)
            page.wait_for_timeout(1800)
            require(len(frames) == count and count >= 3, "Unexpected Android preview count after stopping.")
            checks = check_journeys(page, expect, screenshot, report_path)
            page.locator("#lab-end").click()
            click_api(page, "#confirm-action", "/api/lab_end")
            require(not errors, "Browser reported an error or unexpected request.")
            return dict(journeyAssertions=checks, jsonDownload=True, androidPreviews=count, updateAfterLogin=True,
                        androidLiveLogin=True, iosStreamConnected=True, iosPencilKitStrokes=1,
                        stopClearsPreview=True, extraPreviewsAfterStop=len(frames)-count,
                        engine="webkit" if webkit else "chromium")
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--avd", required=True)
    parser.add_argument("--screenshot", type=Path)
    parser.add_argument("--report", type=Path, help="Save the verified Studio JSON download at a new path")
    parser.add_argument("--webkit", action="store_true")
    args = parser.parse_args()
    if args.report and (args.report.suffix.lower() != ".json" or os.path.lexists(args.report)):
        parser.error("Expected a new .json report path.")
    if args.screenshot and (args.screenshot.suffix.lower() != ".png" or os.path.lexists(args.screenshot)
                            or os.path.lexists(args.screenshot.with_name(args.screenshot.stem + "-results.png"))):
        parser.error("Expected a new .png path.")
    with phase("Studio mobile demo"), launch(args.avd) as url:
        result = exercise(url, args.screenshot, args.webkit, args.report)
    print(json.dumps(dict(result, ok=True, cleanup="complete")))


if __name__ == "__main__":
    try:
        main()
    except CheckFailed as exc:
        sys.exit(str(exc))
