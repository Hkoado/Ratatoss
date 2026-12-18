"""Issue #155 regressions for loopback job state and progress rendering."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from ratatoss.agent import NodeAgent, WAITING_SOURCE_AFTER_S
from ratatoss.manifest import build_manifest
from ratatoss.paired_node import PairedNode
from ratatoss.store import NodeStore
from test_node_agent import Browser, NodeServer


class StateTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve()
        self.store = self.enterContext(NodeStore(self.root / "store"))
        self.source_id = str(uuid4())
        self.target_id = str(uuid4())
        self.fixture = self.root / "sample.bin"
        self.fixture.write_bytes(b"synthetic progress")
        self.manifest = build_manifest(self.fixture)

    def agent(self, **options):
        return NodeAgent(self.store, None, adapters=lambda _: None, budgets={},
                         max_source_bytes=1024, load_saved_credentials=False, **options)

    def paired(self):
        pairing = SimpleNamespace(
            identity=SimpleNamespace(device_id=self.source_id, identity_code="synthetic"),
            state=lambda: {"pairs": []},
        )
        with patch.object(PairedNode, "display_name", return_value="Synthetic node"):
            node = PairedNode(self.store, pairing, {}, lambda _: None)
        node.display_name = lambda: "Synthetic node"
        return node

    def browser(self, agent):
        server = NodeServer(lambda: agent)
        self.addCleanup(server.close)
        return Browser(server.port).open()

    def seed_jobs(self, count, *, target=False, closed=False, created_at=0):
        """Seed a backlog without performing a transfer for each SQLite row."""
        manifest = self.manifest.canonical_bytes()
        digest = bytes.fromhex(self.manifest.manifest_sha256())
        jobs = [(str(uuid4()), str(uuid4()) if target else None) for _ in range(count)]
        with self.store._db(write=True) as db:
            db.executemany(
                """INSERT INTO local_jobs (
                       job_id, offer_id, role, source_device_id, manifest_canonical, manifest_sha256,
                       private_job_path, source_snapshot_path, consent, consent_request_key,
                       created_at_ms, closed_at_ms
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    (job_id, offer_id, "TARGET" if target else "SOURCE", self.source_id, manifest, digest,
                     str(self.store.jobs / job_id), None if target else str(self.fixture),
                     "ACCEPT" if target else None, str(uuid4()) if target else None,
                     created_at + index, created_at + count if closed else None)
                    for index, (job_id, offer_id) in enumerate(jobs)
                ),
            )
        return jobs

    def test_node_open_round_keeps_the_oldest_open_job(self):
        jobs = self.seed_jobs(205)
        self.seed_jobs(55, closed=True, created_at=300)
        agent = self.agent()
        expected = [job_id for job_id, _ in reversed(jobs)]
        self.assertEqual([job["job_id"] for job in agent._open_jobs()], expected)

    def test_http_snapshot_retains_all_open_jobs_and_existing_history_budget(self):
        jobs = self.seed_jobs(205)
        closed = self.seed_jobs(55, closed=True, created_at=300)
        agent = self.agent()
        agent.statuses.update((job_id, {"state": "CANCELED"}) for job_id, _ in closed)
        browser = self.browser(agent)
        self.assertEqual([job["job_id"] for job in browser.state()["jobs"]],
                         [job_id for job_id, _ in reversed(jobs)])
        with self.store._db(write=True) as db:
            db.executemany("UPDATE local_jobs SET closed_at_ms = 600 WHERE job_id = ?",
                           [(job_id,) for job_id, _ in jobs[:-2]])
        self.assertEqual([job["job_id"] for job in browser.state()["jobs"]],
                         [job_id for job_id, _ in [*reversed(jobs[-2:]), *reversed(closed[-48:])]])

    def test_http_relay_and_withdraw_find_an_old_local_offer(self):
        [(job_id, offer_id)] = self.seed_jobs(1, target=True)
        self.seed_jobs(205, created_at=1)
        agent = self.agent()
        agent.statuses[job_id] = {"target": {"relay_proposal": {"relay_profile": "relay"}}}
        agent._action = AsyncMock(return_value={"state": "OK"})
        browser = self.browser(agent)
        with self.subTest(action="relay"):
            self.assertEqual(browser.post(f"/api/offers/{offer_id}/relay", {"relay_profile": "relay"}),
                             {"state": "OK"})
        with self.subTest(action="withdraw"):
            browser.post(f"/api/offers/{offer_id}/withdraw")
            self.assertEqual(self.store.local_job(job_id)["consent"], "WITHDRAW")

    def test_paired_tick_routes_old_targets_and_sources(self):
        [(source_job, _)] = self.seed_jobs(1)
        targets = self.seed_jobs(205, target=True, created_at=1)
        node = self.paired()
        node._ensure_controller = AsyncMock()
        node._run_target = AsyncMock()
        node._refresh_link_keys = AsyncMock()
        asyncio.run(node.tick())
        node._ensure_controller.assert_awaited_once()
        self.assertEqual([call.args[0]["job_id"] for call in node._run_target.await_args_list],
                         [job_id for job_id, _ in reversed(targets)])
        self.assertEqual([job["job_id"] for job in node.source._open_jobs()], [source_job])

    def test_paired_state_and_relay_reach_an_old_job(self):
        [(job_id, offer_id)] = self.seed_jobs(1, target=True)
        self.seed_jobs(205, created_at=1)
        node = self.paired()
        target = node.target(self.source_id, job_id)
        target.statuses[job_id] = {"target": {"relay_proposal": {"relay_profile": "relay"}}}
        target._action = AsyncMock(return_value={"state": "OK"})
        node.start = AsyncMock()
        node.stop = AsyncMock()
        browser = self.browser(node)
        with self.subTest(entry="snapshot"):
            self.assertIn(job_id, [job["job_id"] for job in browser.state()["jobs"]])
        with self.subTest(entry="relay"):
            self.assertEqual(browser.post(f"/api/offers/{offer_id}/relay", {"relay_profile": "relay"}),
                             {"state": "OK"})

    def test_http_eta_is_unknown_while_waiting_and_zero_on_verified_completion(self):
        [(job_id, _)] = self.seed_jobs(1)
        [(waiting_job, _)] = self.seed_jobs(1, target=True, created_at=1)
        now = [0.0]
        agent = self.agent(clock=lambda: now[0])
        agent.online = True
        target = {"device_id": self.target_id, "state": "ACCEPTED", "verified_bytes": 0}
        agent.statuses[job_id] = {"state": "OPEN", "targets": [target]}
        browser = self.browser(agent)

        def progress_for(lookup):
            return next(job for job in browser.state()["jobs"] if job["job_id"] == lookup)

        self.assertIsNone(progress_for(job_id)["progress"]["eta_seconds"])
        now[0] = WAITING_SOURCE_AFTER_S
        waiting = progress_for(waiting_job)["progress"]
        self.assertEqual(waiting["connection"], "waiting_source")
        self.assertIsNone(waiting["eta_seconds"])
        target["verified_bytes"] = 1
        self.assertGreater(progress_for(job_id)["targets"][0]["progress"]["eta_seconds"], 0)
        target["verified_bytes"] = self.manifest.size
        self.assertIsNone(progress_for(job_id)["targets"][0]["progress"]["eta_seconds"])
        target.update(receipt=True, state="VERIFIED")
        sent = progress_for(job_id)
        self.assertEqual(sent["targets"][0]["progress"]["eta_seconds"], 0)
        self.assertEqual(sent["progress"]["eta_seconds"], 0)
        self.assertIsNone(sent["progress"]["eta"])

    @unittest.skipUnless(os.environ.get("RATATOSS_TEST_CHROMIUM"), "RATATOSS_TEST_CHROMIUM not set")
    def test_renderer_does_not_show_zero_for_an_unverified_transfer(self):
        from playwright.sync_api import sync_playwright

        browser = self.browser(self.agent())
        playwright = self.enterContext(sync_playwright())
        chromium = playwright.chromium.launch(executable_path=os.environ["RATATOSS_TEST_CHROMIUM"])
        self.addCleanup(chromium.close)
        page = chromium.new_page()
        page.goto(f"http://127.0.0.1:{browser.port}/api/health")
        page.add_script_tag(url=f"http://127.0.0.1:{browser.port}/transfer-ui.js")
        for seconds, legacy, expected in (
            (0, None, "chưa xác định"),
            (None, 0, "chưa xác định"),
            (None, None, "chưa xác định"),
            (0.01, None, "1 giây"),
            (None, 2000, "2 giây"),
            (None, "estimating", "Đang ước tính"),
        ):
            with self.subTest(seconds=seconds, legacy=legacy):
                rendered = page.evaluate("""([seconds, eta]) => {
                    const root = document.createElement("div");
                    window.RatatossTransferUI.renderProgress(root, {
                        outcome: "open", file_verified: false, activity: [], connection: "waiting_source",
                        verified_bytes: 0, total_bytes: 100, speed_bps: null, eta_seconds: seconds, eta,
                    });
                    return root.textContent;
                }""", [seconds, legacy])
                self.assertIn(expected, rendered)
                self.assertNotIn("0 giây", rendered)
