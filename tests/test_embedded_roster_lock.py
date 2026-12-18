"""Exercise conflicting roster file access with a real Windows read handle."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from ratatoss.database import initialize_database
from ratatoss.embedded_controller import EmbeddedRuntime, profiles_for
from ratatoss.job_roster import CredentialPackage, Roster
from ratatoss.manifest import build_manifest
from test_node_agent import BUDGET
from test_pairing import Fixture, wait_for


class EmbeddedRosterLockTests(Fixture):
    def setUp(self):
        super().setUp()
        self.exchange()
        self.decide(self.b, "CONFIRM")
        self.decide(self.a, "CONFIRM")
        wait_for(lambda: self.b.state()["pairs"])
        self.runtime = EmbeddedRuntime(self.a.data_dir, self.a, lambda: "Source", profiles_for({"direct": BUDGET}))
        initialize_database(self.runtime.database, "controller")
        self.target_id = self.b.identity.device_id
        self.pair_headers = ["Bearer " + self.b.credentials.bearer(self.a.identity.device_id)]
        fixture = self.root / "source.bin"
        fixture.write_bytes(b"synthetic roster lock fixture")
        with self.runtime.transaction() as registry:
            self.runtime.sync_pairs(registry)
            job = registry.create_job(self.a.identity.device_id, build_manifest(fixture), [self.target_id],
                                      self.runtime.active_pair_id)
            self.job_id = job["job_id"]
            registry.offer_decision(self.target_id, job["offers"][0]["offer_id"], {
                "decision": "ACCEPT", "manifest_sha256": job["manifest_sha256"], "allow_forward": False,
            })
            self.runtime.authority(registry, self.job_id)

    def overlap(self, write, read):
        """Park the writer before replace and advance when the reader opens or queues."""
        path = self.runtime.authority_path(self.job_id)
        actual_lock = self.runtime._authority_lock
        actual_replace = os.replace
        actual_read = Path.read_text
        replacing = threading.Event()
        reader_ready = threading.Event()
        reader_open = threading.Event()
        replaced = threading.Event()
        reader_thread = None

        class ObservedLock:
            def __enter__(self):
                if not actual_lock.acquire(blocking=False):
                    if threading.get_ident() == reader_thread:
                        reader_ready.set()
                    actual_lock.acquire()

            def __exit__(self, *_):
                actual_lock.release()

        def read_text(candidate, *args, **kwargs):
            if candidate != path or threading.get_ident() != reader_thread:
                return actual_read(candidate, *args, **kwargs)
            with candidate.open("r", **kwargs) as stream:
                reader_open.set()
                reader_ready.set()
                self.assertTrue(replaced.wait(5), "writer did not attempt atomic replacement")
                return stream.read()

        def replace(source, target):
            if target != path:
                return actual_replace(source, target)
            replacing.set()
            try:
                self.assertTrue(reader_ready.wait(5), "reader did not open the file or queue for the lock")
                actual_replace(source, target)
                self.assertFalse(reader_open.is_set(), "replacement overlapped a roster read")
            finally:
                replaced.set()

        def read_roster():
            nonlocal reader_thread
            reader_thread = threading.get_ident()
            return read()

        with (patch.object(self.runtime, "_authority_lock", ObservedLock()),
              patch.object(Path, "read_text", read_text), patch.object(os, "replace", replace),
              ThreadPoolExecutor(max_workers=2) as pool):
            publication = pool.submit(write)
            self.assertTrue(replacing.wait(5), "writer did not reach atomic replacement")
            reader = pool.submit(read_roster)
            return publication.result(timeout=5), reader.result(timeout=5)

    def issue_credentials(self):
        with self.runtime.transaction() as registry:
            return self.runtime.get_package(registry, self.job_id, self.pair_headers)

    def test_credentials_replace_excludes_allowlist_reader(self):
        document, dial_keys = self.overlap(self.issue_credentials, self.runtime.dial_keys)
        package = CredentialPackage.parse(document)
        self.assertIn(package.member.dial_public_key, dial_keys)
        with self.runtime.transaction() as registry:
            stored = self.runtime.authority(registry, self.job_id)
        self.assertTrue(stored["pending"][self.target_id] == document)

    def test_roster_ack_replace_excludes_receipt_fallback_reader(self):
        package = CredentialPackage.parse(self.issue_credentials())

        def acknowledge():
            with self.runtime.transaction() as registry:
                return self.runtime.acknowledge_package(registry, self.job_id, ["Bearer " + package.token])

        def read_receipt_member():
            return self.runtime._receipt_member(self.job_id, self.target_id)

        _, member = self.overlap(acknowledge, read_receipt_member)
        self.assertIsNotNone(member)
        self.assertTrue(member["token_sha256"] == package.member.token_sha256)
        with self.runtime.transaction() as registry:
            roster = Roster.parse(self.runtime.authority(registry, self.job_id)["published"])
        self.assertIn(self.target_id, {member.device_id for member in roster.members})

    def test_unrelated_replace_failure_preserves_previous_authority(self):
        path = self.runtime.authority_path(self.job_id)
        original = path.read_bytes()
        with patch.object(os, "replace", side_effect=PermissionError("synthetic write failure")):
            with self.assertRaisesRegex(PermissionError, "synthetic write failure"):
                self.issue_credentials()
        self.assertTrue(path.read_bytes() == original)
        self.assertEqual(list(path.parent.glob(".writing-*")), [])
