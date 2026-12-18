"""Cache API and cleanup safety over loopback: configuration, CSRF, paired mode, aliases, restart."""

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from ratatoss import cache_cleanup
from ratatoss.cache_cleanup import cache_retention_days, scan_cache
from ratatoss._cache_files import removal_supported
from ratatoss.manifest import build_manifest
from ratatoss.store import NodeStore
from test_cache_cleanup import CacheAgent
from test_node_agent import Browser, NodeServer


class PairedCacheAgent(CacheAgent):
    mode = "paired"

    def __init__(self, store, *nodes):
        super().__init__(store)
        self.nodes = nodes

    def agents(self):
        return self.nodes


@unittest.skipUnless(removal_supported(), "Requires identity-checked cache file removal")
class CacheApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = self.enterContext(NodeStore(self.directory / "node"))
        self.fixture = self.directory / "fixture.bin"
        self.payload = b"synthetic cache api bytes"
        self.fixture.write_bytes(self.payload)
        self.size = len(self.payload)
        self.environ = self.enterContext(patch.dict(os.environ, {"RATATOSS_CACHE_RETENTION_DAYS": "",
                                                                   "RATATOSS_CACHE_CLOSE_GRACE_SECONDS": "0"}))

    def source(self, *, close=False):
        job_id = str(uuid4())
        self.store.import_source(job_id, str(uuid4()), self.fixture, max_bytes=1024)
        if close:
            self.store.close_job(job_id)
        return job_id, self.store.jobs / job_id / "source.bin"

    def browser(self, agent=None):
        server = NodeServer(lambda: agent or CacheAgent(self.store))
        self.addCleanup(server.close)
        return Browser(server.port).open()

    def test_invalid_retention_values_disable_automatic_cleanup_and_start_safely(self):
        for value in ("-1", "abc", "1.5", " ", "1_0", "\u0663", "0x10", "9" * 40):
            with self.subTest(value=value):
                self.environ["RATATOSS_CACHE_RETENTION_DAYS"] = value
                _, closed = self.source(close=True)
                browser = self.browser()
                state = browser.request("GET", "/api/cache")[1]
                self.assertIsNone(state["retention_days"])
                self.assertTrue(closed.is_file())
        for value, expected in ((None, None), ("", None), ("0", 0), ("30", 30)):
            self.assertEqual(cache_retention_days(value), expected)
        for value in ("-1", "abc", "1.5", " ", "1_0", "\u0663"):
            with self.assertRaises(ValueError):
                cache_retention_days(value)

    def test_unset_retention_never_cleans_automatically(self):
        self.environ.pop("RATATOSS_CACHE_RETENTION_DAYS")
        _, closed = self.source(close=True)
        with self.store._db(write=True) as db:
            db.execute("UPDATE local_jobs SET created_at_ms = 1, closed_at_ms = 1")
        browser = self.browser()
        state = browser.request("GET", "/api/cache")[1]
        self.assertEqual(state, {"total_bytes": self.size, "reclaimable_bytes": self.size,
                                 "retention_days": None})
        time.sleep(0.5)
        self.assertTrue(closed.is_file())

    def test_cleanup_requires_session_cookie_matching_csrf_and_origin(self):
        _, closed = self.source(close=True)
        browser = self.browser()
        other = self.browser()
        for kwargs in ({"cookie": False}, {"csrf": False}, {"origin": False},
                       {"origin": False, "extra_headers": {"Origin": "http://evil.example"}},
                       {"csrf": False, "extra_headers": {"X-Ratatoss-CSRF": "0" * 64}}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(browser.request("POST", "/api/cache/cleanup", **kwargs)[0], 403)
        # A token from another server's session must not authorize this one.
        self.assertEqual(browser.request(
            "POST", "/api/cache/cleanup", csrf=False, extra_headers={"X-Ratatoss-CSRF": other.csrf})[0], 403)
        self.assertTrue(closed.is_file())
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})

    def test_freed_bytes_equals_bytes_actually_removed_and_matches_reclaimable(self):
        sizes = []
        paths = []
        for index in range(3):
            self.fixture.write_bytes(self.payload * (index + 1))
            _, path = self.source(close=True)
            sizes.append(path.stat().st_size)
            paths.append(path)
        _, active = self.source()
        browser = self.browser()
        state = browser.request("GET", "/api/cache")[1]
        self.assertEqual(state["reclaimable_bytes"], sum(sizes))
        self.assertEqual(state["total_bytes"], sum(sizes) + active.stat().st_size)
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": sum(sizes)})
        self.assertFalse(any(path.exists() for path in paths))
        after = browser.request("GET", "/api/cache")[1]
        self.assertEqual((after["total_bytes"], after["reclaimable_bytes"]), (active.stat().st_size, 0))

    def test_cleanup_leaves_running_worker_and_open_job_untouched(self):
        busy_job, busy = self.source(close=True)
        _, open_job = self.source()
        _, free = self.source(close=True)
        agent = CacheAgent(self.store)
        agent.workers["a"] = SimpleNamespace(job_id=busy_job)
        browser = self.browser(agent)
        state = browser.request("GET", "/api/cache")[1]
        self.assertEqual(state["reclaimable_bytes"], self.size)
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertTrue(busy.is_file())
        self.assertTrue(open_job.is_file())
        self.assertFalse(free.exists())
        agent.workers.clear()
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertFalse(busy.exists())

    def test_paired_mode_counts_workers_of_every_embedded_node(self):
        source_job, source_cache = self.source(close=True)
        target_job, target_cache = self.source(close=True)
        _, free = self.source(close=True)
        source_node = SimpleNamespace(workers={"s": SimpleNamespace(job_id=source_job)})
        target_node = SimpleNamespace(workers={"t": SimpleNamespace(job_id=target_job)})
        browser = self.browser(PairedCacheAgent(self.store, source_node, target_node))
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertTrue(source_cache.is_file())
        self.assertTrue(target_cache.is_file())
        self.assertFalse(free.exists())
        target_node.workers.clear()
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertTrue(source_cache.is_file())

    def test_user_symlink_to_cache_is_not_followed_or_removed(self):
        job_id, cache = self.source(close=True)
        link = self.directory / "delivered.bin"
        try:
            link.symlink_to(cache)
        except OSError:
            self.skipTest("The local account cannot create a symbolic link")
        # The cache is eligible; the user's link is a separate name and must remain.
        browser = self.browser()
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertFalse(cache.exists())
        self.assertTrue(link.is_symlink())
        self.assertEqual(self.fixture.read_bytes(), self.payload)

    @unittest.skipUnless(os.name == "nt", "Junctions exist on Windows only")
    def test_job_directory_junction_is_not_followed(self):
        job_id, cache = self.source(close=True)
        outside = self.directory / "outside"
        job_dir = cache.parent
        job_dir.rename(outside)
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(job_dir), str(outside)],
                                capture_output=True, text=True)
        if result.returncode != 0:
            outside.rename(job_dir)
            self.skipTest("The local account cannot create a junction")
        self.addCleanup(lambda: os.path.lexists(job_dir) and os.rmdir(job_dir))
        browser = self.browser()
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})
        self.assertEqual((outside / "source.bin").read_bytes(), self.payload)

    def test_partial_cleanup_resumes_after_restart_without_touching_the_inventory(self):
        first_job, first = self.source(close=True)
        second_job, second = self.source(close=True)
        browser = self.browser()
        from ratatoss import cache_cleanup
        remove = cache_cleanup.remove_cache_file
        calls = []

        def stop_after_first(path, info):
            if calls:
                raise KeyboardInterrupt("synthetic crash")
            calls.append(path)
            return remove(path, info)

        with patch.object(cache_cleanup, "remove_cache_file", stop_after_first):
            with self.assertRaises(KeyboardInterrupt):
                cache_cleanup.scan_cache(self.store, None, frozenset(), remove=True, grace_ms=0)
        self.assertEqual(sum(path.exists() for path in (first, second)), 1)
        root = self.store.root
        self.store.close()
        self.store = self.enterContext(NodeStore(root))
        with self.store._db() as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM local_jobs").fetchone()[0], 2)
        browser = self.browser()
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})
        self.assertFalse(first.exists() or second.exists())

    def test_received_batch_cache_is_removed_but_delivered_file_survives_restart(self):
        reserved = self.directory / "delivered" / "out.bin"
        reserved.parent.mkdir()
        job_id, assignment_id = str(uuid4()), str(uuid4())
        manifest = build_manifest(self.fixture)
        self.store.register_target(job_id, str(uuid4()), str(uuid4()), manifest, reserved,
                                   consent_request_key=str(uuid4()), allow_forward=False)
        self.store.begin_receive(job_id, 0, assignment_id).write_bytes(self.payload)
        self.store.commit_receive(assignment_id)
        self.store.publish_delivery(job_id)
        self.store.close_job(job_id)
        browser = self.browser()
        freed = browser.post("/api/cache/cleanup")["freed_bytes"]
        self.assertGreaterEqual(freed, self.size)
        self.assertEqual(reserved.read_bytes(), self.payload)
        root = self.store.root
        self.store.close()
        self.store = self.enterContext(NodeStore(root))
        browser = self.browser()
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})
        self.assertEqual(reserved.read_bytes(), self.payload)

    def delivered_target(self, *, close=True):
        """A TARGET job whose single batch is cached and whose file is published."""
        reserved = self.directory / f"delivered-{uuid4().hex}.bin"
        job_id, assignment_id = str(uuid4()), str(uuid4())
        manifest = build_manifest(self.fixture)
        self.store.register_target(job_id, str(uuid4()), str(uuid4()), manifest, reserved,
                                   consent_request_key=str(uuid4()), allow_forward=False)
        self.store.begin_receive(job_id, 0, assignment_id).write_bytes(self.payload)
        self.store.commit_receive(assignment_id)
        self.store.publish_delivery(job_id)
        if close:
            self.store.close_job(job_id)
        return job_id, reserved, self.store._batch_path(job_id, 0)

    def test_default_grace_keeps_a_just_closed_job_even_for_manual_cleanup(self):
        self.environ.pop("RATATOSS_CACHE_CLOSE_GRACE_SECONDS")
        _, closed = self.source(close=True)
        browser = self.browser()
        state = browser.request("GET", "/api/cache")[1]
        self.assertEqual((state["total_bytes"], state["reclaimable_bytes"]), (self.size, 0))
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})
        self.assertTrue(closed.is_file())
        with self.store._db(write=True) as db:
            db.execute("UPDATE local_jobs SET created_at_ms = 1, closed_at_ms = closed_at_ms - 61000")
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})

    def test_busy_is_evaluated_live_under_the_job_lock(self):
        job_id, closed = self.source(close=True)
        seen = []

        def busy(job):
            seen.append(job)
            return True

        self.assertEqual(scan_cache(self.store, None, busy, remove=True, grace_ms=0), (0, 0, 0))
        self.assertEqual(seen, [job_id])
        self.assertTrue(closed.is_file())
        self.assertEqual(scan_cache(self.store, None, lambda job: False, remove=True, grace_ms=0),
                         (self.size, self.size, self.size))

    def test_orphan_staging_of_closed_job_is_removed_and_unblocks_the_linked_batch(self):
        _, reserved, batch = self.delivered_target()
        part = batch.parent / f"tx-{uuid4().hex}.part"
        os.link(batch, part)
        rx = batch.parent / f"rx-{uuid4()}.part"
        rx.write_bytes(b"half")
        foreign = batch.parent / f"tx-{uuid4().hex}.part"
        os.link(self.fixture, foreign)  # Aliases a user file: never ours to remove.
        browser = self.browser()
        state = browser.request("GET", "/api/cache")[1]
        self.assertEqual(state["reclaimable_bytes"], self.size + 4)
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size + 4})
        self.assertFalse(part.exists() or batch.exists() or rx.exists())
        self.assertTrue(foreign.is_file())
        self.assertEqual(self.fixture.read_bytes(), self.payload)
        self.assertEqual(reserved.read_bytes(), self.payload)

    def test_receive_staging_owned_by_an_attempt_is_counted_once(self):
        job_id, assignment_id = str(uuid4()), str(uuid4())
        self.store.register_target(job_id, str(uuid4()), str(uuid4()), build_manifest(self.fixture),
                                   self.directory / "never-published.bin",
                                   consent_request_key=str(uuid4()), allow_forward=False)
        staging = self.store.begin_receive(job_id, 0, assignment_id)
        staging.write_bytes(b"half")
        self.store.close_job(job_id)
        root = self.store.root
        self.store.close()  # The transport is gone after a restart: no hold on the staging remains.
        self.store = self.enterContext(NodeStore(root))
        browser = self.browser()
        state = browser.request("GET", "/api/cache")[1]
        self.assertEqual((state["total_bytes"], state["reclaimable_bytes"]), (4, 4))
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 4})
        self.assertFalse(staging.exists())

    def test_orphan_staging_of_job_with_a_live_transfer_is_kept(self):
        job_id, _ = self.source()
        with self.store.tx_batch(job_id, 0) as staging:
            self.store.close_job(job_id)
            self.assertEqual(self.browser().post("/api/cache/cleanup"), {"freed_bytes": 0})
            self.assertTrue(staging.is_file())
        self.assertEqual(self.browser().post("/api/cache/cleanup"), {"freed_bytes": self.size})

    def test_corrupt_batch_without_storage_path_is_still_retired(self):
        job_id, _, batch = self.delivered_target()
        with self.store._db(write=True) as db:
            db.execute("UPDATE local_batches SET state = 'CORRUPT', storage_path = NULL WHERE job_id = ?", (job_id,))
        browser = self.browser()
        self.assertEqual(browser.request("GET", "/api/cache")[1]["total_bytes"], self.size)
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertFalse(batch.exists())

    def test_closed_job_with_stuck_publishing_row_is_retired(self):
        job_id, reserved, batch = self.delivered_target()
        with self.store._db(write=True) as db:
            db.execute("UPDATE delivery SET state = 'PUBLISHING', published_at_ms = NULL WHERE job_id = ?", (job_id,))
        self.assertEqual(self.browser().post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertFalse(batch.exists())
        self.assertEqual(reserved.read_bytes(), self.payload)

    def test_unidentifiable_user_files_give_503_not_zero_bytes(self):
        _, closed = self.source(close=True)
        browser = self.browser()
        with patch.object(cache_cleanup, "_user_deliveries", return_value=None):
            for method in ("GET", "POST"):
                status, body, _ = browser.request(method, "/api/cache" + ("/cleanup" if method == "POST" else ""))
                self.assertEqual((status, body["error"]["code"] if "error" in body else body),
                                 (503, "CACHE_UNAVAILABLE"))
        self.assertTrue(closed.is_file())

    def test_user_file_stat_failure_is_reported_not_swallowed(self):
        _, reserved, batch = self.delivered_target()
        real = Path.stat

        def deny(path, *args, **kwargs):
            if path == reserved:
                raise PermissionError("synthetic")
            return real(path, *args, **kwargs)

        with patch.object(Path, "stat", deny):
            with self.assertRaises(OSError):
                scan_cache(self.store, None, frozenset(), remove=True, grace_ms=0)
        self.assertTrue(batch.is_file())

    def test_malformed_retention_reports_config_error_and_keeps_grace(self):
        self.environ["RATATOSS_CACHE_RETENTION_DAYS"] = "30d"
        self.environ.pop("RATATOSS_CACHE_CLOSE_GRACE_SECONDS")
        _, closed = self.source(close=True)
        browser = self.browser()
        state = browser.request("GET", "/api/cache")[1]
        self.assertEqual(state, {"total_bytes": self.size, "reclaimable_bytes": 0, "retention_days": None,
                                 "config_error": "INVALID_RETENTION_DAYS"})
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})
        self.assertTrue(closed.is_file())

    def test_starter_mode_answers_node_not_configured(self):
        browser = self.browser_for(None)
        for method, path in (("GET", "/api/cache"), ("POST", "/api/cache/cleanup")):
            status, body, _ = browser.request(method, path)
            self.assertEqual(status, 503)
            self.assertEqual(body["error"]["code"], "NODE_NOT_CONFIGURED")

    def browser_for(self, agent):
        server = NodeServer(lambda: agent)
        self.addCleanup(server.close)
        return Browser(server.port).open()


if __name__ == "__main__":
    unittest.main()
