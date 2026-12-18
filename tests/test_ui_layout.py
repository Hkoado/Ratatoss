"""UI-LAYOUT lane: balanced overview, drop boxes, device tabs, device lists, flow tabs.

Simulated: the node API (/api/state, /api/device-pairing, /api/cache) is a loopback stub
serving fixture state with fake device names; static assets are the real ratatoss/static files.
Run in real Chrome through Playwright (RATATOSS_TEST_CHROMIUM).
"""

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "ratatoss" / "static"
TYPES = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".webp": "image/webp",
         ".png": "image/png"}
SHOTS = os.environ.get("RATATOSS_UI_LAYOUT_SHOTS")


def progress(**extra):
    base = {"outcome": "open", "verified_bytes": 0, "total_bytes": 100, "file_verified": False,
            "activity": [], "connection": None, "eta": None, "reason": None}
    base.update(extra)
    return base


def pairs(count):
    return [{"pair_id": f"p-{i:02}", "device_id": f"d-{i:02}", "display_name": f"Máy {i:02}",
             "identity_code": f"AB{i:02}", "state": "ACTIVE"} for i in range(1, count + 1)]


def offer(offer_id, source, name="tep.bin"):
    return {"offer_id": offer_id, "state": "PENDING", "file_name": name, "source_name": source,
            "size_bytes": 100, "expires_at": None, "save_location": None, "allow_forward": False,
            "space": None}


def job(job_id, name, role="TARGET"):
    return {"job_id": job_id, "role": role, "file_name": name, "state": "OPEN", "error": None,
            "scheduler": None, "progress": progress(speed_bps=None, eta_seconds=None)}


def fixture_state(peer_count=12):
    return {
        "mode": "paired", "pairs": pairs(peer_count),
        "device": {"controller": "online", "display_name": "Máy thử", "device_id": "d-self",
                   "enrolled": True, "rx_slots": 1, "tx_slots": 1, "rx_active": 0, "tx_active": 0,
                   "links": ["direct"]},
        "offers": [offer("o-a1", "Máy 02", "a1.bin"), offer("o-a2", "Máy 02", "a2.bin"),
                   offer("o-b1", "Máy 05", "b1.bin"), offer("o-x1", "Máy lạ", "x1.bin")],
        "jobs": [job("j-1", "dau.bin"), job("j-2", "hai.bin"), job("j-3", "ba.bin")],
    }


class Stub:
    def __init__(self, peer_count=12):
        self.state = fixture_state(peer_count)
        self.direct = {"session": None, "pairs": pairs(peer_count)}
        self.posts = []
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
                    return self.reply(200, stub.state)
                if path == "/api/device-pairing" and stub.direct is not None:
                    return self.reply(200, stub.direct)
                if path == "/api/cache":
                    return self.reply(200, {"total_bytes": 4096, "reclaimable_bytes": 1024,
                                            "retention_days": 7})
                if path.startswith("/api/"):
                    return self.reply(404, {"error": {"code": "NOT_FOUND", "message": "stub"}})
                file = STATIC / ("index.html" if path == "/" else path.lstrip("/"))
                if not file.is_file():
                    return self.reply(404, b"", "text/plain")
                self.reply(200, file.read_bytes(), TYPES.get(file.suffix, "application/octet-stream"))

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                stub.posts.append((self.path, self.rfile.read(length) if length else b""))
                self.reply(200, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"


@unittest.skipUnless(os.environ.get("RATATOSS_TEST_CHROMIUM"), "RATATOSS_TEST_CHROMIUM not set")
class LayoutBase(unittest.TestCase):
    peer_count = 12
    width = 1280

    def setUp(self):
        from playwright.sync_api import sync_playwright
        self.stub = Stub(self.peer_count)
        self.addCleanup(self.stub.server.shutdown)
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(executable_path=os.environ["RATATOSS_TEST_CHROMIUM"])
        self.addCleanup(browser.close)
        self.page = browser.new_page(viewport={"width": self.width, "height": 900})
        self.page.set_default_timeout(4000)
        self.load()

    def load(self, hash_=""):
        self.page.goto(self.stub.url + hash_)
        self.page.wait_for_function("document.querySelectorAll('#tong-quan-thiet-bi li').length > 0")

    def nav(self, name):
        link = self.page.get_by_role("navigation", name="Điều hướng chính").get_by_role(
            "link", name=name, exact=True)
        link.click()
        from playwright.sync_api import expect
        expect(link).to_have_attribute("aria-current", "page")

    def rect(self, selector):
        return self.page.evaluate(
            "s => { const r = document.querySelector(s).getBoundingClientRect();"
            " return {x: r.x, y: r.y, w: r.width, h: r.height, b: r.bottom, r: r.right}; }", selector)


class OverviewLayoutTests(LayoutBase):
    def cards(self):
        return self.page.evaluate("""() => [...document.querySelector('.dashboard-panels').children].map(el => {
            const r = el.getBoundingClientRect();
            return {x: r.x, y: r.y, w: r.width, h: r.height, b: r.bottom, r: r.right, hidden: el.hidden};
        })""")

    def test_two_equal_columns_then_full_width_flow(self):
        first, second, flow = self.cards()[:3]
        self.assertAlmostEqual(first["w"], second["w"], delta=1.5)
        self.assertAlmostEqual(first["h"], second["h"], delta=1.5)
        self.assertAlmostEqual(first["y"], second["y"], delta=1.5)
        panels = self.rect(".dashboard-panels")
        self.assertAlmostEqual(flow["w"], panels["w"], delta=1.5)
        self.assertGreaterEqual(flow["y"], first["b"] - 1)

    def test_action_buttons_share_a_baseline(self):
        manage = self.rect('.dashboard-panels a[href="#thiet-bi"]')
        progress_link = self.rect('.dashboard-panels a[href="#tien-do"]')
        self.assertAlmostEqual(manage["b"], progress_link["b"], delta=1.5)

    def test_single_column_below_1000px(self):
        self.page.set_viewport_size({"width": 800, "height": 900})
        first, second = self.cards()[:2]
        panels = self.rect(".dashboard-panels")
        self.assertAlmostEqual(first["w"], panels["w"], delta=1.5)
        self.assertAlmostEqual(second["w"], panels["w"], delta=1.5)
        self.assertGreater(second["y"], first["b"] - 1)


class OverviewDropBoxTests(LayoutBase):
    def test_paired_devices_collapsed_when_many_and_scroll(self):
        from playwright.sync_api import expect
        box = self.page.locator("#tong-quan-cap-ghep")
        expect(box).to_have_js_property("open", False)
        summary = box.locator("summary")
        expect(summary).to_contain_text("12 thiết bị")
        summary.click()
        expect(box).to_have_js_property("open", True)
        self.assertTrue(self.page.evaluate(
            "() => { const l = document.getElementById('tong-quan-thiet-bi');"
            " return l.scrollHeight > l.clientHeight && getComputedStyle(l).overflowY !== 'visible'; }"))
        border = box.evaluate("e => getComputedStyle(e).borderTopWidth")
        self.assertNotEqual(border, "0px")

    def test_open_state_survives_polls(self):
        from playwright.sync_api import expect
        box = self.page.locator("#tong-quan-cap-ghep")
        box.locator("summary").click()
        self.page.wait_for_timeout(2600)
        expect(box).to_have_js_property("open", True)
        box.locator("summary").click()
        self.page.wait_for_timeout(2600)
        expect(box).to_have_js_property("open", False)

    def test_progress_picker_keeps_choice(self):
        from playwright.sync_api import expect
        picker = self.page.locator(".dashboard-panels").get_by_label("Lượt truyền", exact=True)
        expect(picker).to_have_count(1)
        expect(picker).to_have_value("j-1")
        expect(self.page.locator("#tong-quan-ten-tep")).to_have_text("dau.bin")
        picker.select_option("j-2")
        expect(self.page.locator("#tong-quan-ten-tep")).to_have_text("hai.bin")
        self.page.wait_for_timeout(2600)
        expect(picker).to_have_value("j-2")
        expect(self.page.locator("#tong-quan-ten-tep")).to_have_text("hai.bin")


class OverviewFewDevicesTests(LayoutBase):
    peer_count = 2

    def test_open_by_default_and_no_picker_for_one_job(self):
        from playwright.sync_api import expect
        expect(self.page.locator("#tong-quan-cap-ghep")).to_have_js_property("open", True)
        self.stub.state["jobs"] = self.stub.state["jobs"][:1]
        expect(self.page.locator("#tong-quan-chon-luot")).to_be_hidden()
        self.assertEqual(self.page.locator("#tong-quan-ten-tep").inner_text(), "dau.bin")


class DeviceTabsTests(LayoutBase):
    def open_devices(self):
        self.nav("Thiết bị")
        return self.page.get_by_role("tablist", name="Quản lý thiết bị")

    def test_tabs_semantics_and_arrow_keys(self):
        from playwright.sync_api import expect
        tablist = self.open_devices()
        names = ["Node cục bộ", "Bộ nhớ đệm", "Ghép thiết bị", "Đã ghép"]
        tabs = tablist.get_by_role("tab")
        expect(tabs).to_have_count(4)
        for index, name in enumerate(names):
            expect(tabs.nth(index)).to_contain_text(name)
        expect(tabs.nth(0)).to_have_attribute("aria-selected", "true")
        expect(tabs.nth(1)).to_have_attribute("tabindex", "-1")
        expect(self.page.get_by_role("tabpanel")).to_have_count(1)
        panel_id = tabs.nth(0).get_attribute("aria-controls")
        self.assertTrue(self.page.locator(f"#{panel_id}").is_visible())
        tabs.nth(0).focus()
        self.page.keyboard.press("ArrowRight")
        expect(tabs.nth(1)).to_be_focused()
        expect(tabs.nth(1)).to_have_attribute("aria-selected", "true")
        expect(self.page.locator("#bo-nho-dem")).to_be_visible()
        expect(self.page.locator("#thiet-bi-thong-tin")).to_be_hidden()
        self.page.keyboard.press("End")
        expect(tabs.nth(3)).to_be_focused()
        expect(self.page.locator("#the-cap-ghep")).to_be_visible()
        self.page.keyboard.press("ArrowRight")
        expect(tabs.nth(0)).to_be_focused()
        self.page.keyboard.press("Home")
        expect(tabs.nth(0)).to_have_attribute("aria-selected", "true")
        self.page.keyboard.press("ArrowLeft")
        expect(tabs.nth(3)).to_have_attribute("aria-selected", "true")

    def test_tab_bars_never_show_a_vertical_scrollbar(self):
        # Owner review 2026-12-14: the tab bar showed an up/down scrollbar.
        for view, width in (("Thiết bị", 1280), ("Thiết bị", 375), ("Luồng truyền", 1280)):
            self.page.set_viewport_size({"width": width, "height": 800})
            self.nav(view)
            bars = self.page.locator(".view:not([hidden]) .rt-tabs")
            self.assertGreater(bars.count(), 0)
            for index in range(bars.count()):
                state = bars.nth(index).evaluate(
                    "e => ({oy: getComputedStyle(e).overflowY, sh: e.scrollHeight, ch: e.clientHeight})")
                self.assertNotIn(state["oy"], ("auto", "scroll"), (view, width, state))

    def test_paired_tab_shows_count_and_keeps_ids(self):
        from playwright.sync_api import expect
        tablist = self.open_devices()
        expect(tablist.get_by_role("tab", name="Đã ghép")).to_contain_text("12")
        tablist.get_by_role("tab", name="Ghép thiết bị").click()
        for ident in ("ghep", "ghep-truc-tiep"):
            expect(self.page.locator(f"#{ident}")).to_be_visible()

    def test_selected_tab_survives_poll_and_view_switch(self):
        from playwright.sync_api import expect
        tablist = self.open_devices()
        tablist.get_by_role("tab", name="Bộ nhớ đệm").click()
        self.page.wait_for_timeout(2300)
        expect(tablist.get_by_role("tab", name="Bộ nhớ đệm")).to_have_attribute("aria-selected", "true")
        self.nav("Gửi tệp")
        self.nav("Thiết bị")
        expect(tablist.get_by_role("tab", name="Bộ nhớ đệm")).to_have_attribute("aria-selected", "true")
        expect(self.page.locator("#bo-nho-dem")).to_be_visible()

    def test_tab_hidden_when_all_panel_children_hidden(self):
        from playwright.sync_api import expect
        self.stub.direct = None
        self.stub.state["device"]["controller"] = "local"
        tablist = self.open_devices()
        expect(tablist.get_by_role("tab", name="Ghép thiết bị")).to_have_count(0, timeout=5000)
        expect(tablist.get_by_role("tab", name="Đã ghép")).to_have_count(0)
        expect(tablist.get_by_role("tab")).to_have_count(2)


class SendListTests(LayoutBase):
    def test_wifi_style_list(self):
        from playwright.sync_api import expect
        self.nav("Gửi tệp")
        box = self.page.locator("#dich-gui")
        expect(box).to_contain_text("Thiết bị đã ghép · 12")
        self.assertTrue(self.page.evaluate(
            "() => { const l = document.querySelector('#dich-gui .device-list');"
            " return l.scrollHeight > l.clientHeight && ['auto', 'scroll'].includes(getComputedStyle(l).overflowY); }"))
        rows = box.locator("label")
        expect(rows).to_have_count(12)
        first = rows.nth(0)
        expect(first.locator("strong")).to_have_text("Máy 01")
        expect(first).to_contain_text("Mã AB01")
        expect(first.locator("svg")).to_have_count(1)
        plain = first.evaluate("e => getComputedStyle(e).backgroundColor")
        first.click()
        expect(first.locator("input[name=target]")).to_be_checked()
        self.assertEqual(first.locator("input").get_attribute("value"), "d-01")
        self.assertNotEqual(first.evaluate("e => getComputedStyle(e).backgroundColor"), plain)
        self.page.wait_for_timeout(2300)
        expect(first.locator("input[name=target]")).to_be_checked()
        # The checkbox sits at the right edge of its row.
        row, checkbox = first.bounding_box(), first.locator("input").bounding_box()
        self.assertGreater(checkbox["x"], row["x"] + row["width"] / 2)


class ReceiveListTests(LayoutBase):
    def test_filter_by_device(self):
        from playwright.sync_api import expect
        self.nav("Nhận")
        filters = self.page.locator("#nhan-may")
        expect(filters.get_by_role("button", name="Tất cả", exact=False)).to_have_attribute(
            "aria-pressed", "true")
        expect(filters.get_by_role("button", name="Máy 02")).to_contain_text("2")
        expect(filters.get_by_role("button", name="Máy 05")).to_contain_text("1")
        expect(filters.get_by_role("button", name="Máy khác")).to_contain_text("1")
        before = self.page.locator("#danh-sach-nhan [data-offer-id]").count()
        filters.get_by_role("button", name="Máy 02").click()
        expect(filters.get_by_role("button", name="Máy 02")).to_have_attribute("aria-pressed", "true")
        visible = self.page.locator("#danh-sach-nhan [data-offer-id]:visible")
        expect(visible).to_have_count(2)
        expect(self.page.locator('[data-offer-id="o-b1"]')).to_be_hidden()
        self.assertEqual(self.page.locator("#danh-sach-nhan [data-offer-id]").count(), before)
        self.page.wait_for_timeout(2300)
        expect(visible).to_have_count(2)
        filters.get_by_role("button", name="Máy khác").click()
        expect(self.page.locator("#danh-sach-nhan [data-offer-id]:visible")).to_have_count(1)
        expect(self.page.locator('[data-offer-id="o-x1"]')).to_be_visible()
        filters.get_by_role("button", name="Tất cả", exact=False).click()
        expect(self.page.locator("#danh-sach-nhan [data-offer-id]:visible")).to_have_count(4)

    def test_filter_box_scrolls_with_many_devices(self):
        self.nav("Nhận")
        self.assertTrue(self.page.evaluate(
            "() => { const l = document.getElementById('nhan-may-ds');"
            " return l.scrollHeight > l.clientHeight && ['auto', 'scroll'].includes(getComputedStyle(l).overflowY); }"))

    def test_filter_keeps_offer_dom_nodes(self):
        self.nav("Nhận")
        self.page.evaluate(
            "document.querySelectorAll('#danh-sach-nhan [data-offer-id]').forEach(e => e.dataset.mark = '1')")
        self.page.locator("#nhan-may").get_by_role("button", name="Máy 05").click()
        self.page.wait_for_timeout(2300)
        self.assertEqual(self.page.evaluate(
            "document.querySelectorAll('#danh-sach-nhan [data-offer-id][data-mark]').length"), 4)


class FlowTabsTests(LayoutBase):
    def test_sidebar_has_five_entries_and_one_flow_entry(self):
        from playwright.sync_api import expect
        links = self.page.get_by_role("navigation", name="Điều hướng chính").get_by_role("link")
        expect(links).to_have_count(5)
        self.assertEqual([t.strip() for t in links.all_inner_texts()],
                         ["Tổng quan", "Thiết bị", "Gửi tệp", "Nhận", "Luồng truyền"])
        flow_link = links.nth(4)
        expect(flow_link).to_have_attribute("href", "#luong-truyen")
        flow_link.click()
        expect(flow_link).to_have_attribute("aria-current", "page")
        self.page.get_by_role("link", name="Tiến độ", exact=True).click()
        self.page.wait_for_function("location.hash === '#tien-do'")
        expect(self.page.locator("#tien-do")).to_be_visible()
        expect(flow_link).to_have_attribute("aria-current", "page")

    def test_tab_bar_in_both_views(self):
        from playwright.sync_api import expect
        self.nav("Luồng truyền")
        flow_view = self.page.locator("#luong-truyen")
        tabs = flow_view.get_by_role("link", name="Tiến độ", exact=True)
        expect(tabs).to_have_count(1)
        expect(flow_view.get_by_role("link", name="Luồng truyền", exact=True)).to_have_attribute(
            "aria-current", "page")
        tabs.click()
        progress_view = self.page.locator("#tien-do")
        expect(progress_view).to_be_visible()
        expect(progress_view.get_by_role("link", name="Tiến độ", exact=True)).to_have_attribute(
            "aria-current", "page")
        expect(progress_view.get_by_role("link", name="Xem luồng truyền")).to_have_count(0)
        progress_view.get_by_role("link", name="Luồng truyền", exact=True).click()
        expect(flow_view).to_be_visible()
        expect(progress_view).to_be_hidden()

    def test_direct_hash_to_progress_marks_flow_entry(self):
        from playwright.sync_api import expect
        self.load("#tien-do")
        expect(self.page.locator("#tien-do")).to_be_visible()
        expect(self.page.get_by_role("navigation", name="Điều hướng chính").get_by_role(
            "link", name="Luồng truyền", exact=True)).to_have_attribute("aria-current", "page")

    def test_overview_progress_link_goes_to_progress(self):
        self.assertEqual(
            self.page.locator('.dashboard-panels a:has-text("Xem tiến độ")').get_attribute("href"),
            "#tien-do")

    def test_mobile_sidebar_five_columns(self):
        self.page.set_viewport_size({"width": 375, "height": 800})
        tops = self.page.evaluate(
            "() => [...document.querySelectorAll('.side-nav a')].map(a => Math.round(a.getBoundingClientRect().top))")
        self.assertEqual(len(tops), 5)
        self.assertEqual(len(set(tops)), 1)


class NoOverflowTests(LayoutBase):
    VIEWS = ("tong-quan", "thiet-bi", "gui", "nhan", "luong-truyen", "tien-do")

    def check(self, label):
        for view in self.VIEWS:
            self.page.evaluate(f"location.hash = '#{view}'")
            self.page.wait_for_function(f"!document.getElementById('{view}').hidden")
            overflow = self.page.evaluate(
                "document.documentElement.scrollWidth - document.documentElement.clientWidth")
            self.assertLessEqual(overflow, 1, f"{label}: horizontal overflow on {view}")

    def test_no_overflow_light_and_dark_at_375_and_1280(self):
        for width in (375, 1280):
            self.page.set_viewport_size({"width": width, "height": 900})
            for dark in (False, True):
                switch = self.page.locator("#doi-giao-dien")
                if (switch.get_attribute("aria-checked") == "true") != dark:
                    switch.click()
                self.check(f"{width}px {'dark' if dark else 'light'}")


@unittest.skipUnless(SHOTS, "RATATOSS_UI_LAYOUT_SHOTS not set")
class EvidenceShots(LayoutBase):
    def test_capture(self):
        out = Path(SHOTS)
        out.mkdir(parents=True, exist_ok=True)
        for width, label in ((1280, "desktop"), (375, "mobile")):
            self.page.set_viewport_size({"width": width, "height": 900})
            for dark in (False, True):
                switch = self.page.locator("#doi-giao-dien")
                if (switch.get_attribute("aria-checked") == "true") != dark:
                    switch.click()
                theme = "toi" if dark else "sang"
                prefix = f"{label}-{theme}"

                def shot(name):
                    self.page.wait_for_timeout(150)
                    self.page.screenshot(path=str(out / f"{prefix}-{name}.png"), full_page=True)

                self.page.evaluate("location.hash = '#tong-quan'")
                self.page.locator("#tong-quan-cap-ghep summary").click() if not self.page.locator(
                    "#tong-quan-cap-ghep").evaluate("e => e.open") else None
                shot("tong-quan")
                self.page.locator("#tong-quan-cap-ghep summary").click()
                self.page.evaluate("location.hash = '#thiet-bi'")
                for slug, tab in (("node", "Node cục bộ"), ("bo-nho-dem", "Bộ nhớ đệm"),
                                  ("ghep", "Ghép thiết bị"), ("da-ghep", "Đã ghép")):
                    self.page.get_by_role("tab", name=tab).click()
                    shot("thiet-bi-" + slug)
                self.page.evaluate("location.hash = '#gui'")
                shot("gui-12-may")
                self.page.evaluate("location.hash = '#nhan'")
                self.page.get_by_role("button", name="Máy 02").click()
                shot("nhan-loc")
                self.page.get_by_role("button", name="Tất cả", exact=False).click()
                self.page.evaluate("location.hash = '#luong-truyen'")
                shot("luong-truyen")
                self.page.evaluate("location.hash = '#tien-do'")
                shot("tien-do")


if __name__ == "__main__":
    unittest.main()
