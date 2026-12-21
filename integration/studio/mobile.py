#!/usr/bin/env python3
"""Check Studio against an existing Android Lab lease and iPad InputLab session."""

from argparse import ArgumentParser
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

from check import CheckFailed, Engine, phase, require, session_request, studio
from apploop.inventory import _key

LAB = "dev.apploop.androidlab:id/"
LOGIN = LAB + "loginButton"
SIGNED_IN = LAB + "signedInIndicator"


def local_blob(request, origin):
    # WebKit routes Studio's in-memory JPEGs and report downloads via the inspector.
    return request.method == "GET" and request.url.startswith(f"blob:http://{origin}/")


def validate_session(sessions, session_id):
    active = [item for item in sessions if item["state"] in {"starting", "running", "stopping"}]
    require(len(active) == 1 and active[0]["id"] == session_id,
            "Expected only the specified active iPad session.")
    item = active[0]
    media = item["media"]
    require(item["state"] == "running" and item["model"] == "ipad" and item["demo"] is True
            and item["allowPreview"] is True and media["videoReady"]
            and media["camera"] == media["microphone"] == "off" and "lab" in item,
            "Expected a running iPad InputLab demo with preview and both sources off.")


def guard(context, url, session_id, target, key, violations):
    origin = urlsplit(url)

    def route_request(route):
        request = route.request
        if local_blob(request, origin.netloc):
            return route.continue_()
        parts = urlsplit(request.url)
        path = parts.path
        method = request.method
        body = request.post_data_json if method == "POST" else None
        same_origin = (parts.scheme, parts.netloc) == (origin.scheme, origin.netloc)
        if same_origin:
            if method == "GET" and (not path.startswith("/api/") or path in {
                "/api/info", "/api/layout", f"/api/preview/{session_id}",
            }):
                return route.continue_()
            if method == "POST" and path == "/api/layout":
                # Canvas changes in this browser should not persist.
                return route.fulfill(json={"ok": True, "exitCode": 0})
            if method == "POST" and path in {"/api/list", "/api/devices_list"} and body == {}:
                response = route.fetch(max_redirects=0, timeout=75_000)
                data = response.json()
                try:
                    require(response.ok and data.get("ok"), "Studio discovery failed.")
                    if path == "/api/list":
                        validate_session(data["sessions"], session_id)
                        data["sessions"] = [item for item in data["sessions"] if item["id"] == session_id]
                    else:
                        matches = [item for item in data["devices"] if item.get("key") == key
                                   and item.get("model") == "android" and item.get("kind") == "emulator"
                                   and item.get("state") == "device"
                                   and all(item.get(k) == v for k, v in target.items())]
                        require(len(matches) == 1, "Studio did not discover the owned Android Lab emulator.")
                        data["devices"] = matches
                except CheckFailed as error:
                    violations.append(str(error))
                    return route.abort()
                return route.fulfill(response=response, json=data)
            if method == "POST" and (
                path in {"/api/android_snapshot", "/api/android_preview"} and body == target
                or path == "/api/android_tap" and body == {**target, "resourceId": LOGIN}
                or path == "/api/stream" and body == {"sessionId": session_id, "operation": "snapshot"}
                or path == "/api/android_stream" and body == {
                    **target, "package": "dev.apploop.androidlab", "operation": "snapshot"}
                or path == "/api/pencil" and set(body or {}) == {"sessionId", "action", "requestId"}
                and body["sessionId"] == session_id and body["action"] == "status"
                or path == "/api/events" and set(body or {}) == {"sessionId", "after"}
                and body["sessionId"] == session_id
            ):
                return route.continue_()
        violations.append("Studio attempted an unexpected request.")
        return route.abort()

    context.route("**/*", route_request)


def click_api(page, selector, path):
    with page.expect_response(lambda response: urlsplit(response.url).path == path,
                              timeout=30_000) as pending:
        page.locator(selector).click()
    response = pending.value
    data = response.json()
    require(response.ok and data.get("ok"), f"Studio {path.removeprefix('/api/')} failed.")
    return data


def check_canvas(page, expect, session_id, key, screenshot):
    ipad = page.locator(f'.tablet[data-session-id="{session_id}"][data-demo="true"]')
    expect(ipad).to_have_count(1, timeout=15_000)
    expect(page.locator(".device")).to_have_count(2)
    phone = page.locator('.device[data-key="demo-phone"][data-session-id=""]')
    phone.locator(".device-label").click()
    page.locator("#options").click()
    page.locator("#remove").click()
    expect(page.locator(".device")).to_have_count(1)

    page.locator("#add").click()
    page.locator("#add-attached").click()
    item = page.locator(".catalog-item").filter(has_text=key[-5:])
    expect(item).to_have_count(1, timeout=75_000)
    item.click()
    android = page.locator(f'.attached[data-key="{key}"]')
    expect(android).to_have_class(re.compile(r"\bselected\b"))
    expect(page.locator("#attached-info")).to_contain_text("本项目独占")

    first = click_api(page, "#attached-nodes", "/api/android_snapshot")["nodes"]
    require(sum(node.get("resourceId") == LOGIN and node["enabled"] for node in first) == 1
            and all(node.get("resourceId") != SIGNED_IN for node in first),
            "Expected the foreground Android Lab to be signed out with one enabled login button.")
    expect(page.locator("#attached-select option").first).to_have_text("loginButton")
    page.locator("#attached-select").select_option(LOGIN)
    tapped = click_api(page, "#attached-tap", "/api/android_tap")
    require(tapped.get("tapped") is True, "Studio did not tap the Android Lab login button.")
    expect(page.locator("#attached-result")).to_have_text("已点击控件")
    second = click_api(page, "#attached-nodes", "/api/android_snapshot")["nodes"]
    require(any(node.get("resourceId") == SIGNED_IN for node in second),
            "The signed-in indicator did not appear after the Studio tap.")

    page.locator("#zoom-fit").click()
    ipad_image = ipad.locator(".live-image")
    expect(ipad_image).to_be_visible(timeout=45_000)
    prior_frame = ipad_image.get_attribute("src")
    click_api(page, "#attached-preview", "/api/android_preview")
    expect(android.locator(".preview-badge")).to_have_text("单帧预览")
    expect(ipad.locator(".preview-badge")).to_have_text("应用画面 · 实时")
    expect(ipad_image).not_to_have_attribute("src", prior_frame, timeout=30_000)
    expect(page.locator(".device .live-image:visible")).to_have_count(2)
    page.wait_for_function("""() => {
        const view = document.querySelector('#viewport').getBoundingClientRect();
        const frames = Array.from(document.querySelectorAll('.device .live-image:not([hidden])'));
        return frames.length === 2 && frames.every(img => {
            const box = img.getBoundingClientRect();
            return img.complete && img.naturalWidth > 0 && img.naturalHeight > 0 &&
                box.left >= view.left && box.top >= view.top &&
                box.right <= view.right && box.bottom <= view.bottom;
        });
    }""")
    if screenshot:
        expect(page.locator("dialog[open]")).to_have_count(0)
        workspace = page.locator("#workspace")
        hide = [] if workspace.inner_text().strip() == "apploop" else [workspace]
        page.screenshot(path=screenshot, animations="disabled", mask=hide,
                        mask_color="#f5f6fa")


def run(project, session_id, lease_id, screenshot):
    from playwright.sync_api import expect, sync_playwright

    require(project.is_dir(), "Project directory does not exist.")
    require(all(re.fullmatch(r"[a-f0-9]{32}", item) for item in (session_id, lease_id)),
            "Expected 32-character lowercase hexadecimal session and lease IDs.")
    engine = Engine(project)
    layout = engine.root / "studio-layout.json"
    require(not os.path.lexists(layout), "Expected a fresh Studio layout for this project.")
    status = session_request(project, "list")
    validate_session(status["sessions"], session_id)
    discovered = engine.call("apploop_android_devices", {})
    require(discovered.get("ok"), "Android device discovery failed.")
    matches = [item for item in discovered["devices"] if item.get("leaseId") == lease_id
               and item.get("kind") == "emulator" and item.get("state") == "device"]
    require(len(matches) == 1, "Expected one online emulator owned by the specified project lease.")
    target = {"serial": matches[0]["serial"], "leaseId": lease_id}
    key = _key("android", lease_id)

    with studio(project) as url, sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("APPLOOP_STUDIO_CHROMIUM") or None,
            args=["--disable-background-networking", "--no-proxy-server"],
        )
        try:
            context = browser.new_context(viewport={"width": 1500, "height": 950}, locale="zh-CN",
                                          reduced_motion="reduce", service_workers="block")
            violations = []
            guard(context, url, session_id, target, key, violations)
            page = context.new_page()
            page.set_default_timeout(30_000)
            page.on("pageerror", lambda _: violations.append("Studio raised a browser error."))
            try:
                page.goto(url, wait_until="domcontentloaded")
                page.get_by_text("本地已连接", exact=True).wait_for()
                require(not urlsplit(page.url).fragment, "Studio kept the launch fragment.")
                check_canvas(page, expect, session_id, key, screenshot)
            finally:
                context.close()
                if violations:
                    raise CheckFailed(violations[0])
        finally:
            browser.close()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--lease", required=True)
    parser.add_argument("--screenshot", type=Path, help="Save the combined Studio view as a PNG.")
    args = parser.parse_args()
    require(args.screenshot is None or args.screenshot.suffix.lower() == ".png",
            "Expected a .png screenshot path.")
    with phase("Checking Android Lab and iPad InputLab together in Studio"):
        run(args.project.expanduser().resolve(), args.session, args.lease, args.screenshot)
    print("Studio mobile check passed.")


if __name__ == "__main__":
    try:
        main()
    except CheckFailed as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        sys.exit("Studio mobile check interrupted.")
