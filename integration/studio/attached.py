#!/usr/bin/env python3
"""Exercise attached canvas cards without touching any pre-existing device."""
from contextlib import ExitStack
from argparse import ArgumentParser
import base64
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch

from check import Engine, studio, require, wait_for
from apploop.device import Device
from apploop.gallery import generate_sample_png
from apploop.inventory import _key
from playwright.sync_api import sync_playwright, expect


def inspect(page, key, mock):
    page.locator("#add").click()
    page.locator("#add-attached").click()
    item = page.locator(".catalog-item").filter(has_text=key[-5:])
    expect(item).to_have_count(1, timeout=65000)
    item.click()
    expect(page.locator("#attached-inspector")).to_be_visible()
    expect(page.locator("#device-inspector")).to_be_hidden()
    page.locator("#attached-preview").click()
    expect(page.locator("#confirm-dialog")).to_be_visible()
    page.locator("#confirm-dialog [value='cancel']").click()
    expect(page.locator(".attached.selected .live-image")).to_be_hidden()
    page.locator("#attached-preview").click()
    page.locator("#confirm-action").click()
    view = page.locator(".attached.selected .live-image")
    expect(view).to_be_visible(timeout=30000)
    require(view.evaluate("img => img.decode().then(() => img.naturalWidth > 0)"), "Unreadable preview.")
    expect(page.locator(".attached.selected .preview-badge")).to_have_text("单帧预览")
    page.locator("#attached-clear").click()
    expect(view).to_be_hidden()
    if mock:
        page.locator("#attached-nodes").click()
        page.locator("#confirm-action").click()
        expect(page.locator("#attached-select")).to_have_value("test.sample:id/go")
        page.locator("#attached-tap").click()
        page.locator("#confirm-action").click()
        expect(page.locator("#attached-result")).to_have_text("已点击控件")


def run(use_simulator=False):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="apploop-catalog-")))
        project = root / "workspace"
        project.mkdir()
        stack.enter_context(patch.dict(os.environ, APPLOOP_HOME=str(root / "state")))
        target = "0" * 32
        if use_simulator:
            device = stack.enter_context(Device(root, lambda: False, model="iphone"))
            device.verify_ownership()
            target = _key("simulator", device.udid.upper())
        url = stack.enter_context(studio(project))
        play = stack.enter_context(sync_playwright())
        browser = play.chromium.launch(executable_path=os.environ.get("APPLOOP_STUDIO_CHROMIUM") or None,
                                       args=["--disable-background-networking", "--no-proxy-server"])
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1376, "height": 900}, reduced_motion="reduce")
        failures, actions = [], []
        page.on("pageerror", lambda e: failures.append(e.name))

        def route(request):
            path = urlsplit(request.request.url).path
            if path in ("/api/list", "/api/layout", "/api/info") or not path.startswith("/api/"):
                return request.continue_()
            args = request.request.post_data_json
            if use_simulator:
                if path == "/api/devices_list" or (path == "/api/devices_preview" and
                        args == {"key": target, "allowPreview": True}):
                    actions.append(path)
                    return request.continue_()
                failures.append("Unexpected call")
                return request.abort()
            data = {
                "/api/devices_list": {"sources": {"android": {"available": True}}, "devices": [
                    {"model": "android", "kind": "device", "key": target, "serial": "fake-serial",
                     "state": "device", "name": "Android"}]},
                "/api/android_preview": {"data": base64.b64encode(generate_sample_png()).decode(),
                                         "width": 64, "height": 64, "mimeType": "image/png"},
                "/api/android_snapshot": {"nodes": [{"resourceId": "test.sample:id/go", "enabled": True}]},
                "/api/android_tap": {"tapped": True},
            }
            if path not in data or ("android_" in path and (
                    args.get("allowDevice") is not True or args.get("serial") != "fake-serial")):
                failures.append("Unexpected mock call")
                return request.abort()
            actions.append(path)
            request.fulfill(json={"ok": True, **data[path]})

        page.route("**/*", route)
        page.set_default_timeout(30000)
        page.goto(url)
        page.get_by_text("本地已连接", exact=True).wait_for()
        inspect(page, target, not use_simulator)
        path = Engine(project).root / "studio-layout.json"
        wait_for(lambda: path.is_file() and target in path.read_text(), "Card was not persisted.")
        body = path.read_text()
        require("fake-serial" not in body and "base64," not in body and "allowDevice" not in body,
                "Transient device data saved to disk.")
        require(actions.count("/api/devices_preview" if use_simulator else "/api/android_preview") == 1,
                "Unexpected preview count.")
        page.reload()
        expect(page.locator(".device.attached")).to_have_count(1)
        expect(page.locator(".attached .live-image")).to_be_hidden()
        page.locator(".attached .device-label").click()
        page.locator("#attached-remove").click()
        expect(page.locator(".device.attached")).to_have_count(0)
        require(not failures, "Unexpected page or routing error.")
    if use_simulator:
        require(device.cleanup == "complete", "Simulator cleanup failed.")
    print(json.dumps({"ok": True, "target": "ios-simulator" if use_simulator else "mock-android",
                      "screenReads": 1, "cleanup": "complete"}))


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--simulator", action="store_true")
    run(parser.parse_args().simulator)
