#!/usr/bin/env python3
"""Exercise the Studio review inbox without building an app or connecting devices."""

from argparse import ArgumentParser
from base64 import b64encode
from copy import deepcopy
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from struct import pack
from threading import Thread
from urllib.parse import urlsplit
from zlib import compress, crc32

from playwright.sync_api import expect, sync_playwright


STUDIO = Path(__file__).resolve().parents[2] / "studio"
NOW = 1_800_000_000_000
STATES = ("confirmed", "recheck", "needsEvidence", "working", "pending", "draft")


def mock_image():
    def chunk(kind, data):
        return pack(">I", len(data)) + kind + data + pack(">I", crc32(kind + data))

    header = chunk(b"IHDR", pack(">IIBBBBB", 120, 240, 8, 0, 0, 0, 0))
    pixels = b"".join(b"\0" + bytes([shade]) * 120 for shade in range(240))
    return b64encode(b"\x89PNG\r\n\x1a\n" + header + chunk(b"IDAT", compress(pixels)) + chunk(b"IEND", b"")).decode()


SCREENSHOT = mock_image()


class QuietStatic(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def fixture():
    cards = {}
    build = {"configuration": "Debug-iphonesimulator", "runtime": "iOS 27.3", "appDigest": "build-original"}
    attempt = {
        "at": NOW + 400, "reason": "COMPARABLE", "eligible": True, "imageVariant": "verification-3",
        "runId": "verified-run", "build": {**build, "appDigest": "build-fixed"}, "step": 8,
        "device": {"platform": "ios", "model": "iPhone 17", "bundleId": "dev.example.local"},
        "runtime": {"state": "connected", "freshness": "fresh", "login": {"status": "signed-in"}},
    }
    for number, state in enumerate(STATES, 1):
        card_id = ("123456"[number - 1]) * 32
        cards[card_id] = {
            "cardId": card_id, "number": number, "revision": 4, "state": state,
            "ref": f"touchrig://review/{card_id}", "createdAt": NOW, "updatedAt": NOW + 600,
            "expected": f"第 {number} 个问题：进度应为 3 <img src=x>",
            "selection": {"kind": "point", "coordinates": {"x": 12, "y": 92, "unit": "pt"},
                          "hit": {"class": "Button", "identifier": "finishLesson"}},
            "device": attempt["device"], "build": build, "step": 8,
            "frame": {"consistency": "sameTurn", "capturedAt": NOW, "width": 60, "height": 120},
            "scenario": {"name": "lesson-progress", "stepCount": 12},
            "context": {
                "runtime": {"state": "connected", "route": "lesson", "aligned": True, "accountProof": "private-proof"},
                "timeline": {"step": 8, "events": [{"kind": "action.started", "action": "tap", "args": {"target": "finishLesson"}}]},
            },
            "reason": "ENV_CHANGED" if state == "needsEvidence" else None,
            "verification": attempt if state in ("recheck", "confirmed") else None,
            "attempts": [{"at": NOW + 200, "reason": "ENV_CHANGED", "eligible": False},
                         {"at": NOW + 300, "reason": "RERUN_PASSED", "eligible": False, "imageVariant": "verification-2"},
                         attempt] if state in ("recheck", "confirmed") else [],
            "history": [
                {"at": NOW, "state": "pending", "event": "submitted"},
                {"at": NOW + 600, "state": state, "event": "verified", "note": "保留原始记录"},
            ],
        }
    cards["2" * 32]["selection"].update(
        kind="rect", bounds=[20, 40, 48, 49], coordinates={"x": 34, "y": 44.5, "unit": "pt"},
    )
    cards["1" * 32]["selection"]["coordinates"].update(x=4, y=116)
    return cards


def connect(page):
    cards = fixture()
    requests = []
    flags = {"offline": False, "conflict": False}

    def reply(route):
        request = route.request
        name = urlsplit(request.url).path.rsplit("/", 1)[-1]
        args = request.post_data_json or {}
        if name.startswith("review_"):
            requests.append((name, args))
        status = 200
        data = {}
        card = cards.get(args.get("cardId"))
        if name in ("info", "layout", "list") and flags["offline"]:
            status = 503
        elif name == "info":
            data = {"projectId": "review-qa", "projectName": "走查夹具"}
        elif name == "layout":
            data = {"layout": {"configurations": [], "selected": None, "hidden": [], "inspector": None}}
        elif name == "list":
            data = {"sessions": []}
        elif name == "devices_list":
            data = {"devices": []}
        elif name == "review_list":
            if flags["offline"]:
                status = 503
            else:
                rows = [deepcopy(item) for item in reversed(list(cards.values()))
                        if (not args.get("state") or item["state"] == args["state"])
                        and item["number"] < args.get("before", 100)]
                for row in rows:
                    row.update(platform=row["device"]["platform"], scenario=row["scenario"]["name"])
                limit = min(args["limit"], 3)
                data = {"cards": rows[:limit], "hasMore": len(rows) > limit}
        elif name == "review_show" and card:
            data = {"card": card}
        elif name == "review_image" and card:
            assert args.get("allowPreview") is True
            data = {"mimeType": "image/png", "data": SCREENSHOT, "variant": args["variant"]}
        elif name in ("review_confirm", "review_reopen", "review_submit", "review_discard") and card:
            assert isinstance(args.get("requestId"), str)
            if flags["conflict"] or args["revision"] != card["revision"]:
                status, data = 409, {"error": {"code": "REVIEW_CONFLICT", "message": "Changed"}}
                flags["conflict"] = False
                card["revision"] += 1
            elif name == "review_discard":
                assert card["state"] == "draft"
                del cards[card["cardId"]]
                data = {"discarded": True}
            else:
                assert (name, card["state"]) in {
                    ("review_confirm", "recheck"), ("review_reopen", "confirmed"), ("review_submit", "draft"),
                }
                state = "confirmed" if name == "review_confirm" else "pending"
                event = {"review_confirm": "confirmed", "review_reopen": "reopened", "review_submit": "submitted"}[name]
                card.update(state=state, revision=card["revision"] + 1)
                card["history"].append({"at": NOW + 800, "state": state, "event": event, "note": args.get("note")})
                data = {"card": card}
        elif name.startswith("review_"):
            status, data = 404, {"error": {"code": "REVIEW_NOT_FOUND", "message": "Missing"}}
        route.fulfill(status=status, json={"ok": status == 200, **data})

    page.route("**/api/**", reply)
    return flags, requests


def enter(page, url):
    page.goto(url)
    expect(page.locator("#connection")).to_contain_text("本地已连接")
    page.locator("#review-inbox-open").click()
    expect(page.locator("#review-inbox")).to_be_visible()


def click_card(page, digit):
    page.locator(f'[data-card-id="{str(digit) * 32}"]').click()
    expect(page.locator("#review-inbox-card-title")).to_have_text(f"走查卡 #{digit:03}")


def zoom_pair(page, x, y):
    pair = page.locator("#review-inbox-image-pair")
    zoom = page.locator("#review-inbox-zoom")
    expect(zoom).to_have_text("放大选区")
    zoom.click()
    expect(zoom).to_have_text("查看全图")
    expect(pair).to_have_attribute("data-zoomed", "true")
    views = pair.locator(".review-image-viewport")
    before, after = (views.nth(i).bounding_box() for i in range(2))
    assert all(abs(before[key] - after[key]) < 1 for key in ("y", "width", "height"))
    for view, box in zip(views.all(), (before, after)):
        img = view.locator("img").bounding_box()
        assert img["width"] > box["width"] and img["height"] > box["height"]
        for position, size, target in (("x", "width", x), ("y", "height", y)):
            span = box[size] / img[size]
            start = (box[position] - img[position]) / img[size]
            assert abs(start - max(0, min(1 - span, target - span / 2))) < .01
    return zoom


def desktop(page, url):
    flags, requests = connect(page)
    enter(page, url)
    expect(page.locator("#review-inbox-list button")).to_have_count(3)
    page.locator("#review-inbox-more").click()
    expect(page.locator("#review-inbox-list button")).to_have_count(6)
    assert any(name == "review_list" and args.get("before") == 4 for name, args in requests)
    page.locator("#review-inbox-filter").select_option("recheck")
    expect(page.locator("#review-inbox-list button")).to_have_count(1)
    click_card(page, 2)
    panel = page.locator("#review-inbox-content")
    expect(panel).to_contain_text("第 2 个问题：进度应为 3 <img src=x>")
    expect(panel).to_contain_text("(20, 40) → (48, 49) pt")
    expect(panel).to_contain_text("finishLesson")
    expect(panel).to_contain_text("build-original")
    expect(panel).to_contain_text("证据符合复验条件")
    expect(panel).to_contain_text("复验条件与原始现场一致，可人工对比。")
    expect(panel).not_to_contain_text("private-proof")
    assert not any(name == "review_image" for name, _ in requests)
    expect(panel.locator("img")).to_have_count(0)
    expect(page.locator("#review-inbox-zoom")).to_be_hidden()
    page.locator("#review-inbox-preview").click()
    expect(panel.locator("img")).to_have_count(2)
    assert {args["variant"] for name, args in requests if name == "review_image"} == {"marked", "verification-3"}
    zoom = zoom_pair(page, 34 / 60, 44.5 / 120)
    zoom.click()
    expect(page.locator("#review-inbox-image-pair")).to_have_attribute("data-zoomed", "false")
    zoom_pair(page, 34 / 60, 44.5 / 120)
    assert sum(name == "review_image" for name, _ in requests) == 2
    original = page.locator("#review-inbox-original")
    original.click()
    expect(original).to_have_text("显示标记")
    expect(page.locator("#review-inbox-image-pair")).to_have_attribute("data-zoomed", "true")
    assert any(name == "review_image" and args["variant"] == "original" for name, args in requests)
    original.click()
    expect(original).to_have_text("查看原图")
    page.locator("#review-inbox-preview").click()
    expect(panel.locator("img")).to_have_count(0)
    expect(zoom).to_be_hidden()
    expect(page.locator("#review-inbox-original")).to_be_hidden()
    panel.get_by_text("历次复验", exact=False).click()
    panel.get_by_role("button", name="预览这次对比").last.click()
    expect(panel.locator("img")).to_have_count(2)
    expect(zoom).to_have_text("放大选区")
    assert any(name == "review_image" and args["variant"] == "verification-2" for name, args in requests)
    page.locator("#review-inbox-copy").click()
    expect(page.locator("#review-inbox-message")).to_contain_text("引用")
    page.get_by_text("添加处理备注（可选）", exact=True).click()
    page.locator("#review-inbox-action-note").fill("已逐项复验")
    page.locator("#review-inbox-confirm").click()
    assert not any(name == "review_confirm" for name, _ in requests)
    page.locator("#confirm-action").click()
    expect(page.locator("#review-inbox-message")).to_have_text("已确认修复。")
    assert any(name == "review_confirm" and args["note"] == "已逐项复验" for name, args in requests)
    expect(page.locator("#review-inbox-confirm")).to_have_count(0)
    expect(panel).to_contain_text("已逐项复验")
    page.locator("#review-inbox-reopen").click()
    page.locator("#confirm-action").click()
    expect(page.locator("#review-inbox-message")).to_have_text("走查卡已重新打开。")
    expect(panel).to_contain_text("待处理")

    page.locator("#review-inbox-filter").select_option("draft")
    click_card(page, 6)
    page.locator("#review-inbox-submit").click()
    page.locator("#confirm-action").click()
    expect(page.locator("#review-inbox-message")).to_have_text("走查卡已加入上下文。")

    page.locator("#review-inbox-query").fill("touchrig://review/" + "3" * 32)
    page.locator("#review-inbox-find").click()
    expect(panel).to_contain_text("设备或系统环境与原卡不一致")
    expect(panel).to_contain_text("缺少复验截图")
    page.locator("#review-inbox-preview").click()
    expect(panel.locator("img")).to_have_count(1)
    expect(page.locator("#review-inbox-zoom")).to_be_hidden()
    expect(page.locator("#review-inbox-confirm")).to_have_count(0)
    expect(page.locator("#review-inbox-reopen")).to_be_visible()

    flags["offline"] = True
    page.locator("#review-inbox-reload").click()
    expect(page.locator("#review-inbox-list-status")).to_contain_text("暂时无法读取")
    page.keyboard.press("Escape")
    expect(page.locator("#review-inbox")).not_to_be_visible()
    expect(panel.locator("img")).to_have_count(0)


def mobile(page, url):
    flags, requests = connect(page)
    enter(page, url)
    expect(page.locator("#review-inbox-detail-pane")).not_to_be_visible()
    page.locator("#review-inbox-filter").select_option("confirmed")
    click_card(page, 1)
    page.locator("#review-inbox-preview").click()
    zoom = zoom_pair(page, 4 / 60, 116 / 120)
    assert page.locator("#review-inbox-detail-pane").evaluate("(el) => el.scrollWidth <= el.clientWidth")
    page.locator("#review-inbox-back").click()
    expect(page.locator("#review-inbox-content img")).to_have_count(0)
    expect(zoom).to_be_hidden()
    page.locator("#review-inbox-filter").select_option("draft")
    click_card(page, 6)
    expect(page.locator("#review-inbox-list-pane")).not_to_be_visible()
    expect(page.locator("#review-inbox-back")).to_be_visible()
    assert page.locator("#review-inbox").evaluate("(el) => el.scrollWidth <= el.clientWidth")
    assert page.locator("#review-inbox-detail-pane").evaluate("(el) => el.scrollWidth <= el.clientWidth")
    assert page.locator(".review-image-tile").first.bounding_box()["y"] == page.locator(".review-image-tile").last.bounding_box()["y"]
    flags["conflict"] = True
    page.locator("#review-inbox-discard").click()
    page.locator("#confirm-action").click()
    expect(page.locator("#review-inbox-message")).to_contain_text("卡片已更新")
    expect(page.locator("#review-inbox-discard")).to_be_visible()
    page.locator("#review-inbox-discard").click()
    page.locator("#confirm-action").click()
    expect(page.locator("#review-inbox-list-pane")).to_be_visible()
    expect(page.locator("[data-card-id='" + "6" * 32 + "']")).to_have_count(0)
    assert [args["revision"] for name, args in requests if name == "review_discard"] == [4, 5]
    expect(page.locator("#review-inbox-query")).to_be_focused()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", help="Path to Chrome if Playwright Chromium is unavailable")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietStatic, directory=STUDIO)) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/#token=mock-review"
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(executable_path=args.chrome)
                for scenario, width, height in [(desktop, 1240, 880), (mobile, 320, 700)]:
                    context = browser.new_context(viewport={"width": width, "height": height}, has_touch=scenario == mobile)
                    page = context.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    scenario(page, url)
                    assert not errors, errors
                    context.close()
                    print(f"{scenario.__name__}: passed")
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
