"""#124 browser check: the target accepts, sees the relay proposal and confirms it by DOM clicks.

Real Node apps (NodeServer) against the in-process lab controller. Transport is the lab's
fake Croc; the direct link of B is forced to fail with _NoDirectPath. No external traffic.

L01 browser check: a PATH_CONFLICT delivery is renamed from the live UI after a reload.
"""
import hashlib
import json
import os
import unittest
from collections import Counter
from pathlib import Path

import test_node_agent as nodes
from ratatoss.node_config import load_credentials
from test_node_agent import LINK, RELAY, BATCH, Browser, NodeServer, _NoDirectPath, wait


def open_progress(page):
    """Progress is the second tab of the "Luồng truyền" sidebar entry."""
    page.get_by_role("navigation", name="Điều hướng chính").get_by_role(
        "link", name="Luồng truyền", exact=True).click()
    page.locator("#luong-truyen").get_by_role("link", name="Tiến độ", exact=True).click()


class _CountingAdapter:
    """Counts send/receive invocations before delegating to the wrapped adapter."""

    def __init__(self, inner, calls, key):
        self.inner, self.calls, self.key = inner, calls, key

    async def send(self, *args, **kwargs):
        self.calls[self.key, "send"] += 1
        return await self.inner.send(*args, **kwargs)

    async def receive(self, *args, **kwargs):
        self.calls[self.key, "receive"] += 1
        return await self.inner.receive(*args, **kwargs)


def _launch_chrome(test):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        test.skipTest("Playwright not installed")
    playwright = test.enterContext(sync_playwright())
    return test.enterContext(playwright.chromium.launch(
        executable_path=os.environ.get("RATATOSS_TEST_CHROMIUM")))


class OpusRelayBrowserTests(nodes.Lab):
    pair = nodes.EndToEndTests.pair

    def test_target_confirms_relay_through_the_dom_and_state_survives_reload(self):
        chrome = _launch_chrome(self)
        from playwright.sync_api import expect

        relay_calls = Counter()

        def adapters(name, link, direct):
            if link == RELAY:
                return _CountingAdapter(self.croc.node(name), relay_calls, name)
            return direct if link == LINK else None

        a_server = NodeServer(lambda: self.agent(
            "a", adapters=lambda link: adapters("a", link, self.croc.node("a"))))
        self.addCleanup(a_server.close)
        b_server = NodeServer(lambda: self.agent(
            "b", adapters=lambda link: adapters("b", link, _NoDirectPath())))
        self.addCleanup(b_server.close)
        a, b = Browser(a_server.port).open(), Browser(b_server.port).open()
        ids, enroll_codes = {}, []
        for name, tab in (("a", a), ("b", b)):
            enroll_codes.append(self.enrollment_code())
            ids[name] = tab.post("/api/enroll", {"enrollment_code": enroll_codes[-1],
                                                 "display_name": name.upper()})["device_id"]
        self.pair((a_server, a), (b_server, b))
        wait(lambda: any(p["state"] == "ACTIVE" for p in a.state()["pairs"]))
        self.routes[ids["a"], ids["b"]] = LINK
        self.runtime.config = self.config(relay_routes={(ids["a"], ids["b"]): RELAY})

        fixture = self.source_file(BATCH + 5)
        job_id = a.post("/api/jobs", {"path": str(fixture), "target_device_ids": [ids["b"]]})["job_id"]

        def target_job():
            return next((j for j in b.state()["jobs"] if j["job_id"] == job_id), {})

        page = chrome.new_page()
        page.goto(f"http://127.0.0.1:{b_server.port}/#nhan")

        # Accept the offer by clicking, not via the API.
        accept = page.locator("#danh-sach-nhan").get_by_role("button", name="Chấp nhận")
        expect(accept).to_be_visible(timeout=20000)
        with page.expect_response(lambda r: "/decision" in r.url) as decided:
            accept.click()
        self.assertTrue(decided.value.ok)

        # The direct path fails, so only now may the relay proposal appear.
        wait(lambda: (target_job().get("relay_proposal") or {}).get("confirmed") is False, timeout=30)
        self.assertIsNone(self.row("SELECT 1 FROM relay_consents"))
        # No relay transport call on either end before the target's own confirmation.
        self.assertEqual(sum(relay_calls.values()), 0, dict(relay_calls))

        open_progress(page)
        page.get_by_role("button", name="Chuyển đường truyền").click()
        confirm = page.get_by_role("button", name="Xác nhận chuyển")
        expect(confirm).to_be_focused()
        self.assertEqual(sum(relay_calls.values()), 0, dict(relay_calls))
        with page.expect_response(lambda r: r.url.endswith("/relay")) as sent:
            confirm.click()
        self.assertTrue(sent.value.ok)

        # The consent is recorded by the controller for exactly this profile.
        wait(lambda: self.row("SELECT 1 FROM relay_consents WHERE relay_profile = ?", (RELAY,)), timeout=10)

        # Reload: confirmation is persisted state, not page-local. The relay hint only renders
        # while the proposal is open, so assert what stays true: the prompt never returns.
        page.reload()
        open_progress(page)
        expect(page.locator(f'[data-id="{job_id}"]')).to_have_count(1, timeout=20000)
        expect(page.get_by_role("button", name="Chuyển đường truyền")).to_have_count(0)

        # Final receipt: the file is verified on B and the reloaded page counts it.
        wait(lambda: target_job().get("progress", {}).get("file_verified"), timeout=30)
        wait(lambda: self.row(
            "SELECT count(*) FROM receipts WHERE job_id = ? AND target_device_id = ?",
            (job_id, ids["b"]),
        )[0] == 1, timeout=30)
        expect(page.locator("#luot-truyen-da-xac-minh")).to_have_text("1", timeout=20000)
        expect(page.get_by_role("button", name="Chuyển đường truyền")).to_have_count(0)
        delivered = self.root / "downloads-b" / fixture.name
        self.assertEqual(hashlib.sha256(delivered.read_bytes()).digest(),
                         hashlib.sha256(fixture.read_bytes()).digest())
        # The relay path was actually used after confirmation, on both ends.
        self.assertGreater(relay_calls["a", "send"], 0, dict(relay_calls))
        self.assertGreater(relay_calls["b", "receive"], 0, dict(relay_calls))
        consent = self.row("SELECT relay_profile, confirmed_at_ms FROM relay_consents")
        self.assertEqual(consent[0], RELAY)
        self.assertGreater(consent[1], 0)

        # Neither DOM, browser storage, cookies nor local API state exposes Croc codes,
        # enrollment codes or device tokens. Failure messages never echo the secret.
        exposed = page.content() + page.evaluate(
            "() => JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage),"
            " document.cookie])")
        exposed += json.dumps(a.state()) + json.dumps(b.state())
        tokens = [load_credentials(self.root / name).device_token for name in "ab"]
        self.assertTrue(all(tokens), "device token missing from credentials")
        self.assertFalse(any(token in exposed for token in tokens), "device token found in page/API")
        secrets = [*self.croc.codes, *enroll_codes]
        self.assertFalse(any(secret and secret in exposed for secret in secrets),
                         "secret material found in page")


class OpusRetryDeliveryBrowserTests(nodes.Lab):
    """L01: rename a PATH_CONFLICT delivery from the live UI after reload."""

    pair = nodes.EndToEndTests.pair

    def test_rename_after_reload_writes_new_file_and_keeps_originals(self):
        chrome = _launch_chrome(self)
        from playwright.sync_api import expect

        rx = Counter()

        def target_adapters(link):
            if link != LINK:
                return None
            return _CountingAdapter(self.croc.node("b"), rx, "b")

        a_server = NodeServer(lambda: self.agent("a"))
        self.addCleanup(a_server.close)
        b_server = NodeServer(lambda: self.agent("b", adapters=target_adapters))
        self.addCleanup(b_server.close)
        a, b = Browser(a_server.port).open(), Browser(b_server.port).open()
        ids = {}
        for name, tab in (("a", a), ("b", b)):
            ids[name] = tab.post("/api/enroll", {"enrollment_code": self.enrollment_code(),
                                                 "display_name": name.upper()})["device_id"]
        self.pair((a_server, a), (b_server, b))
        wait(lambda: any(p["state"] == "ACTIVE" for p in a.state()["pairs"]))

        # No route yet: the job stays PLANNED until both user files are in place.
        fixture = self.source_file(BATCH + 5)
        job_id = a.post("/api/jobs", {"path": str(fixture), "target_device_ids": [ids["b"]]})["job_id"]
        offer = wait(lambda: next((o for o in b.state()["offers"] if o["state"] == "PENDING"), None))
        b.post(f"/api/offers/{offer['offer_id']}/decision", {"decision": "ACCEPT", "allow_forward": False})
        store = b_server.agent.store
        self.assertEqual(store.local_job(job_id)["delivery_state"], "PLANNED")
        original = Path(store.local_job(job_id)["delivery_path"])
        original.write_bytes(b"Existing user file")
        occupied = original.with_name("occupied.bin")
        occupied.write_bytes(b"Second user file")
        self.routes[ids["a"], ids["b"]] = LINK
        wait(lambda: store.local_job(job_id)["delivery_state"] == "PATH_CONFLICT", timeout=30)
        inventory = store.local_job(job_id)["inventory"]
        received = rx["b", "receive"]
        self.assertGreater(received, 0)

        route = f"/api/jobs/{job_id}/retry-delivery"
        page = chrome.new_page()
        page.goto(f"http://127.0.0.1:{b_server.port}/")
        page.reload()
        open_progress(page)
        job = page.locator(f'[data-id="{job_id}"]')
        expect(job).to_have_count(1, timeout=20000)
        name_box = job.get_by_label("Tên tệp mới")
        save = job.get_by_role("button", name="Lưu lại")
        expect(name_box).to_be_visible(timeout=20000)
        expect(save).to_be_enabled()

        # An occupied name is refused and nothing on disk changes.
        name_box.fill(occupied.name)
        with page.expect_response(lambda r: r.url.endswith(route)) as first:
            save.click()
        self.assertEqual(first.value.request.method, "POST")
        self.assertEqual(first.value.status, 409)
        self.assertEqual(occupied.read_bytes(), b"Second user file")
        self.assertEqual(original.read_bytes(), b"Existing user file")

        # Reload again, then rename to a free name through the real controls.
        page.reload()
        open_progress(page)
        expect(name_box).to_be_visible(timeout=20000)
        alternative = original.with_name("Bản nhận mới.bin")
        name_box.fill(alternative.name)
        with page.expect_response(lambda r: r.url.endswith(route)) as second:
            save.click()
        self.assertEqual(second.value.request.method, "POST")
        self.assertTrue(second.value.ok, second.value.status)

        digest = hashlib.sha256(fixture.read_bytes()).digest()
        wait(lambda: alternative.exists() and hashlib.sha256(alternative.read_bytes()).digest() == digest,
             timeout=30)
        self.assertEqual(original.read_bytes(), b"Existing user file")
        self.assertEqual(occupied.read_bytes(), b"Second user file")
        self.assertEqual(store.local_job(job_id)["inventory"], inventory)
        self.assertEqual(rx["b", "receive"], received, "retry must reuse the preserved inventory")
        wait(lambda: self.row("SELECT count(*) FROM receipts WHERE job_id = ?", (job_id,))[0] == 1, timeout=30)

        # After reload the rename control is gone and no further write happens.
        page.reload()
        open_progress(page)
        expect(page.get_by_role("button", name="Lưu lại")).to_have_count(0, timeout=20000)
        self.assertEqual(original.read_bytes(), b"Existing user file")


if __name__ == "__main__":
    unittest.main()
