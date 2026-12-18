"""QA acceptance tests for R1.3 L01/L03: delivery conflicts and ENOSPC on assembly.

Real NodeStore on disk and a real NodeAgent with synthetic files. No Croc, no
controller traffic (``_maybe_publish`` only touches the local store).

Expected behaviour:
* L01: the planned path is taken by another file after consent. The existing
  file is never overwritten and the received batches stay in the inventory. No
  automatic renaming: docs/ux.md requires the user to choose another name, so
  delivery moves only through ``publish_delivery(destination=...)``.
* L03: ENOSPC while assembling (immediate or after a partial write). The agent
  records ``NO_SPACE`` in ``job_errors``, keeps the verified inventory, leaves
  no partial output and no early receipt, a later retry succeeds, and the error
  clears.
"""

import asyncio
import errno
import hashlib
import os
import shutil
import sqlite3
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from ratatoss import store as store_module
from ratatoss.agent import AgentError, NodeAgent
from ratatoss.controller_client import ControllerClient
from ratatoss.manifest import build_manifest
from ratatoss.store import NodeStore, StoreError

PAYLOAD = b"abcdefghij"
PIECE, BATCH = 3, 6


def enospc(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


def partial_enospc(manifest, batches, stage, *_args, **_kwargs):
    """Write part of the assembled file, then run out of space."""
    with (Path(stage) / "ratatoss-assemble-partial.tmp").open("wb") as stream:
        stream.write(PAYLOAD[:4])
    raise OSError(errno.ENOSPC, "No space left on device")


class RestartedDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_space_survives_restart_and_only_one_retry_assembles(self):
        root = Path(__file__).resolve().parent / f".tmp-delivery-restart-{uuid4().hex}"
        root.mkdir()
        self.addCleanup(shutil.rmtree, root)
        source = root / "source.bin"
        source.write_bytes(PAYLOAD)
        job_id = str(uuid4())
        jobs = root / "jobs"
        (jobs / job_id).mkdir(parents=True)
        output = root / "download.bin"
        job = {
            "job_id": job_id, "closed": False, "role": "TARGET", "consent": "ACCEPT",
            "inventory": (0, 1), "manifest": build_manifest(source, piece_size=PIECE, batch_size=BATCH),
            "delivery_state": "PLANNED", "delivery_path": str(output), "verified_bytes": len(PAYLOAD),
            "offer_id": str(uuid4()), "allow_forward": False,
        }

        def agent(store):
            return NodeAgent(store, None, adapters=lambda _: None, budgets={}, max_source_bytes=len(PAYLOAD),
                             load_saved_credentials=False)

        store = Mock(root=root, jobs=jobs)
        store.local_job.side_effect = lambda _: job.copy()
        store.publish_delivery.side_effect = enospc
        first = agent(store)
        await first._maybe_publish(job_id)
        self.assertEqual(first._job_view(job)["error"], "NO_SPACE")

        restarted_store = Mock(root=root, jobs=jobs)
        restarted_store.local_job.side_effect = store.local_job.side_effect
        restarted = agent(restarted_store)
        view = restarted._job_view(job)
        self.assertEqual(view["error"], "NO_SPACE")
        self.assertTrue(view["can_retry_delivery"])
        await restarted._maybe_publish(job_id, automatic=True)
        restarted_store.publish_delivery.assert_not_called()

        entered, release = threading.Event(), threading.Event()

        def publish_once(_job_id, *, destination):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Retry was not released")
            job["delivery_state"] = "PUBLISHED"
            return output

        restarted_store.publish_delivery.side_effect = publish_once
        request = asyncio.create_task(restarted.retry_delivery(job_id, ""))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            with self.assertRaises(AgentError) as conflict:
                await restarted.retry_delivery(job_id, "")
            self.assertEqual((conflict.exception.status, conflict.exception.code), (409, "STATE_CONFLICT"))
        finally:
            release.set()
            result = await request
        self.assertEqual(result["location"], str(output))
        restarted_store.publish_delivery.assert_called_once_with(job_id, destination=None)
        complete = agent(restarted_store)._job_view(job)
        self.assertIsNone(complete["error"])
        self.assertFalse(complete["can_retry_delivery"])


class NoSpaceBackoffTests(unittest.IsolatedAsyncioTestCase):
    """After NO_SPACE the agent must measure free space before reassembling the whole file."""

    def setUp(self):
        self.root = Path(__file__).resolve().parent / f".tmp-delivery-backoff-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        source = self.root / "source.bin"
        source.write_bytes(PAYLOAD)
        self.job_id = str(uuid4())
        self.jobs = self.root / "jobs"
        (self.jobs / self.job_id).mkdir(parents=True)
        self.output = self.root / "download.bin"
        self.job = {
            "job_id": self.job_id, "closed": False, "role": "TARGET", "consent": "ACCEPT",
            "inventory": (0, 1), "manifest": build_manifest(source, piece_size=PIECE, batch_size=BATCH),
            "delivery_state": "PLANNED", "delivery_path": str(self.output), "verified_bytes": len(PAYLOAD),
            "offer_id": str(uuid4()), "allow_forward": False,
        }
        self.store = Mock(root=self.root, jobs=self.jobs)
        self.store.local_job.side_effect = lambda _: self.job.copy()
        self.now = [0.0]
        self.agent = NodeAgent(self.store, None, adapters=lambda _: None, budgets={}, max_source_bytes=len(PAYLOAD),
                               load_saved_credentials=False, clock=lambda: self.now[0])
        self.free = [0]
        patcher = patch("ratatoss.agent.free_space", lambda _path: self.free[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    async def fail_once(self):
        self.store.publish_delivery.side_effect = enospc
        await self.agent._maybe_publish(self.job_id)
        self.assertEqual(self.store.publish_delivery.call_count, 1)
        self.assertEqual(self.agent._job_view(self.job)["error"], "NO_SPACE")

    def succeed(self):
        def publish(_job_id, *, destination):
            self.job["delivery_state"] = "PUBLISHED"
            return self.output
        self.store.publish_delivery.side_effect = publish

    async def test_automatic_retry_never_assembles_while_free_space_is_short(self):
        await self.fail_once()
        for second in range(1, 601):
            self.now[0] = float(second)
            await self.agent._maybe_publish(self.job_id, automatic=True)
        self.assertEqual(self.store.publish_delivery.call_count, 1)
        self.assertEqual(self.agent._delivery_backoff[self.job_id], 300.0)
        self.assertFalse(self.output.exists())
        self.free[0] = len(PAYLOAD)
        self.succeed()
        self.now[0] += 301
        await self.agent._maybe_publish(self.job_id, automatic=True)
        self.assertEqual(self.store.publish_delivery.call_count, 2)
        self.assertIsNone(self.agent._job_view(self.job)["error"])
        self.assertFalse((self.jobs / self.job_id / "delivery-no-space").exists())

    async def test_unmeasurable_free_space_blocks_automatic_retry(self):
        await self.fail_once()
        self.free[0] = None
        for second in (10, 20, 400, 800):
            self.now[0] = float(second)
            await self.agent._maybe_publish(self.job_id, automatic=True)
        self.assertEqual(self.store.publish_delivery.call_count, 1)

    async def test_manual_retry_with_short_space_returns_507_and_writes_nothing(self):
        await self.fail_once()
        before = sorted(path.name for path in (self.jobs / self.job_id).iterdir())
        self.free[0] = len(PAYLOAD) - 1
        with self.assertRaises(AgentError) as refused:
            await self.agent.retry_delivery(self.job_id, "")
        self.assertEqual((refused.exception.status, refused.exception.code), (507, "NO_SPACE"))
        self.assertEqual(self.store.publish_delivery.call_count, 1)
        self.assertEqual(sorted(path.name for path in (self.jobs / self.job_id).iterdir()), before)
        self.assertEqual(self.agent._job_view(self.job)["error"], "NO_SPACE")
        self.free[0] = len(PAYLOAD)
        self.succeed()
        result = await self.agent.retry_delivery(self.job_id, "")
        self.assertEqual(result["location"], str(self.output))
        self.assertEqual(self.store.publish_delivery.call_count, 2)

    async def test_publishing_recovery_is_not_blocked_by_the_full_file_size(self):
        # Review Astra: the file was published but SQLite ran out of space while committing the
        # receipt. Recovery only finishes that commit, so it must not wait for room for a second copy.
        self.store.publish_delivery.side_effect = sqlite3.OperationalError("database or disk is full")
        await self.agent._maybe_publish(self.job_id)
        self.assertEqual(self.agent._job_view(self.job)["error"], "NO_SPACE")
        self.job["delivery_state"] = "PUBLISHING"
        self.output.write_bytes(PAYLOAD)  # Published before the receipt commit failed.
        self.free[0] = 1
        self.succeed()
        self.now[0] = 1000.0
        await self.agent._maybe_publish(self.job_id, automatic=True)
        self.assertEqual(self.store.publish_delivery.call_count, 2)
        self.assertIsNone(self.agent._job_view(self.job)["error"])

    async def test_manual_publishing_recovery_is_not_blocked_by_the_full_file_size(self):
        self.store.publish_delivery.side_effect = sqlite3.OperationalError("database or disk is full")
        await self.agent._maybe_publish(self.job_id)
        self.job["delivery_state"] = "PUBLISHING"
        self.output.write_bytes(PAYLOAD)  # Published before the receipt commit failed.
        self.free[0] = 1
        self.succeed()
        result = await self.agent.retry_delivery(self.job_id, "")
        self.assertEqual(result["location"], str(self.output))
        self.assertEqual(self.store.publish_delivery.call_count, 2)

    async def test_no_space_marker_never_truncates_a_linked_file(self):
        # Review Astra: recording NO_SPACE must not write through an existing link at the marker path.
        victim = self.root / "user-file.txt"
        victim.write_bytes(b"keep me")
        os.link(victim, self.jobs / self.job_id / "delivery-no-space")
        await self.fail_once()
        self.assertEqual(victim.read_bytes(), b"keep me")

    async def test_sqlite_disk_full_while_publishing_is_no_space(self):
        self.store.publish_delivery.side_effect = sqlite3.OperationalError("database or disk is full")
        await self.agent._maybe_publish(self.job_id)
        self.assertEqual(self.agent._job_view(self.job)["error"], "NO_SPACE")
        self.store.publish_delivery.side_effect = sqlite3.OperationalError("database is locked")
        self.now[0] = 1000.0
        with self.assertRaises(sqlite3.OperationalError):
            await self.agent._assemble_delivery(self.job_id)


class DeliveryLab(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent / f".tmp-sonnet-delivery-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.source = self.root / "sample.bin"
        self.source.write_bytes(PAYLOAD)
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        self.output = self.downloads / "sample.bin"
        self.manifest = build_manifest(self.source, piece_size=PIECE, batch_size=BATCH)
        self.job_id, self.offer_id = str(uuid4()), str(uuid4())
        self.store = NodeStore(self.root / "node")
        self.addCleanup(self.store.close)
        self.agent = NodeAgent(
            self.store, ControllerClient("http://127.0.0.1:9", allow_http=True),
            adapters=lambda link: None, budgets={}, max_source_bytes=1 << 20,
            download_dir=self.downloads, piece_size=PIECE, batch_size=BATCH,
            load_saved_credentials=False,
        )

    def accept_and_receive_all(self):
        self.store.register_target(
            self.job_id, str(uuid4()), self.offer_id, self.manifest, self.output,
            consent_request_key=str(uuid4()), allow_forward=False,
        )
        for batch_id, payload in enumerate((PAYLOAD[:BATCH], PAYLOAD[BATCH:])):
            assignment = str(uuid4())
            self.store.begin_receive(self.job_id, batch_id, assignment).write_bytes(payload)
            self.store.commit_receive(assignment)
        self.assertEqual(self.store.inventory(self.job_id), (0, 1))

    def publish(self):
        asyncio.run(self.agent._maybe_publish(self.job_id))

    def job(self):
        return self.store.local_job(self.job_id)

    def delivered_files(self):
        return sorted(path.name for path in self.downloads.iterdir())

    def receipts(self):
        return [e for e in self.store.pending_events(self.job_id) if e["event_kind"] == "RECEIPT"]


class SameNameConflictTests(DeliveryLab):
    def test_store_refuses_to_overwrite_and_keeps_inventory(self):
        self.accept_and_receive_all()
        self.output.write_bytes(b"user data")
        with self.assertRaisesRegex(StoreError, "^PATH_CONFLICT$"):
            self.store.publish_delivery(self.job_id)
        self.assertEqual(self.output.read_bytes(), b"user data")
        self.assertEqual(self.store.inventory(self.job_id), (0, 1))
        self.assertEqual(self.receipts(), [])

    def test_agent_does_not_rename_on_conflict_and_repeat_ticks_are_safe(self):
        self.accept_and_receive_all()
        self.output.write_bytes(b"user data")
        for _ in range(2):
            self.publish()
            self.assertEqual(self.output.read_bytes(), b"user data")
            self.assertEqual(self.delivered_files(), ["sample.bin"], "no automatic rename")
            self.assertEqual(self.job()["inventory"], (0, 1))
            self.assertNotEqual(self.job()["delivery_state"], "PUBLISHED")
            self.assertEqual(self.receipts(), [])

    def test_explicit_destination_after_conflict_delivers_and_keeps_batches(self):
        self.accept_and_receive_all()
        self.output.write_bytes(b"user data")
        with self.assertRaisesRegex(StoreError, "^PATH_CONFLICT$"):
            self.store.publish_delivery(self.job_id)
        chosen = self.downloads / "sample-chosen.bin"

        self.assertEqual(self.store.publish_delivery(self.job_id, destination=chosen), chosen)

        self.assertEqual(self.output.read_bytes(), b"user data")
        self.assertEqual(hashlib.sha256(chosen.read_bytes()).hexdigest(), self.manifest.sha256)
        job = self.job()
        self.assertEqual(job["delivery_state"], "PUBLISHED")
        self.assertEqual(Path(job["delivery_path"]), chosen)
        self.assertEqual(job["inventory"], (0, 1), "batches must be preserved")
        self.assertEqual(len(self.receipts()), 1)

    def test_explicit_destination_that_also_exists_is_refused(self):
        self.accept_and_receive_all()
        self.output.write_bytes(b"user data")
        chosen = self.downloads / "taken.bin"
        chosen.write_bytes(b"other")
        with self.assertRaisesRegex(StoreError, "^PATH_CONFLICT$"):
            self.store.publish_delivery(self.job_id, destination=chosen)
        self.assertEqual(chosen.read_bytes(), b"other")
        self.assertEqual(self.output.read_bytes(), b"user data")
        self.assertEqual(self.job()["inventory"], (0, 1))


class AssemblyNoSpaceMixin:
    failure = None

    def test_store_maps_enospc_to_no_space_and_retains_inventory(self):
        self.accept_and_receive_all()
        with patch.object(store_module, "assemble_batches", self.failure):
            with self.assertRaises(StoreError) as caught:
                self.store.publish_delivery(self.job_id)
        self.assertEqual(caught.exception.args[0], "NO_SPACE")
        self.assertEqual(self.store.inventory(self.job_id), (0, 1))
        self.assertFalse(self.output.exists())
        self.assertEqual(self.delivered_files(), [])
        self.assertEqual(self.receipts(), [])

    def test_agent_reports_no_space_keeps_inventory_then_retry_delivers(self):
        self.accept_and_receive_all()
        with patch.object(store_module, "assemble_batches", self.failure):
            self.publish()  # Must not raise out of the agent.

        self.assertEqual(self.agent.job_errors.get(self.job_id), "NO_SPACE")
        job = self.job()
        self.assertEqual(job["inventory"], (0, 1), "batches must survive ENOSPC")
        self.assertIn(job["delivery_state"], ("PLANNED", "PUBLISHING"),
                      "delivery must stay retryable after ENOSPC")
        self.assertFalse(self.output.exists(), "no partial output may be published")
        self.assertEqual(self.delivered_files(), [])
        self.assertEqual(self.receipts(), [], "no early receipt")

        self.publish()  # Space is available again.

        job = self.job()
        self.assertEqual(job["delivery_state"], "PUBLISHED")
        self.assertEqual(Path(job["delivery_path"]), self.output)
        self.assertEqual(hashlib.sha256(self.output.read_bytes()).hexdigest(), self.manifest.sha256)
        self.assertNotIn(self.job_id, self.agent.job_errors, "NO_SPACE must clear after success")
        self.assertEqual(self.delivered_files(), ["sample.bin"])
        self.assertEqual(len(self.receipts()), 1)

    def test_no_space_never_overwrites_a_file_that_appears_before_retry(self):
        self.accept_and_receive_all()
        with patch.object(store_module, "assemble_batches", self.failure):
            self.publish()
        self.assertEqual(self.agent.job_errors.get(self.job_id), "NO_SPACE")
        self.output.write_bytes(b"user data")  # A file claims the name during the outage.

        self.publish()

        self.assertEqual(self.output.read_bytes(), b"user data")
        self.assertEqual(self.delivered_files(), ["sample.bin"], "no automatic rename")
        self.assertEqual(self.job()["inventory"], (0, 1))
        self.assertNotEqual(self.job()["delivery_state"], "PUBLISHED")
        self.assertEqual(self.receipts(), [])


class PublishingRecoveryStoreTests(DeliveryLab):
    """Review Astra on 96ac1ed: PUBLISHING recovery with the real store, with free space short."""

    def automatic_retry(self):
        self.agent._delivery_retry_at.clear()
        asyncio.run(self.agent._maybe_publish(self.job_id, automatic=True))

    def test_published_file_with_lost_receipt_commit_finishes_without_reassembly(self):
        self.accept_and_receive_all()
        real_commit = self.store._commit_delivery
        failures = [sqlite3.OperationalError("database or disk is full")]

        def commit(*args):
            if failures:
                raise failures.pop()
            return real_commit(*args)

        with patch.object(self.store, "_commit_delivery", commit):
            self.publish()
            self.assertEqual(self.agent.job_errors.get(self.job_id), "NO_SPACE")
            self.assertEqual(self.job()["delivery_state"], "PUBLISHING")
            self.assertTrue(self.output.exists())
            assembled = Mock(side_effect=AssertionError("must not reassemble"))
            with patch("ratatoss.agent.free_space", lambda _path: 1), \
                    patch.object(store_module, "assemble_batches", assembled):
                self.automatic_retry()
        self.assertEqual(self.job()["delivery_state"], "PUBLISHED")
        assembled.assert_not_called()
        self.assertEqual(hashlib.sha256(self.output.read_bytes()).hexdigest(), self.manifest.sha256)
        self.assertEqual(len(self.receipts()), 1)
        self.assertNotIn(self.job_id, self.agent.job_errors)

    def test_publishing_without_output_still_waits_for_free_space(self):
        self.accept_and_receive_all()
        real_set = self.store._set_delivery

        def set_delivery(db, job_id, path, state):
            if state == "PLANNED":
                raise sqlite3.OperationalError("database or disk is full")
            return real_set(db, job_id, path, state)

        with patch.object(self.store, "_set_delivery", set_delivery), \
                patch.object(store_module, "assemble_batches", enospc):
            self.publish()
        self.assertEqual(self.agent.job_errors.get(self.job_id), "NO_SPACE")
        self.assertEqual(self.job()["delivery_state"], "PUBLISHING")
        self.assertFalse(self.output.exists())
        assembled = Mock(side_effect=enospc)
        with patch("ratatoss.agent.free_space", lambda _path: 1), \
                patch.object(store_module, "assemble_batches", assembled):
            self.automatic_retry()
        assembled.assert_not_called()
        self.assertEqual(self.receipts(), [])


class LeftoverStagingRecoveryTests(DeliveryLab):
    """Review Astra on 3b09dfc (MAJOR-01): a verified copy left in staging must be reclaimed
    before free space is judged, or the job's own leftover keeps it stuck at NO_SPACE."""

    def leave_verified_copy_in_staging(self):
        self.accept_and_receive_all()
        real_publish, real_set = store_module.publish, self.store._set_delivery

        def publish(source, target):
            if Path(target).name == "ready":
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_publish(source, target)

        def set_delivery(db, job_id, path, state):
            if state == "PLANNED":
                raise sqlite3.OperationalError("database or disk is full")
            return real_set(db, job_id, path, state)

        with patch.object(store_module, "publish", publish), \
                patch.object(self.store, "_set_delivery", set_delivery):
            self.publish()
        self.assertEqual(self.agent.job_errors.get(self.job_id), "NO_SPACE")
        self.assertEqual(self.job()["delivery_state"], "PUBLISHING")
        self.assertFalse(self.output.exists())
        self.assertTrue(self.staging(), "the verified copy must still occupy staging")

    def staging(self):
        return [path.name for path in self.downloads.iterdir() if path.name.startswith(".ratatoss-")]

    def test_automatic_retry_reclaims_staging_before_measuring_space(self):
        self.leave_verified_copy_in_staging()
        assembled = Mock(side_effect=AssertionError("must not reassemble while space is short"))
        with patch("ratatoss.agent.free_space", lambda _path: 1), \
                patch.object(store_module, "assemble_batches", assembled):
            self.agent._delivery_retry_at.clear()
            asyncio.run(self.agent._maybe_publish(self.job_id, automatic=True))
        assembled.assert_not_called()
        self.assertEqual(self.staging(), [])
        self.assertEqual(self.job()["delivery_state"], "PLANNED")
        self.assertEqual(self.job()["inventory"], (0, 1))
        self.assertEqual(self.receipts(), [])
        self.publish()  # Space is available again.
        self.assertEqual(self.job()["delivery_state"], "PUBLISHED")
        self.assertEqual(len(self.receipts()), 1)

    def test_manual_retry_reclaims_staging_before_refusing_for_space(self):
        self.leave_verified_copy_in_staging()
        with patch("ratatoss.agent.free_space", lambda _path: 1):
            with self.assertRaises(AgentError) as refused:
                asyncio.run(self.agent.retry_delivery(self.job_id, ""))
        self.assertEqual((refused.exception.status, refused.exception.code), (507, "NO_SPACE"))
        self.assertEqual(self.staging(), [])
        self.assertEqual(self.receipts(), [])


class DeferredStagingRecoveryTests(LeftoverStagingRecoveryTests):
    """Review Astra on 0f53c90: recovery reached PLANNED but Windows briefly locked the staging
    copy, so it stayed behind; later retries must still reclaim it before measuring space."""

    def test_automatic_retry_reclaims_staging_before_measuring_space(self):
        pass

    def test_manual_retry_reclaims_staging_before_refusing_for_space(self):
        pass

    def test_staging_locked_during_recovery_is_reclaimed_on_a_later_retry(self):
        self.leave_verified_copy_in_staging()
        real_clear = self.store._clear_stage
        locked = [PermissionError(32, "The process cannot access the file")]

        def clear(job_id):
            if locked:
                raise locked.pop()
            return real_clear(job_id)

        with patch("ratatoss.agent.free_space", lambda _path: 1), \
                patch.object(self.store, "_clear_stage", clear):
            with self.assertRaises(AgentError):
                asyncio.run(self.agent.retry_delivery(self.job_id, ""))
            self.assertEqual(self.job()["delivery_state"], "PLANNED")
            self.assertTrue(self.staging(), "the lock kept the staging copy")
            with self.assertRaises(AgentError) as refused:
                asyncio.run(self.agent.retry_delivery(self.job_id, ""))
        self.assertEqual(refused.exception.status, 507)
        self.assertEqual(self.staging(), [])
        self.assertEqual(self.receipts(), [])


class ImmediateNoSpaceTests(AssemblyNoSpaceMixin, DeliveryLab):
    failure = staticmethod(enospc)


class PartialWriteNoSpaceTests(AssemblyNoSpaceMixin, DeliveryLab):
    failure = staticmethod(partial_enospc)


if __name__ == "__main__":
    unittest.main()
