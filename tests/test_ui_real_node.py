"""U01/U02/U04 in real Chrome against real Node apps (not a stub).

Real: NodeServer apps with their NodeAgent and NodeStore, the in-process lab controller,
the loopback HTTP API with session and CSRF, and the shipped static UI.
Simulated: the lab's fake Croc transport, free disk space (shutil.disk_usage is patched) and
ENOSPC during assembly (store.assemble_batches is patched). No real user data is touched.
"""

import hashlib
import os
import shutil
import errno
import unittest
from unittest.mock import patch

import test_node_agent as nodes
from test_opus_browser import _launch_chrome
import test_receive_capacity as capacity
from ratatoss import store as store_module


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(os.environ.get("RATATOSS_TEST_CHROMIUM"), "RATATOSS_TEST_CHROMIUM not set")


def open_progress(page):
    """Progress is the second tab of the "Luồng truyền" sidebar entry."""
    page.get_by_role("navigation", name="Điều hướng chính").get_by_role(
        "link", name="Luồng truyền", exact=True).click()
    page.locator("#luong-truyen").get_by_role("link", name="Tiến độ", exact=True).click()


class RealNodeUiTests(capacity.SharedVolumeCapacityTests):
    # Reuse start_job/launch/offer helpers only; the inherited API tests run in their own module.
    test_shared_volume_rechecks_before_consent = None
    test_manual_assembly_retry_uses_held_inventory = None

    def page_for(self, chrome, port, view):
        page = chrome.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        self.addCleanup(lambda: self.assertEqual(errors, [], "uncaught page errors"))
        page.goto(f"http://127.0.0.1:{port}/#{view}")
        return page

    def test_space_check_consent_and_no_space_retry_through_the_dom(self):
        chrome = _launch_chrome(self)
        from playwright.sync_api import expect

        b, store, downloads, fixture, ids, job_id, offer_id = self.start_job()
        size = fixture.stat().st_size
        usage = shutil.disk_usage(self.root)
        free = {"bytes": 2 * size - 1}
        page = self.page_for(chrome, self.target_port, "nhan")
        card = page.locator(f'[data-offer-id="{offer_id}"]')

        with patch.object(shutil, "disk_usage", lambda _path: usage._replace(free=free["bytes"])):
            # One byte short on the shared volume: location shown, consent blocked.
            expect(card).to_contain_text(str(downloads), timeout=20000)
            expect(card).to_contain_text("Không đủ dung lượng")
            accept = card.get_by_role("button", name="Chấp nhận")
            expect(accept).to_be_disabled()
            self.assertEqual(self.offer(b, offer_id)["state"], "PENDING")

            # Space freed: the next poll re-enables consent without a reload.
            free["bytes"] = 2 * size
            expect(accept).to_be_enabled(timeout=10000)
            forward = card.get_by_role("checkbox", name="Cho phép chuyển tiếp trong lượt gửi này")
            expect(forward).to_be_checked()
            forward.uncheck()
            assemble = store_module.assemble_batches
            blocked = {"on": True}

            def assemble_or_fail(*args, **kwargs):
                if blocked["on"]:
                    raise OSError(errno.ENOSPC, "simulated destination exhausted")
                return assemble(*args, **kwargs)

            with patch.object(store_module, "assemble_batches", assemble_or_fail):
                with page.expect_response(lambda r: "/decision" in r.url) as decided:
                    accept.click()
                self.assertTrue(decided.value.ok)
                self.assertIs(decided.value.request.post_data_json["allow_forward"], False)
                self.routes[tuple(ids)] = nodes.LINK

                open_progress(page)
                job = page.locator(f'[data-job-id="{job_id}"]')
                retry = job.get_by_role("button", name="Thử lưu lại")
                expect(retry).to_be_visible(timeout=30000)
                receive_count = self.croc.spawns["b", "RX"]

                # Reload keeps the NO_SPACE state and the retry control (server state, not page state).
                page.reload()
                open_progress(page)
                expect(retry).to_be_visible(timeout=20000)
                expect(job.locator("input")).to_have_count(0)

                # Still full: the retry fails visibly and nothing is written.
                with page.expect_response(lambda r: r.url.endswith("/retry-delivery")) as failed:
                    retry.click()
                self.assertEqual(failed.value.status, 507)
                expect(job.get_by_role("alert")).to_be_visible()
                self.assertEqual(list(downloads.iterdir()), [])

                # Space available: a double click publishes once with the held batches.
                blocked["on"] = False
                expect(retry).to_be_enabled()
                retry.dblclick()
                nodes.wait(lambda: (downloads / fixture.name).exists(), timeout=20)

        self.assertEqual(_sha256(downloads / fixture.name), _sha256(fixture))
        # The staging folder exists only until publication commits; wait for the final listing.
        nodes.wait(lambda: sorted(p.name for p in downloads.iterdir()) == [fixture.name], timeout=10)
        self.assertEqual(self.croc.spawns["b", "RX"], receive_count, "verified batches were downloaded again")
        expect(retry).to_have_count(0, timeout=20000)
        nodes.wait(lambda: self.row("SELECT count(*) FROM receipts WHERE job_id = ? AND target_device_id = ?",
                                    (job_id, ids[1]))[0] == 1, timeout=20)
        self.assertEqual(self.row("SELECT count(*) FROM receipts WHERE job_id = ?", (job_id,))[0], 1)

    def test_source_sees_scheduler_and_targets_and_cache_panel_matches_api(self):
        chrome = _launch_chrome(self)
        from playwright.sync_api import expect

        b, store, downloads, fixture, ids, job_id, offer_id = self.start_job()
        b.post(f"/api/offers/{offer_id}/decision", {"decision": "ACCEPT", "allow_forward": False})
        self.routes[tuple(ids)] = nodes.LINK
        nodes.wait(lambda: (downloads / fixture.name).exists(), timeout=30)
        delivered = _sha256(downloads / fixture.name)

        # U04 on the source: scheduler label from the controller status, one row per target,
        # and speed/ETA text only from the API values (no invented numbers).
        source = self.page_for(chrome, self.source_port, "tien-do")
        job = source.locator(f'[data-job-id="{job_id}"]')
        expect(job).to_contain_text("Lập lịch: cố định", timeout=20000)
        target = job.locator(f'[data-device="{ids[1]}"]')
        expect(target).to_have_count(1)
        expect(target).to_contain_text("Đã xác minh", timeout=30000)
        api_job = next(j for j in self.source_browser.state()["jobs"] if j["job_id"] == job_id)
        self.assertEqual(api_job["scheduler"], "fixed")
        api_target = next(t for t in api_job["targets"] if t["device_id"] == ids[1])
        if api_target["progress"].get("speed_bps") is None:
            # No measured rate: the UI must not print a number for it.
            self.assertNotRegex(target.inner_text(), r"\d\s*(?:byte|KB|MB|GB)/giây")

        # The target never sees the source's recipient list.
        target_page = self.page_for(chrome, self.target_port, "tien-do")
        target_job = target_page.locator(f'[data-job-id="{job_id}"]')
        expect(target_job).to_contain_text("Nhận về", timeout=20000)
        expect(target_job.locator("[data-device]")).to_have_count(0)

        # U02 on the target: the panel shows the API numbers, cancel sends nothing,
        # confirm sends one empty POST and reports the bytes the API says were freed.
        posts = []
        target_page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
        target_page.get_by_role("navigation").get_by_role("link", name="Thiết bị", exact=True).click()
        target_page.get_by_role("tab", name="Bộ nhớ đệm").click()
        panel = target_page.locator("#bo-nho-dem")
        status, cache, _ = self.target_browser.request("GET", "/api/cache")
        self.assertEqual(status, 200, cache)
        number = lambda value: f"{value:,}".replace(",", ".")
        expect(panel).to_contain_text(f"{number(cache['total_bytes'])} byte", timeout=20000)
        expect(panel).to_contain_text(f"{number(cache['reclaimable_bytes'])} byte")
        clean = panel.get_by_role("button", name="Dọn bộ nhớ đệm")
        clean.click()
        dialog = target_page.locator("#xac-nhan-don-bo-nho-dem")
        expect(dialog).to_be_visible()
        expect(target_page.get_by_role("button", name="Hủy")).to_be_focused()
        target_page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        clean.click()
        target_page.get_by_role("button", name="Hủy").click()
        expect(dialog).to_be_hidden()
        self.assertEqual([u for u in posts if u.endswith("/api/cache/cleanup")], [])
        clean.click()
        with target_page.expect_response(lambda r: r.url.endswith("/api/cache/cleanup")) as cleaned:
            target_page.get_by_role("button", name="Xác nhận dọn").click()
        self.assertTrue(cleaned.value.ok)
        freed = cleaned.value.json()["freed_bytes"]
        expect(panel).to_contain_text(f"Đã giải phóng {number(freed)} byte")
        self.assertEqual([u for u in posts if u.endswith("/api/cache/cleanup")], [cleaned.value.url])
        # The delivered user file is untouched by cleanup.
        self.assertEqual(_sha256(downloads / fixture.name), delivered)

        # Narrow viewport: no horizontal page overflow on the views used above.
        target_page.set_viewport_size({"width": 375, "height": 812})
        for view in ("tong-quan", "thiet-bi", "nhan", "tien-do"):
            target_page.goto(f"http://127.0.0.1:{self.target_port}/#{view}")
            expect(target_page.locator(f"#{view}")).to_be_visible()
            overflow = target_page.evaluate(
                "document.documentElement.scrollWidth - document.documentElement.clientWidth")
            self.assertLessEqual(overflow, 1, f"horizontal overflow on {view}")

    # start_job keeps only the target browser; record both ends for the page tests.
    def launch(self, make_agent):
        server, browser = super().launch(make_agent)
        if not hasattr(self, "source_port"):
            self.source_port, self.source_browser = server.port, browser
        else:
            self.target_port, self.target_browser = server.port, browser
        return server, browser


if __name__ == "__main__":
    unittest.main()
