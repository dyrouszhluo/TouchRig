#!/usr/bin/env python3
"""Playwright Chromium check for Studio RuntimeKit, GATT, and Gallery inspectors."""

from argparse import ArgumentParser
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
from select import select
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SESSION_RE = re.compile(r"^[a-f0-9]{32}$")
FAKE_SID = "a" * 32


class CheckFailed(RuntimeError):
    pass


def require(cond, msg):
    if not cond:
        raise CheckFailed(msg)


@contextmanager
def phase(label):
    print(label, flush=True)
    try:
        yield
    except CheckFailed:
        raise
    except Exception as err:
        raise CheckFailed(f"{label} failed ({type(err).__name__}).") from None


@contextmanager
def studio(project):
    cmd = [sys.executable, str(ROOT / "bin/apploop"), "--project", str(project), "canvas", "--no-open"]
    with subprocess.Popen(cmd, cwd=project, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as proc:
        try:
            require(select([proc.stdout], [], [], 15)[0], "Studio did not announce readiness.")
            url = proc.stdout.readline().strip()
            parts = urlsplit(url)
            require(parts.scheme == "http" and parts.hostname == "127.0.0.1" and parts.port
                    and parts.fragment.startswith("token="), "Expected a loopback launch link.")
            yield url
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


class MockBackend:
    """Deterministic fake Studio API state for RuntimeKit, GATT, and Gallery."""

    def __init__(self):
        self.requests, self.fail_next = [], {}
        self.reset_runtime()
        self.reset_gatt()

    def reset_runtime(self):
        self._rt_seq = 0
        self.rt = {
            "login": {"status": "signed-out", "alias": None}, "route": "home",
            "storage": {"profileResult": None},
            "network": {"profile": {"hits": 0, "misses": 0, "outcome": None}}, "logs": [],
        }

    def reset_gatt(self):
        self._gatt_seq = 0
        self.gatt = {
            "state": "idle", "events": [],
            "characteristics": {
                "2A37": {"value": 72, "properties": ["read", "notify"], "subscribed": False},
                "FFF1": {"value": 0, "properties": ["read", "write", "notify"], "subscribed": False},
            },
        }

    def _log(self, event, **fields):
        self._rt_seq += 1
        self.rt["logs"].append({"sequence": self._rt_seq, "level": "info", "event": event, "fields": fields})

    def _ev(self, action, char=None, value=None):
        self._gatt_seq += 1
        ev = {"seq": self._gatt_seq, "action": action, "state": self.gatt["state"]}
        if char is not None:
            ev["characteristic"] = char
        if value is not None:
            ev["value"] = value
        self.gatt["events"].append(ev)

    def handle_runtime(self, body):
        op, params = body.get("operation"), body.get("params") or {}
        if op == "reset":
            self.reset_runtime()
            self._log("runtime.reset")
        elif op == "mock":
            self.rt["network"]["profile"]["outcome"] = params.get("outcome")
            self._log("network.mock", endpoint=params.get("endpoint"), outcome=params.get("outcome"))
        elif op == "perform":
            name, args = params.get("name"), params.get("args") or {}
            if name in ("login", "switch-account"):
                self.rt["login"] = {"status": "signed-in", "alias": args.get("alias")}
                self._log(f"auth.{name}", alias=args.get("alias"))
            elif name == "expire":
                self.rt["login"]["status"] = "expired"
                self._log("auth.expire")
            elif name == "logout":
                self.rt["login"] = {"status": "signed-out", "alias": None}
                self._log("auth.logout")
            elif name == "route":
                self.rt["route"] = args.get("route", "home")
                self._log("nav.route", route=self.rt["route"])
            elif name == "fetch-profile":
                net = self.rt["network"]["profile"]
                net["hits"] += 1
                self.rt["storage"]["profileResult"] = net["outcome"] or "ok"
                self._log("profile.fetch", outcome=self.rt["storage"]["profileResult"])
        return {"ok": True, "exitCode": 0, "snapshot": self.rt}

    def handle_gatt(self, body):
        op, params = body.get("operation"), body.get("params") or {}
        char = params.get("characteristic")
        transitions = {"advertise": "advertising", "scan": "scanned", "connect": "connected", "disconnect": "idle"}
        if op == "reset":
            self.reset_gatt()
            self._ev("reset")
        elif op in transitions:
            self.gatt["state"] = transitions[op]
            self._ev(op)
        elif op == "write":
            self.gatt["characteristics"][char]["value"] = params["value"]
            self._ev("write", char, params["value"])
        elif op == "read":
            self._ev("read", char, self.gatt["characteristics"][char]["value"])
        elif op == "subscribe":
            self.gatt["characteristics"][char]["subscribed"] = True
            self._ev("subscribe", char)
        elif op == "notify":
            self._ev("notify", char, self.gatt["characteristics"][char]["value"])
        return {"ok": True, "exitCode": 0, "snapshot": self.gatt}

    def install(self, context):
        self.session = session = {
            "id": FAKE_SID, "name": "iPhone · 相机测试", "model": "iphone", "demo": True,
            "state": "running", "stage": "running", "allowPreview": False, "createdAt": int(time.time()),
            "media": {"camera": "off", "microphone": "off", "active": False},
        }
        send = lambda r, p, s=200: r.fulfill(status=s, content_type="application/json; charset=utf-8", body=json.dumps(p))

        def on_api(route):
            path = urlsplit(route.request.url).path
            if path in ("/api/start", "/api/stop", "/api/source", "/api/pad"):
                return route.abort()
            if path == "/api/list":
                return send(route, {"ok": True, "exitCode": 0, "sessions": [session]})
            if path == "/api/snapshot":
                body = route.request.post_data_json or {}
                self.requests.append((path, body))
                if not body.get("check"):
                    receipt = {"visible": ["favorite", "title"]}
                elif body.get("check") == "hittable" and body.get("target") == "favorite":
                    receipt = {"check": {"status": "failed", "reason": "intercepted"}}
                elif body.get("check") == "notTruncated" and body.get("target") == "title":
                    receipt = {"check": {"status": "failed", "reason": "text_overflows",
                                         "availableWidth": 164, "requiredWidth": 226}}
                else:
                    return send(route, {"ok": False, "error": {"message": "Unexpected UI probe."}}, 400)
                return send(route, {"ok": True, "receipt": receipt})
            if path == "/api/pencil":
                return send(route, {"ok": True, "exitCode": 0, "receipt": {"layer": "pencilkit-document", "canvasFound": False}})
            if path == "/api/events":
                return send(route, {"ok": True, "exitCode": 0, "events": []})
            if path in ("/api/runtime", "/api/gatt", "/api/gallery"):
                body = route.request.post_data_json or {}
                self.requests.append((path, body))
                if path in self.fail_next:
                    msg = self.fail_next.pop(path)
                    return send(route, {"ok": False, "exitCode": 3, "error": {"code": "MOCK_ERR", "message": msg}}, 409)
                if path == "/api/runtime":
                    return send(route, self.handle_runtime(body))
                if path == "/api/gatt":
                    return send(route, self.handle_gatt(body))
                return send(route, {"ok": True, "exitCode": 0, "asset": body.get("asset")})
            route.continue_()

        context.route("**/api/**", on_api)


@contextmanager
def studio_page(browser, url, size=(1440, 900), mock=None):
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]}, locale="zh-CN", reduced_motion="reduce")
    try:
        if mock is not None:
            mock.install(ctx)
        else:
            ctx.route("**/api/{start,stop,source,pad}", lambda r: r.abort())
        page = ctx.new_page()
        page.set_default_timeout(12_000)
        errors = []
        page.on("pageerror", lambda _: errors.append(True))
        page.goto(url, wait_until="domcontentloaded")
        page.get_by_text("本地已连接", exact=True).wait_for()
        require(not urlsplit(page.url).fragment, "Studio kept the launch fragment.")
        yield page
        require(not errors, "Studio raised an uncaught browser error.")
    finally:
        ctx.close()


def open_panel(page, panel_id):
    if page.locator(f"#{panel_id}").get_attribute("open") is None:
        page.locator(f"#{panel_id} > summary").click()


def click_api(page, selector, api_path):
    with page.expect_response(lambda r: urlsplit(r.url).path == api_path and r.request.method == "POST",
                              timeout=180_000 if api_path == "/api/gallery" else 15_000) as resp:
        page.locator(selector).click()
    return resp.value


def check_targets(page, expect):
    open_panel(page, "target-options")
    expect(page.locator("#hit-check")).to_be_disabled()
    click_api(page, "#snapshot", "/api/snapshot")
    page.locator("#targets").select_option("favorite")
    click_api(page, "#hit-check", "/api/snapshot")
    result = page.locator("#check-result")
    expect(result).to_contain_text("遮挡")
    expect(result).to_have_attribute("data-state", "failed")
    page.locator("#targets").select_option("title")
    expect(result).to_be_hidden()
    click_api(page, "#text-check", "/api/snapshot")
    expect(result).to_contain_text("226 pt，可用 164 pt")
    expect(result).to_have_attribute("data-state", "failed")


def check_runtime(page, expect, mock=None):
    open_panel(page, "runtime-panel")
    require(click_api(page, "#runtime-inspect", "/api/runtime").ok, "Runtime inspect failed.")
    if mock:
        require(mock.requests[-1][1]["operation"] == "inspect", "Unexpected runtime inspect payload.")
    click_api(page, "#runtime-login-a", "/api/runtime")
    expect(page.locator("#runtime-login")).to_have_text("已登录 (demo-a)")
    expect(page.locator("#runtime-login-b")).to_have_text("切到 demo-b")
    click_api(page, "#runtime-login-b", "/api/runtime")
    if mock:
        require(mock.requests[-1][1]["params"] == {"name": "switch-account", "args": {"alias": "demo-b"}},
                "Expected switch-account request.")
    expect(page.locator("#runtime-login")).to_have_text("已登录 (demo-b)")
    page.locator("#runtime-route-select").select_option("profile")
    click_api(page, "#runtime-route-go", "/api/runtime")
    expect(page.locator("#runtime-route")).to_have_text("个人资料 (profile)")
    page.locator("#runtime-mock-select").select_option("http-500")
    click_api(page, "#runtime-mock-apply", "/api/runtime")
    click_api(page, "#runtime-fetch-profile", "/api/runtime")
    expect(page.locator("#runtime-storage")).to_have_text("http-500")
    expect(page.locator("#runtime-network")).to_contain_text("命中 1")
    expect(page.locator("#runtime-logs li")).not_to_have_count(0)
    click_api(page, "#runtime-expire", "/api/runtime")
    expect(page.locator("#runtime-login")).to_contain_text("已过期")
    click_api(page, "#runtime-logout", "/api/runtime")
    expect(page.locator("#runtime-login")).to_have_text("未登录")
    if mock:
        mock.fail_next["/api/runtime"] = "模拟 Runtime 错误"
        click_api(page, "#runtime-inspect", "/api/runtime")
        expect(page.locator("#runtime-error")).to_have_text("模拟 Runtime 错误")
        click_api(page, "#runtime-reset", "/api/runtime")
        expect(page.locator("#runtime-error")).to_be_hidden()


def check_gatt(page, expect, mock=None):
    open_panel(page, "gatt-panel")
    for sel, state in (("#gatt-reset", "空闲 (idle)"), ("#gatt-advertise", "广播中 (advertising)"),
                       ("#gatt-scan", "已扫描 (scanned)"), ("#gatt-connect", "已连接 (connected)")):
        click_api(page, sel, "/api/gatt")
        expect(page.locator("#gatt-state")).to_have_text(state)
    page.locator("#gatt-char").select_option("FFF1")
    page.locator("#gatt-value").fill("77")
    click_api(page, "#gatt-write", "/api/gatt")
    if mock:
        require(mock.requests[-1][1]["params"] == {"characteristic": "FFF1", "value": 77}, "Unexpected GATT write.")
    expect(page.locator("#gatt-char-fff1")).to_have_text("77")
    click_api(page, "#gatt-read", "/api/gatt")
    click_api(page, "#gatt-subscribe", "/api/gatt")
    expect(page.locator("#gatt-char-fff1")).to_have_text("77 · 已订阅")
    expect(page.locator("#gatt-notify")).to_be_enabled()
    click_api(page, "#gatt-notify", "/api/gatt")
    expect(page.locator("#gatt-events li")).not_to_have_count(0)
    if mock:
        mock.fail_next["/api/gatt"] = "模拟 GATT 错误"
        click_api(page, "#gatt-read", "/api/gatt")
        expect(page.locator("#gatt-error")).to_have_text("模拟 GATT 错误")
    click_api(page, "#gatt-disconnect", "/api/gatt")
    expect(page.locator("#gatt-state")).to_have_text("空闲 (idle)")
    expect(page.locator("#gatt-error")).to_be_hidden()


def check_gallery(page, expect, mock=None):
    open_panel(page, "gallery-panel")
    click_api(page, "#gallery-sample", "/api/gallery")
    expect(page.locator("#gallery-status")).to_have_text("已导入：示例图片")
    click_api(page, "#gallery-movie", "/api/gallery")
    expect(page.locator("#gallery-status")).to_have_text("已导入：示例视频")
    if mock:
        before = len(mock.requests)
        page.locator("#gallery-asset").fill("../escape.jpg")
        page.locator("#gallery-import").click()
        require(len(mock.requests) == before, "Invalid relative path should not trigger gallery request.")
        page.locator("#gallery-asset").fill("apploop/media/photo.jpg")
        click_api(page, "#gallery-import", "/api/gallery")
        require(mock.requests[-1][1]["asset"] == "apploop/media/photo.jpg", "Unexpected gallery asset payload.")
        expect(page.locator("#gallery-status")).to_have_text("已导入：apploop/media/photo.jpg")
        mock.fail_next["/api/gallery"] = "模拟相册错误"
        click_api(page, "#gallery-sample", "/api/gallery")
        expect(page.locator("#gallery-error")).to_have_text("模拟相册错误")


def run_mock(browser, expect):
    with TemporaryDirectory(prefix="apploop-studio-inspectors-") as scratch:
        root = Path(scratch)
        project = root / "project"
        project.mkdir()
        mock = MockBackend()
        with patch.dict(os.environ, APPLOOP_HOME=str(root / "state"), DEBUG="", PWDEBUG=""), studio(project) as url:
            with phase("Testing RuntimeKit, GATT, Gallery on desktop"), studio_page(browser, url, mock=mock) as page:
                expect(page.locator("#device-state")).to_contain_text("运行中")
                check_runtime(page, expect, mock)
                check_gatt(page, expect, mock)
                check_gallery(page, expect, mock)
                check_targets(page, expect)
                with phase("Verifying device switch clears stale snapshots"):
                    page.locator(".tablet .device-label").click()
                    for sel in ("#runtime-login", "#runtime-route", "#runtime-storage", "#runtime-network",
                                "#gatt-state", "#gatt-char-2a37", "#gatt-char-fff1"):
                        expect(page.locator(sel)).to_have_text("—")
                    expect(page.locator("#gallery-status")).to_have_text("")
                    expect(page.locator("#check-result")).to_be_hidden()
                    expect(page.locator("#hit-check")).to_be_disabled()
                    for sel in ("#runtime-inspect", "#gatt-inspect", "#gallery-sample"):
                        expect(page.locator(sel)).to_be_disabled()
                    page.locator(".phone .device-label").click()
                    expect(page.locator("#runtime-inspect")).to_be_enabled()
                with phase("Checking media counters, exit diagnosis and crash location"):
                    mock.session["media"].update(audioDropped=12, audioQueueDropped=12)
                    expect(page.locator("#audio-loss")).to_contain_text("模拟器队列 12 包")
                    mock.session.update(stage="diagnose_exit")
                    expect(page.locator("#device-stage")).to_contain_text("正在核对崩溃报告")
                    expect(page.locator("#snapshot")).to_be_disabled()
                    mock.session.update(stage="error", state="error", cleanup="complete",
                                        error={"code": "APP_CRASHED", "crash": {
                                            "signal": "SIGTRAP", "frames": [{"file": "Plan.swift", "line": 83}]}})
                    expect(page.locator("#session-error")).to_contain_text("SIGTRAP · Plan.swift:83")
            with phase("Testing compact mobile viewport"), studio_page(browser, url, size=(390, 844), mock=mock) as page:
                page.locator("#inspector-toggle").click()
                expect(page.locator("#inspector")).to_be_visible()
                check_targets(page, expect)
                for panel in ("runtime-panel", "gatt-panel", "gallery-panel"):
                    open_panel(page, panel)
                click_api(page, "#runtime-inspect", "/api/runtime")
                require(page.evaluate("document.documentElement.scrollWidth === innerWidth"),
                        "Inspector panels overflowed the compact viewport horizontally.")
                mock.session.update(stage="error", state="error", cleanup="complete", error={"code": "APP_EXITED"})
                expect(page.locator("#session-error")).to_contain_text("未找到匹配的崩溃报告")
                expect(page.locator("#hit-check")).to_be_disabled()


def run_live(browser, expect, session_id, project):
    require(bool(SESSION_RE.fullmatch(session_id)), "Invalid --live-session ID.")
    proj = Path(project).resolve()
    require(proj.is_dir(), "Project directory does not exist.")
    with phase("Testing inspectors against pre-existing live session"), studio(proj) as url, studio_page(browser, url) as page:
        target = page.locator(f'.device[data-session-id="{session_id}"][data-demo="true"] .device-label')
        expect(target).to_have_count(1)
        target.click()
        expect(page.locator("#device-state")).to_contain_text("运行中")
        open_panel(page, "runtime-panel")
        click_api(page, "#runtime-reset", "/api/runtime")
        check_runtime(page, expect)
        check_gatt(page, expect)
        check_gallery(page, expect)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--webkit", action="store_true", help="Run with Playwright WebKit.")
    parser.add_argument("--live-session", help="Existing 32-hex session ID (does not start or stop sessions).")
    parser.add_argument("--project", help="Project directory for --live-session mode.")
    args = parser.parse_args()
    if bool(args.live_session) != bool(args.project):
        sys.exit("Pass both --live-session and --project together.")
    try:
        from playwright.sync_api import expect, sync_playwright
    except ImportError:
        sys.exit("Playwright is required to run Studio inspector checks.")
    with sync_playwright() as pw:
        browser = pw.webkit.launch() if args.webkit else pw.chromium.launch(
            executable_path=os.environ.get("APPLOOP_STUDIO_CHROMIUM") or None,
            args=["--disable-background-networking", "--no-proxy-server"],
        )
        try:
            run_live(browser, expect, args.live_session, args.project) if args.live_session else run_mock(browser, expect)
        finally:
            browser.close()
    print("Studio inspector check passed.")


if __name__ == "__main__":
    try:
        main()
    except CheckFailed as err:
        sys.exit(str(err))
    except KeyboardInterrupt:
        sys.exit("Studio inspector check interrupted.")
    except Exception as err:
        sys.exit(f"Studio inspector check failed ({type(err).__name__}).")
