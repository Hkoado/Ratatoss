"""Cache retirement with real SQLite and synthetic files over the loopback API."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from ratatoss import cache_cleanup
from ratatoss._cache_files import removal_supported
from ratatoss.manifest import build_manifest
from ratatoss.store import NodeStore
from test_node_agent import Browser, NodeServer, wait


class CloseGraceTests(unittest.TestCase):
    def test_decimal_values_are_bounded_without_counting_leading_zeroes(self):
        default = cache_cleanup.CLOSE_GRACE_SECONDS * 1000
        cases = (
            ("oversized", "9" * 4301, default),
            ("all zeroes", "0" * 4301, 0),
            ("padded upper bound", "0" * 4301 + "86400", 86_400_000),
            ("above upper bound", "86401", default),
            ("non-ASCII digits", "１２", default),
        )
        for name, value, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(cache_cleanup.close_grace_ms(value), expected)


class CacheAgent:
    def __init__(self, store):
        self.store = store
        self.workers = {}

    async def start(self):
        pass

    async def stop(self):
        pass


@unittest.skipUnless(removal_supported(), "Requires identity-checked cache file removal")
class CacheTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = self.enterContext(NodeStore(self.directory / "node"))
        self.fixture = self.directory / "fixture.bin"
        self.payload = b"synthetic cache bytes"
        self.fixture.write_bytes(self.payload)
        self.size = len(self.payload)
        self.enterContext(patch.dict(os.environ, {"RATATOSS_CACHE_RETENTION_DAYS": "",
                                                          "RATATOSS_CACHE_CLOSE_GRACE_SECONDS": "0"}))

    def source(self, *, close=False):
        job_id = str(uuid4())
        self.store.import_source(job_id, str(uuid4()), self.fixture, max_bytes=1024)
        if close:
            self.store.close_job(job_id)
        return job_id, self.store.jobs / job_id / "source.bin"

    def browser(self):
        server = NodeServer(lambda: CacheAgent(self.store))
        self.addCleanup(server.close)
        return Browser(server.port).open()

    def test_oversized_grace_configuration_keeps_cache_api_available(self):
        _, closed = self.source(close=True)
        with patch.dict(os.environ, {"RATATOSS_CACHE_CLOSE_GRACE_SECONDS": "9" * 4301}):
            browser = self.browser()
        status, state, _ = browser.request("GET", "/api/cache")
        self.assertEqual(status, 200)
        self.assertEqual((state["total_bytes"], state["reclaimable_bytes"]), (self.size, 0))
        self.assertTrue(closed.is_file())

    def test_loopback_guard_bodyless_cleanup_and_idempotency(self):
        _, active = self.source()
        _, closed = self.source(close=True)
        browser = self.browser()
        state = browser.request("GET", "/api/cache")[1]
        self.assertEqual(state, {"total_bytes": self.size * 2, "reclaimable_bytes": self.size,
                                 "retention_days": None})
        self.assertEqual(browser.request("POST", "/api/cache/cleanup", csrf=False)[0], 403)
        self.assertEqual(browser.request("POST", "/api/cache/cleanup", origin=False)[0], 403)
        self.assertEqual(browser.request("GET", "/api/cache", extra_headers={"Host": "localhost"})[0], 403)
        self.assertEqual(browser.request("POST", "/api/cache/cleanup", {})[0], 400)
        self.assertTrue(closed.is_file())
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})
        self.assertTrue(active.is_file())
        self.assertFalse(closed.exists())

    def test_held_reference_and_pending_events_block_cleanup(self):
        held_job, held = self.source()
        waiting_job, waiting = self.source(close=True)
        browser = self.browser()
        with self.store.tx_batch(held_job, 0) as staging:
            self.store.close_job(held_job)
            with self.store._db(write=True) as db:
                self.store._snapshot(db, waiting_job)
            self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})
            self.assertTrue(staging.is_file())
            self.assertTrue(held.is_file())
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertTrue(waiting.is_file())

    def test_published_destination_and_hardlinks_are_preserved(self):
        _, reserved = self.source(close=True)
        _, linked = self.source(close=True)
        _, disposable = self.source(close=True)
        alias = self.directory / "alias.bin"
        os.link(linked, alias)
        reserved.unlink()
        job_id, assignment_id = str(uuid4()), str(uuid4())
        manifest = build_manifest(self.fixture)
        self.store.register_target(job_id, str(uuid4()), str(uuid4()), manifest, reserved,
                                   consent_request_key=str(uuid4()), allow_forward=False)
        self.store.begin_receive(job_id, 0, assignment_id).write_bytes(self.payload)
        self.store.commit_receive(assignment_id)
        self.store.publish_delivery(job_id)
        self.store.close_job(job_id)
        result = self.browser().post("/api/cache/cleanup")
        self.assertEqual(result, {"freed_bytes": self.size * 2})
        self.assertEqual(reserved.read_bytes(), self.payload)
        self.assertEqual(alias.read_bytes(), self.payload)
        self.assertEqual(linked.read_bytes(), self.payload)
        self.assertFalse(disposable.exists())

    def test_failed_unlink_is_retryable_after_restart(self):
        _, locked = self.source(close=True)
        _, removable = self.source(close=True)
        browser = self.browser()
        remove = cache_cleanup.remove_cache_file

        def deny_one(path, info):
            if path == locked:
                raise PermissionError("synthetic file lock")
            return remove(path, info)

        with patch.object(cache_cleanup, "remove_cache_file", deny_one):
            self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertFalse(removable.exists())
        self.assertTrue(locked.is_file())
        root = self.store.root
        self.store.close()
        self.store = self.enterContext(NodeStore(root))
        browser = self.browser()
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})

    @unittest.skipUnless(os.name == "nt", "Windows refuses to delete a file another handle holds without delete sharing")
    def test_file_held_open_on_windows_is_kept_then_retired_after_release(self):
        _, held = self.source(close=True)
        browser = self.browser()
        with open(held, "rb") as handle:
            self.assertEqual(handle.read(), self.payload)
            self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})
            self.assertEqual(held.read_bytes(), self.payload)
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})

    def test_pending_l02_publication_and_cancellation_journal_are_retained(self):
        active_id, active = self.source()
        closed_id, closed = self.source(close=True)
        _, eligible = self.source(close=True)
        journals = self.store.root / "controller-publications"
        journals.mkdir()
        publishing = journals / f"{active_id}.json"
        canceling = journals / f"{closed_id}.json"
        publishing.write_text(f'{{"target_device_ids":["{uuid4()}"]}}', encoding="utf-8")
        canceling.write_text('{"cancel":true}', encoding="utf-8")
        browser = self.browser()
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": self.size})
        for path in (active, closed, publishing, canceling):
            self.assertTrue(path.is_file())
        self.assertFalse(eligible.exists())

    def test_symlink_at_cache_path_is_left_untouched(self):
        _, cache = self.source(close=True)
        cache.unlink()
        try:
            cache.symlink_to(self.fixture)
        except OSError:
            self.skipTest("The local account cannot create a symbolic link")
        self.assertEqual(self.browser().post("/api/cache/cleanup"), {"freed_bytes": 0})
        self.assertTrue(cache.is_symlink())
        self.assertEqual(self.fixture.read_bytes(), self.payload)

    def test_identity_swap_between_scan_and_remove_does_not_delete_replacement(self):
        _, cache = self.source(close=True)
        original_cache = self.directory / "original-cache.bin"
        remove = cache_cleanup.remove_cache_file

        def swap_and_remove(path, info):
            path.rename(original_cache)
            self.fixture.rename(path)
            return remove(path, info)

        with patch.object(cache_cleanup, "remove_cache_file", swap_and_remove):
            self.assertEqual(self.browser().post("/api/cache/cleanup"), {"freed_bytes": 0})
        self.assertEqual(cache.read_bytes(), self.payload)
        self.assertEqual(original_cache.read_bytes(), self.payload)

    def test_configured_retention_enables_automatic_cleanup_for_old_jobs(self):
        os.environ["RATATOSS_CACHE_RETENTION_DAYS"] = "2"
        old_job, old = self.source(close=True)
        _, recent = self.source(close=True)
        with self.store._db(write=True) as db:
            db.execute("UPDATE local_jobs SET created_at_ms = 1, closed_at_ms = 1 WHERE job_id = ?", (old_job,))
        browser = self.browser()
        wait(lambda: not old.exists(), timeout=4)
        state = browser.request("GET", "/api/cache")[1]
        self.assertEqual(state, {"total_bytes": self.size, "reclaimable_bytes": 0, "retention_days": 2})
        self.assertEqual(browser.post("/api/cache/cleanup"), {"freed_bytes": 0})
        self.assertTrue(recent.is_file())
