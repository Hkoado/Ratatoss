"""Storage lane regression tests: L03 (delivery after NO_SPACE) and L05 (Retry-After).

L03 counts receive attempts at the agent layer: once every batch is verified, no
retry path (automatic, manual, after a restart) may reserve a new receive or open
an adapter. Edge cases are simulated; no test fills a real disk.

L05 drives a real ``ControllerClient`` against a loopback HTTP stub that returns
unusual ``Retry-After`` headers.
"""

import asyncio
import errno
import os
import hashlib
import http.server
import shutil
import sqlite3
import threading
import unittest
from email.utils import formatdate
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from ratatoss import store as store_module
from ratatoss._cache_files import removal_supported
from ratatoss.cache_cleanup import scan_cache
from ratatoss.agent import AgentError, NodeAgent
from ratatoss.controller_client import ControllerClient, ControllerError
from ratatoss.manifest import build_manifest
from ratatoss.store import NodeStore, StoreError

PAYLOAD = b"abcdefghij"
PIECE, BATCH = 3, 6
# Proposed cap for Retry-After, not measured: matches the 5 minute NO_SPACE retry ceiling.
RETRY_AFTER_CAP_S = 300


def enospc(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


class WinDiskFull(OSError):
    """ERROR_DISK_FULL as Windows reports it: no errno, winerror 112."""

    winerror = 112

    def __init__(self):
        super().__init__("There is not enough space on the disk")


class Crash(BaseException):
    """Stands in for a process kill: not an Exception, so no cleanup handler runs."""


def crash(*_args, **_kwargs):
    raise Crash()


class StorageLab(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent / f".tmp-storage-lane-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, True)
        source = self.root / "sample.bin"
        source.write_bytes(PAYLOAD)
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        self.output = self.downloads / "sample.bin"
        self.manifest = build_manifest(source, piece_size=PIECE, batch_size=BATCH)
        self.job_id, self.offer_id = str(uuid4()), str(uuid4())
        self.now = [0.0]
        self.adapter_calls = []
        self.store = self.open_store()
        self.agent = self.make_agent()

    def open_store(self):
        store = NodeStore(self.root / "node")
        self.addCleanup(store.close)
        return store

    def make_agent(self):
        def adapters(link):
            self.adapter_calls.append(link)
            return None

        return NodeAgent(
            self.store, ControllerClient("http://127.0.0.1:9", allow_http=True),
            adapters=adapters, budgets={}, max_source_bytes=1 << 20,
            download_dir=self.downloads, piece_size=PIECE, batch_size=BATCH,
            load_saved_credentials=False, clock=lambda: self.now[0],
        )

    def restart(self):
        """Close the store and open a fresh store and agent on the same files."""
        self.store.close()
        self.store = self.open_store()
        self.agent = self.make_agent()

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

    def publish(self, *, automatic=False):
        asyncio.run(self.agent._maybe_publish(self.job_id, automatic=automatic))

    def retry(self, file_name=""):
        return asyncio.run(self.agent.retry_delivery(self.job_id, file_name))

    def job(self):
        return self.store.local_job(self.job_id)

    def receipts(self):
        return [e for e in self.store.pending_events(self.job_id) if e["event_kind"] == "RECEIPT"]

    def staging(self):
        return [p.name for p in self.downloads.iterdir() if p.name.startswith(".ratatoss-")]

    def batch_files(self):
        """Content of every verified batch file, to prove nothing was downloaded again."""
        directory = Path(self.store.jobs) / self.job_id
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                for p in sorted(directory.rglob("*")) if p.is_file() and p.suffix == ".bin"}

    def assert_delivered(self, path=None):
        path = path or self.output
        self.assertEqual(self.job()["delivery_state"], "PUBLISHED")
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), self.manifest.sha256)
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual(self.staging(), [])

    def spy_receive(self):
        """Count every receive reservation on this store."""
        real = self.store.begin_receive
        spy = Mock(side_effect=real)
        patcher = patch.object(self.store, "begin_receive", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return spy


class NoReceiveAfterNoSpaceTests(StorageLab):
    """L03: verified batches are never received again when delivery is retried."""

    def fail_with_no_space(self):
        self.accept_and_receive_all()
        with patch.object(store_module, "assemble_batches", enospc):
            self.publish()
        self.assertEqual(self.agent.job_errors.get(self.job_id), "NO_SPACE")

    def test_automatic_and_manual_retries_reserve_no_new_receive(self):
        self.fail_with_no_space()
        before = self.batch_files()
        spy = self.spy_receive()
        with patch("ratatoss.agent.free_space", lambda _path: 1):
            for _ in range(3):
                self.now[0] += 10_000
                self.publish(automatic=True)
            with self.assertRaises(AgentError):
                self.retry()
        self.now[0] += 10_000
        self.publish(automatic=True)  # Space is back: the automatic retry assembles.
        spy.assert_not_called()
        self.assertEqual(self.adapter_calls, [])
        self.assertEqual(self.batch_files(), before)
        self.assert_delivered()

    def test_manual_retry_after_no_space_reserves_no_new_receive(self):
        self.fail_with_no_space()
        before = self.batch_files()
        spy = self.spy_receive()
        result = self.retry()
        self.assertEqual(result["location"], str(self.output))
        spy.assert_not_called()
        self.assertEqual(self.adapter_calls, [])
        self.assertEqual(self.batch_files(), before)
        self.assert_delivered()

    def test_restart_after_no_space_reserves_no_new_receive(self):
        self.fail_with_no_space()
        before = self.batch_files()
        self.restart()
        spy = self.spy_receive()
        self.assertEqual(self.job()["inventory"], (0, 1))
        with patch("ratatoss.agent.free_space", lambda _path: 1):
            self.publish(automatic=True)  # Marker restored: still no space, still no receive.
            self.assertEqual(self.agent.job_errors.get(self.job_id), "NO_SPACE")
        self.now[0] += 10_000
        self.publish(automatic=True)
        spy.assert_not_called()
        self.assertEqual(self.adapter_calls, [])
        self.assertEqual(self.batch_files(), before)
        self.assert_delivered()

    def test_restart_while_planned_reserves_no_new_receive(self):
        self.accept_and_receive_all()
        self.assertEqual(self.job()["delivery_state"], "PLANNED")
        self.restart()
        spy = self.spy_receive()
        self.publish(automatic=True)
        spy.assert_not_called()
        self.assert_delivered()

    def test_receive_for_an_already_verified_batch_does_not_corrupt_it(self):
        """If the controller ever re-offered a verified batch, the stored copy must survive an abort."""
        self.fail_with_no_space()
        before = self.batch_files()
        assignment = str(uuid4())
        self.store.begin_receive(self.job_id, 0, assignment)
        self.store.abort_receive(assignment)
        self.assertEqual(self.job()["inventory"], (0, 1))
        self.assertEqual(self.batch_files(), before)
        self.retry()
        self.assert_delivered()


class DeliveryEdgeCaseTests(StorageLab):
    """L03 edge cases, simulated."""

    def test_locked_destination_keeps_batches_and_a_later_retry_delivers(self):
        self.accept_and_receive_all()
        real_publish = store_module.publish

        def locked(source, target):
            if Path(target) == self.output:
                raise PermissionError(13, "The process cannot access the file", None, 32)
            return real_publish(source, target)

        with patch.object(store_module, "publish", locked):
            self.publish()
            self.assertEqual(self.agent.job_errors.get(self.job_id), "DELIVERY_NOT_AVAILABLE")
            self.assertEqual(self.job()["inventory"], (0, 1))
            self.assertFalse(self.output.exists())
            self.assertEqual(self.receipts(), [])
            self.assertEqual(self.staging(), [], "a locked destination must not leave staging behind")
        self.assertIn(self.job()["delivery_state"], ("PLANNED", "PUBLISHING"))
        self.publish()
        self.assert_delivered()
        self.assertNotIn(self.job_id, self.agent.job_errors)

    def test_rename_after_path_conflict_delivers_under_the_new_name_once(self):
        self.accept_and_receive_all()
        self.output.write_bytes(b"user data")
        self.publish()
        self.assertEqual(self.job()["delivery_state"], "PATH_CONFLICT")
        spy = self.spy_receive()
        result = self.retry("renamed.bin")
        renamed = self.downloads / "renamed.bin"
        self.assertEqual(result["location"], str(renamed))
        self.assertEqual(self.output.read_bytes(), b"user data")
        self.assert_delivered(renamed)
        self.assertEqual(Path(self.job()["delivery_path"]), renamed)
        spy.assert_not_called()

    def test_rename_that_runs_out_of_space_keeps_the_new_name_for_the_retry(self):
        self.accept_and_receive_all()
        self.output.write_bytes(b"user data")
        self.publish()
        renamed = self.downloads / "renamed.bin"
        with patch.object(store_module, "assemble_batches", enospc):
            with self.assertRaises(AgentError) as refused:
                self.retry("renamed.bin")
        self.assertEqual((refused.exception.status, refused.exception.code), (507, "NO_SPACE"))
        self.assertEqual(Path(self.job()["delivery_path"]), renamed)
        self.assertEqual(self.job()["inventory"], (0, 1))
        self.assertFalse(renamed.exists())
        self.assertEqual(self.output.read_bytes(), b"user data")
        self.assertEqual(self.staging(), [])
        self.retry()  # No name: the planned name is kept.
        self.assert_delivered(renamed)

    def test_rename_is_refused_outside_a_path_conflict(self):
        self.accept_and_receive_all()
        with patch.object(store_module, "assemble_batches", enospc):
            self.publish()
        with self.assertRaises(AgentError) as refused:
            self.retry("other.bin")
        self.assertEqual((refused.exception.status, refused.exception.code), (409, "STATE_CONFLICT"))
        self.assertEqual(self.job()["inventory"], (0, 1))
        self.assertFalse((self.downloads / "other.bin").exists())

    def test_free_space_is_measured_on_the_receive_volume_not_the_store_volume(self):
        self.accept_and_receive_all()
        with patch.object(store_module, "assemble_batches", enospc):
            self.publish()
        measured = []

        def free(path):
            path = Path(path)
            measured.append(path)
            # The downloads folder is a small volume; everything else (the store) is large.
            return 1 if self.downloads in (path, *path.parents) else 1 << 40

        assembled = Mock(side_effect=AssertionError("must not assemble into a volume that is too small"))
        with patch("ratatoss.agent.free_space", free), patch.object(store_module, "assemble_batches", assembled):
            self.now[0] += 10_000
            self.publish(automatic=True)
            with self.assertRaises(AgentError) as refused:
                self.retry()
        assembled.assert_not_called()
        self.assertEqual(refused.exception.code, "NO_SPACE")
        self.assertTrue(measured)
        self.assertTrue(all(self.downloads in (p, *p.parents) for p in measured), measured)
        with patch("ratatoss.agent.free_space", lambda _path: 1 << 40):
            self.retry()
        self.assert_delivered()

    def test_windows_disk_full_error_is_no_space_and_repeated_failures_back_off(self):
        self.accept_and_receive_all()

        def failing(*_args, **_kwargs):
            raise WinDiskFull()

        delays = []
        with patch.object(store_module, "assemble_batches", failing):
            self.publish()
            for _ in range(8):
                self.assertEqual(self.agent.job_errors.get(self.job_id), "NO_SPACE")
                delays.append(self.agent._delivery_retry_at[self.job_id] - self.now[0])
                self.now[0] = self.agent._delivery_retry_at[self.job_id]
                with patch("ratatoss.agent.free_space", lambda _path: 1 << 40):
                    self.publish(automatic=True)
        self.assertGreater(delays[0], 0)
        self.assertEqual(delays, sorted(delays))
        self.assertGreater(delays[-1], delays[0], "the back-off must grow")
        self.assertEqual(delays[-1], 300.0, "and reach its ceiling")
        self.assertEqual(self.job()["inventory"], (0, 1))
        self.assertEqual(self.staging(), [])
        self.assertEqual(self.receipts(), [])
        self.publish()
        self.assert_delivered()

    def test_enospc_in_the_middle_of_assembly_leaves_nothing_behind_on_every_attempt(self):
        self.accept_and_receive_all()

        def partial(manifest, batches, stage, *_args, **_kwargs):
            (Path(stage) / "ratatoss-assemble-partial.tmp").write_bytes(PAYLOAD[:4])
            raise OSError(errno.ENOSPC, "No space left on device")

        with patch.object(store_module, "assemble_batches", partial):
            for _ in range(3):
                with self.assertRaises(AgentError) as refused:
                    asyncio.run(self.agent._assemble_delivery(self.job_id))
                self.assertEqual(refused.exception.code, "NO_SPACE")
                self.assertEqual(self.staging(), [])
                self.assertFalse(self.output.exists())
                self.assertEqual(self.job()["inventory"], (0, 1))
        self.retry()
        self.assert_delivered()

    def test_restart_while_publishing_without_output_assembles_again_once(self):
        self.accept_and_receive_all()
        with patch.object(store_module, "assemble_batches", crash):
            with self.assertRaises(Crash):
                self.publish()
        self.assertEqual(self.job()["delivery_state"], "PUBLISHING")
        self.assertFalse(self.output.exists())
        self.restart()
        spy = self.spy_receive()
        self.assertEqual(self.job()["inventory"], (0, 1))
        real_assemble = store_module.assemble_batches
        assembled = Mock(side_effect=real_assemble)
        with patch.object(store_module, "assemble_batches", assembled):
            self.publish(automatic=True)
        spy.assert_not_called()
        self.assertEqual(assembled.call_count, 1)
        self.assert_delivered()

    def test_restart_while_publishing_with_output_in_place_commits_without_reassembly(self):
        self.accept_and_receive_all()
        def die_before_commit(*_args):
            raise Crash()

        with patch.object(self.store, "_commit_delivery", die_before_commit):
            with self.assertRaises(Crash):
                self.publish()
        self.assertEqual(self.job()["delivery_state"], "PUBLISHING")
        self.assertTrue(self.output.exists())
        self.assertEqual(self.receipts(), [])
        self.restart()
        assembled = Mock(side_effect=AssertionError("must not reassemble"))
        with patch.object(store_module, "assemble_batches", assembled):
            self.publish(automatic=True)
        assembled.assert_not_called()
        self.assert_delivered()

    def test_restart_while_publishing_after_disk_full_in_sqlite_recovers(self):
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
        self.restart()
        self.assertEqual(self.agent._job_view(self.job())["error"], "NO_SPACE")
        self.now[0] += 10_000
        self.publish(automatic=True)
        self.assert_delivered()
        self.assertNotIn(self.job_id, self.agent.job_errors)


@unittest.skipUnless(removal_supported(), "Requires identity-checked cache file removal")
class CacheCleanupInteractionTests(StorageLab):
    """Neon #1 and #4: store-side guarantees the cache cleanup relies on."""

    def clean(self):
        return scan_cache(self.store, 0, set(), remove=True, grace_ms=0)

    def register(self):
        self.store.register_target(
            self.job_id, str(uuid4()), self.offer_id, self.manifest, self.output,
            consent_request_key=str(uuid4()), allow_forward=False,
        )

    def test_rx_still_writing_after_the_job_closed_is_not_reclaimable(self):
        """close_job does not wait for the Croc process: its rx part must survive a cleanup."""
        self.register()
        assignment = str(uuid4())
        part = self.store.begin_receive(self.job_id, 0, assignment)
        part.write_bytes(PAYLOAD[:2])
        self.store.close_job(self.job_id)  # The agent cancels the worker task without awaiting it.
        total, reclaimable, removed = self.clean()
        self.assertTrue(part.exists(), "a running RX staging file must not be removed")
        self.assertEqual((reclaimable, removed), (0, 0))
        self.store.abort_receive(assignment, state="CANCELED")  # The worker has really stopped.
        self.assertFalse(part.exists())

    def test_rx_part_becomes_reclaimable_once_the_receive_is_aborted(self):
        self.register()
        assignment = str(uuid4())
        part = self.store.begin_receive(self.job_id, 0, assignment)
        part.write_bytes(PAYLOAD[:2])
        self.store.close_job(self.job_id)
        self.store.abort_receive(assignment, state="CANCELED")
        part.write_bytes(PAYLOAD[:2])  # A crash left bytes behind after the attempt closed.
        self.clean()
        self.assertFalse(part.exists())

    def test_finished_receive_no_longer_blocks_cleanup(self):
        self.accept_and_receive_all()
        self.store.close_job(self.job_id)
        _total, _reclaimable, removed = self.clean()
        self.assertEqual(removed, len(PAYLOAD))

    def held(self):
        return [k for k in self.store._active_tx if k[0] == self.job_id]

    def test_failed_commit_releases_the_receive_registration(self):
        self.register()
        assignment = str(uuid4())
        self.store.begin_receive(self.job_id, 0, assignment)  # Nothing staged: commit fails.
        self.assertTrue(self.held())
        with self.assertRaises(StoreError):
            self.store.commit_receive(assignment)
        # Checked before any abort: commit_receive itself must release the hold.
        self.assertFalse(self.held())

    def test_failed_commit_of_the_begin_transaction_leaks_no_hold(self):
        self.register()
        real_db = self.store._db

        def db(*, write=False):
            manager = real_db(write=write)
            if not write:
                return manager

            class FailingCommit:
                def __enter__(self_inner):
                    return manager.__enter__()

                def __exit__(self_inner, *exc):
                    manager.__exit__(*exc)
                    raise sqlite3.OperationalError("database or disk is full")
            return FailingCommit()

        with patch.object(self.store, "_db", db):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.begin_receive(self.job_id, 0, str(uuid4()))
        self.assertFalse(self.held())

    def test_abort_that_races_close_job_still_discards_the_staging(self):
        self.register()
        assignment = str(uuid4())
        part = self.store.begin_receive(self.job_id, 0, assignment)
        part.write_bytes(PAYLOAD[:2])
        real_lock, fired = self.store._job_lock, []

        def lock(job_id, *args, **kwargs):
            if not fired:  # close_job() wins the race right after abort_receive read the row.
                fired.append(True)
                self.store.close_job(self.job_id)
            return real_lock(job_id, *args, **kwargs)

        with patch.object(self.store, "_job_lock", lock):
            self.store.abort_receive(assignment, state="CANCELED")
        self.assertTrue(fired)
        self.assertFalse(part.exists())
        self.assertFalse(self.held())

    def test_release_does_not_depend_on_sqlite_so_it_cannot_hide_the_original_error(self):
        self.register()
        assignment = str(uuid4())
        self.store.begin_receive(self.job_id, 0, assignment)
        with patch.object(self.store, "_db", side_effect=sqlite3.OperationalError("locked")):
            self.store._release_attempt(assignment)  # Must not raise.
        self.assertFalse(self.held())

    def test_cancel_while_begin_receive_runs_in_a_thread_leaks_no_hold(self):
        from ratatoss.agent import Worker
        self.register()
        job = self.job()
        assignment = str(uuid4())
        worker = Worker(assignment, "RX", self.job_id, 0, "link")
        self.agent.workers[assignment] = worker
        entered, release = threading.Event(), threading.Event()
        real_begin = self.store.begin_receive

        def slow_begin(*args):
            entered.set()
            release.wait(5)
            return real_begin(*args)

        async def scenario():
            with patch.object(self.store, "begin_receive", slow_begin):
                task = asyncio.create_task(self.agent._receive(worker, job))
                while not entered.is_set():
                    await asyncio.sleep(0.01)
                task.cancel()
                await asyncio.sleep(0.05)  # The abort must not run ahead of the begin thread.
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(scenario())
        self.assertFalse(self.held())
        self.assertFalse((Path(self.store.jobs) / self.job_id / f"rx-{assignment}.part").exists())

    def test_tx_part_left_by_a_crash_on_a_closed_job_is_cleaned_by_the_cache_scan(self):
        """Neon #4: _recover() skips closed jobs by design; the cache scan owns this cleanup."""
        self.accept_and_receive_all()
        batch = self.store._batch_path(self.job_id, 0)
        part = batch.with_name("tx-" + uuid4().hex + ".part")
        os.link(batch, part)  # What tx_batch leaves behind for a TARGET when the process dies.
        self.assertEqual(os.stat(batch).st_nlink, 2)
        self.store.close_job(self.job_id)
        self.restart()
        self.assertTrue(part.exists(), "store recovery leaves a closed job alone")
        total, _reclaimable, removed = self.clean()
        self.assertFalse(part.exists())
        self.assertFalse(batch.exists())
        self.assertEqual(removed, len(PAYLOAD), "the hardlinked part must not be counted twice")
        self.assertEqual(self.clean()[2], 0, "a second cleanup must not count anything again")


class SchedulerNoteViewTests(StorageLab):
    """The job view forwards the controller's optional scheduler_note next to scheduler."""

    def view(self, status):
        self.accept_and_receive_all()
        self.agent.statuses[self.job_id] = status
        return self.agent._job_view(self.job())

    def test_scheduler_note_is_forwarded_when_the_status_has_it(self):
        view = self.view({"state": "OPEN", "scheduler": "fixed", "scheduler_note": "PLARS_CONFIG_INVALID"})
        self.assertEqual(view["scheduler"], "fixed")
        self.assertEqual(view["scheduler_note"], "PLARS_CONFIG_INVALID")

    def test_scheduler_note_is_absent_when_the_status_has_none(self):
        view = self.view({"state": "OPEN", "scheduler": "PLARS"})
        self.assertEqual(view["scheduler"], "PLARS")
        self.assertNotIn("scheduler_note", view)

    def test_scheduler_note_is_only_forwarded_as_a_non_empty_string(self):
        self.accept_and_receive_all()
        for note in (None, "", 0, 7, {"x": 1}, ["PLARS_CONFIG_INVALID"]):
            with self.subTest(note=note):
                self.agent.statuses[self.job_id] = {"state": "OPEN", "scheduler": "fixed", "scheduler_note": note}
                self.assertNotIn("scheduler_note", self.agent._job_view(self.job()))

    def test_scheduler_note_is_absent_without_any_status(self):
        view = self.view({})
        self.assertIsNone(view["scheduler"])
        self.assertNotIn("scheduler_note", view)


class RetryAfterStub(http.server.BaseHTTPRequestHandler):
    header_value = None

    def do_GET(self):  # noqa: N802
        body = b'{"error":{"code":"RATE_LIMITED","message":"slow down"}}'
        self.send_response(429)
        if self.header_value is not None:
            self.send_header("Retry-After", self.header_value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class RetryAfterTests(unittest.TestCase):
    """L05: an unusual Retry-After must never crash the client or park a job for hours."""

    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RetryAfterStub)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = ControllerClient(f"http://127.0.0.1:{self.server.server_address[1]}", allow_http=True,
                                       token="test-token", timeout=5)

    def retry_after(self, value):
        RetryAfterStub.header_value = value
        try:
            self.client.get("/v1/offers")
        except ControllerError as exc:
            self.assertEqual((exc.status, exc.code), (429, "RATE_LIMITED"))
            return exc.retry_after
        self.fail("expected ControllerError")

    def test_valid_values_are_kept(self):
        for value, expected in (("0", 0), ("1", 1), ("90", 90), (" 30 ", 30)):
            with self.subTest(value=value):
                self.assertEqual(self.retry_after(value), expected)

    def test_missing_header_is_none(self):
        self.assertIsNone(self.retry_after(None))

    def test_negative_and_malformed_values_are_ignored(self):
        for value in ("-5", "-0", "+5", "abc", "1.5", "1e9", "", "  ", "0x10", "5 s",
                      "²"):  # Superscript two passes str.isdigit but int() rejects it.
            with self.subTest(value=value):
                self.assertIsNone(self.retry_after(value))

    def test_leading_zeros_do_not_change_the_value(self):
        for value, expected in (("0" * 13, 0), ("0" * 13 + "5", 5), ("0" * 40 + "90", 90),
                                ("0" * 13 + "9" * 13, RETRY_AFTER_CAP_S)):
            with self.subTest(value=value):
                self.assertEqual(self.retry_after(value), expected)

    def test_asctime_date_is_read_as_gmt_and_fractions_round_up(self):
        import time
        from unittest.mock import patch as _patch
        from ratatoss.controller_client import parse_retry_after
        future = time.gmtime(time.time() + 120)
        asctime = time.strftime("%a %b ", future) + f"{future.tm_mday:2d}" + time.strftime(" %H:%M:%S %Y", future)
        self.assertTrue(100 <= parse_retry_after(asctime) <= 120)
        with _patch("ratatoss.controller_client.time.time", return_value=999.2):
            self.assertEqual(parse_retry_after(formatdate(1000, usegmt=True)), 1)  # 0.8 s waits a whole second.

    def test_non_latin1_digits_are_ignored_by_the_parser(self):
        from ratatoss.controller_client import parse_retry_after
        for value in ("\u0663", "\uff13\uff10"):  # Arabic-Indic three, fullwidth 30.
            self.assertIsNone(parse_retry_after(value))

    def test_huge_values_are_capped(self):
        cap = RETRY_AFTER_CAP_S
        for value in (str(cap + 1), "86400", "99999999999", "9" * 400):
            with self.subTest(value=value[:20]):
                self.assertEqual(self.retry_after(value), cap)
        self.assertEqual(self.retry_after(str(cap)), cap)

    def test_http_date_becomes_a_bounded_delay(self):
        import time
        future = formatdate(time.time() + 60, usegmt=True)
        self.assertTrue(55 <= self.retry_after(future) <= 60)
        self.assertEqual(self.retry_after(formatdate(time.time() + 10 * 86400, usegmt=True)),
                         RETRY_AFTER_CAP_S)
        self.assertEqual(self.retry_after(formatdate(time.time() - 3600, usegmt=True)), 0)

    def test_agent_defers_outbox_by_a_bounded_non_negative_delay(self):
        agent = NodeAgent(Mock(), None, adapters=lambda _: None, budgets={}, max_source_bytes=1,
                          load_saved_credentials=False, clock=lambda: 1000.0)
        cap = RETRY_AFTER_CAP_S
        for given, expected in ((90, 1090.0), (0, 1000.0), (-30, 1000.0), (10**9, 1000.0 + cap)):
            with self.subTest(retry_after=given):
                agent._defer_outbox("job", given)
                self.assertEqual(agent._backoff["job"], expected)
        agent._defer_outbox("job")
        self.assertTrue(1001.0 <= agent._backoff["job"] <= 1003.0)


if __name__ == "__main__":
    unittest.main()
