"""U01/U02/U04 UI extras in real Chrome against an isolated loopback stub.

Simulated: the node API (/api/state, /api/cache, POST endpoints) is a stub
serving fixed fixture state; static assets are the real ratatoss/static files.
"""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "ratatoss" / "static"
TYPES = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".webp": "image/webp"}


def progress(**extra):
    base = {"outcome": "open", "verified_bytes": 0, "total_bytes": 100, "file_verified": False,
            "activity": [], "connection": None, "eta": None, "reason": None}
    base.update(extra)
    return base


def fixture_state():
    return {
        "mode": "paired", "pairs": [],
        # Same device fields as PairedNode.snapshot (paired_node.py) so render() does not throw.
        "device": {"controller": "online", "display_name": "Máy thử", "device_id": "d-self",
                   "enrolled": True, "rx_slots": 1, "tx_slots": 1, "rx_active": 0, "tx_active": 0,
                   "links": ["direct"]},
        "offers": [
            {"offer_id": "o-full", "state": "PENDING", "file_name": "lon.bin", "source_name": "Nguồn",
             "size_bytes": 100, "expires_at": None, "save_location": None, "allow_forward": False,
             "space": {"location": "D:\\Nhan", "sufficient": False,
                       "volumes": [{"required_bytes": 100, "free_bytes": 10}]}},
            {"offer_id": "o-unknown", "state": "PENDING", "file_name": "nho.bin", "source_name": "Nguồn",
             "size_bytes": 5, "expires_at": None, "save_location": None, "allow_forward": False,
             "space": None},
        ],
        "jobs": [
            {"job_id": "j-space", "role": "TARGET", "file_name": "lon.bin", "state": "OPEN",
             "error": {"code": "NO_SPACE"}, "can_retry_delivery": True, "scheduler": None,
             "progress": progress(speed_bps=None, eta_seconds=None)},
            {"job_id": "j-src", "role": "SOURCE", "file_name": "gui.bin", "state": "OPEN",
             "scheduler": "PLARS", "progress": progress(),
             "targets": [{"device_id": "t1", "device_name": "Đích 1", "state": "RECEIVING",
                          "progress": progress(verified_bytes=50, speed_bps=2048, eta_seconds=25)}]},
        ],
    }


class Stub:
    def __init__(self):
        self.posts = []
        self.cache = {"total_bytes": 4096, "reclaimable_bytes": 1024, "retention_days": 7}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, payload, ctype="application/json"):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/api/state":
                    return self.reply(200, fixture_state())
                if path == "/api/cache":
                    return self.reply(200, stub.cache)
                if path.startswith("/api/"):
                    return self.reply(404, {"error": {"code": "NOT_FOUND", "message": "stub"}})
                file = STATIC / ("index.html" if path == "/" else path.lstrip("/"))
                if not file.is_file():
                    return self.reply(404, b"", "text/plain")
                self.reply(200, file.read_bytes(), TYPES.get(file.suffix, "application/octet-stream"))

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                stub.posts.append((self.path, raw))
                if self.path == "/api/cache/cleanup":
                    stub.cache = {"total_bytes": 3072, "reclaimable_bytes": 0, "retention_days": 7}
                    return self.reply(200, {"freed_bytes": 1024})
                self.reply(200, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"


@unittest.skipUnless(os.environ.get("RATATOSS_TEST_CHROMIUM"), "RATATOSS_TEST_CHROMIUM not set")
class UiExtrasChromeTests(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright
        self.stub = Stub()
        self.addCleanup(self.stub.server.shutdown)
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(executable_path=os.environ["RATATOSS_TEST_CHROMIUM"])
        self.addCleanup(browser.close)
        self.page = browser.new_page()
        self.page.goto(self.stub.url)

    def open_view(self, name):
        # Views other than the overview are hidden until the user picks them in the side nav.
        nav = self.page.get_by_role("navigation", name="Điều hướng chính")
        if name == "Tiến độ":
            # Progress is the second tab of the "Luồng truyền" entry.
            nav.get_by_role("link", name="Luồng truyền", exact=True).click()
            self.page.locator("#luong-truyen").get_by_role("link", name="Tiến độ", exact=True).click()
            return
        nav.get_by_role("link", name=name, exact=True).click()
        if name == "Thiết bị":
            self.page.get_by_role("tab", name="Bộ nhớ đệm").click()

    def test_offer_space_blocks_only_known_insufficient(self):
        from playwright.sync_api import expect
        self.open_view("Nhận")
        full = self.page.locator('[data-offer-id="o-full"]')
        expect(full).to_contain_text("D:\\Nhan")
        expect(full).to_contain_text("Không đủ dung lượng")
        expect(full.get_by_role("button", name="Chấp nhận")).to_be_disabled()
        unknown = self.page.locator('[data-offer-id="o-unknown"]')
        expect(unknown).to_contain_text("Chưa xác định dung lượng trống")
        expect(unknown.get_by_role("button", name="Chấp nhận")).to_be_enabled()

    def test_no_space_retry_without_name(self):
        from playwright.sync_api import expect
        self.open_view("Tiến độ")
        box = self.page.locator('[data-job-id="j-space"]')
        expect(box.locator("input")).to_have_count(0)
        box.get_by_role("button", name="Thử lưu lại").click()
        for _ in range(50):
            if self.stub.posts:
                break
            self.page.wait_for_timeout(100)
        self.assertEqual(self.stub.posts[0][0], "/api/jobs/j-space/retry-delivery")
        self.assertEqual(json.loads(self.stub.posts[0][1]), {"file_name": ""})

    def test_cache_panel_confirm_cancel_and_refresh(self):
        from playwright.sync_api import expect
        self.open_view("Thiết bị")
        panel = self.page.locator("#bo-nho-dem")
        expect(panel).to_contain_text("4.096 byte")
        expect(panel).to_contain_text("1.024 byte")
        expect(panel).to_contain_text("7 ngày")
        panel.get_by_role("button", name="Dọn bộ nhớ đệm").click()
        self.page.get_by_role("button", name="Hủy").click()
        self.page.wait_for_timeout(300)
        self.assertEqual([p for p in self.stub.posts if p[0] == "/api/cache/cleanup"], [])
        panel.get_by_role("button", name="Dọn bộ nhớ đệm").click()
        self.page.get_by_role("button", name="Xác nhận dọn").click()
        expect(panel).to_contain_text("Đã giải phóng 1.024 byte")
        expect(panel).to_contain_text("3.072 byte")
        cleanup = [p for p in self.stub.posts if p[0] == "/api/cache/cleanup"]
        self.assertEqual(cleanup, [("/api/cache/cleanup", b"")])

    def test_missing_deadline_is_not_shown_as_epoch(self):
        from playwright.sync_api import expect
        self.open_view("Nhận")
        unknown = self.page.locator('[data-offer-id="o-unknown"]')
        expect(unknown).to_contain_text("Chưa rõ thời hạn")
        expect(unknown).not_to_contain_text("1970")

    def test_cache_config_error_is_explained(self):
        from playwright.sync_api import expect
        self.stub.cache = {"total_bytes": 0, "reclaimable_bytes": 0, "retention_days": None,
                           "config_error": "INVALID_RETENTION_DAYS"}
        self.open_view("Thiết bị")
        panel = self.page.locator("#bo-nho-dem")
        expect(panel).to_contain_text("RATATOSS_CACHE_RETENTION_DAYS không hợp lệ")
        expect(panel).to_contain_text("Không tự động dọn")

    def test_scheduler_speed_and_eta(self):
        from playwright.sync_api import expect
        src = self.page.locator('[data-job-id="j-src"]')
        expect(src).to_contain_text("Lập lịch: PLARS")
        target = src.locator('[data-device="t1"]')
        expect(target).to_contain_text("Tốc độ: 2 KB/giây")
        expect(target).to_contain_text("Còn khoảng 25 giây")
        own = self.page.locator('[data-job-id="j-space"]')
        expect(own).to_contain_text("Lập lịch: không xác định")
        expect(own).to_contain_text("Tốc độ: chưa xác định")


if __name__ == "__main__":
    unittest.main()
