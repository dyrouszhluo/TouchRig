#!/usr/bin/env python3
"""Check Android watch in Studio using only a loopback fixture."""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import time
import tempfile
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from check import studio

STUDIO = Path(__file__).resolve().parents[2] / "studio"
LEASE = "a" * 32
SERIAL = "emulator-5554"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR1cAAAAASUVORK5CYII="
IMAGE = {"ok": True, "data": PNG, "mimeType": "image/png", "width": 1, "height": 1}


def run(webkit=False):
    rows = [
        {"model": "android", "kind": "emulator", "key": "1" * 32, "serial": SERIAL,
         "leaseId": LEASE, "state": "device", "name": "Leased"},
        {"model": "android", "kind": "device", "key": "2" * 32, "serial": "fixture-phone",
         "state": "device", "name": "Owned"},
        {"model": "android", "kind": "emulator", "key": "3" * 32, "serial": "fixture-unleased",
         "state": "device", "name": "External"},
        {"model": "android", "kind": "emulator", "key": "4" * 32, "serial": "emulator-5556",
         "leaseId": "invalid", "state": "device", "name": "Invalid"},
    ]
    with tempfile.TemporaryDirectory(prefix="apploop-watch-") as scratch, \
            patch.dict(os.environ, APPLOOP_HOME=str(Path(scratch) / "state")), \
            studio(Path(scratch)) as launch, sync_playwright() as play:
        parts = urlsplit(launch)
        origin = f"{parts.scheme}://{parts.netloc}"
        engine = play.webkit if webkit else play.chromium
        options = {} if webkit else {"executable_path": os.environ.get("APPLOOP_STUDIO_CHROMIUM") or None,
                                     "args": ["--disable-background-networking", "--no-proxy-server"]}
        browser = engine.launch(**options)
        try:
            context = browser.new_context(locale="zh-CN", service_workers="block")
            calls, failures, saved, held = [], [], [], []
            mode = {"preview": "ok"}

            def route_request(route):
                req = route.request
                url = urlsplit(req.url)
                if f"{url.scheme}://{url.netloc}" != origin:
                    failures.append("External request")
                    return route.abort()
                path = url.path
                if not path.startswith("/api/"):
                    if req.method == "GET" and (path == "/" or (
                            "/" not in path[1:] and (STUDIO / path[1:]).is_file())):
                        return route.continue_()
                    failures.append("Unexpected asset")
                    return route.abort()
                body = req.post_data_json if req.method == "POST" else None
                if path == "/api/info" and req.method == "GET":
                    data = {"projectName": "Fixture", "projectId": "fixture"}
                elif path == "/api/layout" and req.method == "GET":
                    data = {"layout": json.loads(saved[-1])["layout"] if saved else None}
                elif path == "/api/layout" and req.method == "POST" and set(body or {}) == {"layout"}:
                    saved.append(json.dumps(body))
                    data = {}
                elif path == "/api/list" and req.method == "POST" and body == {}:
                    data = {"sessions": []}
                elif path == "/api/devices_list" and req.method == "POST" and body == {}:
                    data = {"devices": rows, "sources": {"android": {"available": True},
                            "avd": {"available": True}, "physical": {"available": False},
                            "simulator": {"available": False}}}
                elif path == "/api/android_preview" and req.method == "POST" and body == {
                        "serial": SERIAL, "leaseId": LEASE}:
                    calls.append(time.monotonic())
                    if mode["preview"] == "hold":
                        held.append(route)
                        return
                    if mode["preview"] == "error":
                        return route.fulfill(json={"ok": False, "error": {"message": "fixture failure"}})
                    data = IMAGE
                else:
                    failures.append(f"Unexpected {req.method} {path}")
                    return route.abort()
                route.fulfill(json={"ok": True, **data})

            context.route("**/*", route_request)
            page = context.new_page()
            page.on("pageerror", lambda _: failures.append("Page error"))
            page.set_default_timeout(15000)
            page.goto(launch)
            page.get_by_text("本地已连接", exact=True).wait_for()

            def add(name):
                page.locator("#add").click()
                page.locator("#add-attached").click()
                item = page.locator(".catalog-item").filter(has_text=name)
                item.click()
                expect(page.locator("#attached-inspector")).to_be_visible()

            watch = page.locator("#attached-watch")
            for name in ("Owned", "External", "Invalid"):
                add(name)
                expect(watch).to_be_hidden()
            add("Leased")
            expect(watch).to_be_visible()
            expect(watch).to_have_attribute("aria-pressed", "false")
            assert not calls
            watch.click()
            expect(watch).to_have_attribute("aria-pressed", "true")
            badge = page.locator(".attached.selected .preview-badge")
            image = page.locator(".attached.selected .live-image")
            expect(badge).to_have_text("自动刷新")
            expect(image).to_be_visible()
            deadline = time.monotonic() + 8
            while len(calls) < 3 and time.monotonic() < deadline:
                page.wait_for_timeout(100)
            assert len(calls) >= 3, "Watch did not refresh"
            assert all(b - a >= 0.9 for a, b in zip(calls, calls[1:])), "Refresh too fast"

            mode["preview"] = "hold"
            deadline = time.monotonic() + 5
            while not held and time.monotonic() < deadline:
                page.wait_for_timeout(100)
            assert held, "No pending preview"
            watch.click()
            expect(watch).to_have_attribute("aria-pressed", "false")
            expect(image).to_be_hidden()
            try:
                held.pop().fulfill(json=IMAGE)
            except Exception:
                pass  # The browser may have aborted the request.
            count = len(calls)
            page.wait_for_timeout(1500)
            assert len(calls) == count
            expect(image).to_be_hidden()

            mode["preview"] = "ok"
            watch.click()
            expect(image).to_be_visible()
            page.reload()
            page.get_by_text("本地已连接", exact=True).wait_for()
            page.locator(".attached .device-label").filter(has_text="Leased").click()
            count = len(calls)
            page.wait_for_timeout(1500)
            assert len(calls) == count
            expect(image).to_be_hidden()
            # Reconnect the fixture inventory after restoring the saved card.
            page.locator("#attached-refresh").click()
            expect(watch).to_be_visible()
            watch.click()
            expect(image).to_be_visible()
            mode["preview"] = "error"
            expect(watch).to_have_attribute("aria-pressed", "false", timeout=10000)
            expect(image).to_be_hidden()
            count = len(calls)
            page.wait_for_timeout(1500)
            assert len(calls) == count

            mode["preview"] = "ok"
            watch.click()
            expect(image).to_be_visible()
            context.set_offline(True)
            page.evaluate("window.dispatchEvent(new Event('offline'))")
            expect(watch).to_have_attribute("aria-pressed", "false", timeout=10000)
            expect(image).to_be_hidden()
            context.set_offline(False)
            page.evaluate("window.dispatchEvent(new Event('online'))")
            # Reconnect through the Studio connection control if needed.
            if not page.get_by_text("本地已连接", exact=True).is_visible():
                page.locator("#connection").click()
            page.get_by_text("本地已连接", exact=True).wait_for()
            page.locator("#attached-refresh").click()
            expect(watch).to_be_visible()
            watch.click()
            expect(image).to_be_visible()
            rows[0]["leaseId"] = "b" * 32
            page.locator("#attached-refresh").click()
            expect(watch).to_have_attribute("aria-pressed", "false")
            expect(image).to_be_hidden()
            count = len(calls)
            page.wait_for_timeout(1500)
            assert len(calls) == count
            storage = page.evaluate("() => JSON.stringify({...localStorage, ...sessionStorage})")
            for value in (LEASE, SERIAL, PNG, "b" * 32):
                assert value not in storage and all(value not in body for body in saved), "Transient data persisted"
            assert not failures, failures
            context.close()
        finally:
            browser.close()
    print(json.dumps({"ok": True, "engine": "webkit" if webkit else "chromium"}))


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--webkit", action="store_true")
    run(parser.parse_args().webkit)
