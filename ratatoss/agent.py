"""Node agent: connect the local store, the controller and the transport adapter.

The agent runs on the Node's event loop, independent of any browser tab. Blocking
store and HTTPS calls run in worker threads. In-memory state is only changed on
the loop thread, so the local API reads a consistent snapshot.

Order of work for each job follows the control protocol:

1. Heartbeat. A new connection epoch requires a reconcile snapshot per job.
2. Flush the outbox (reconcile, ACK, receipt) in the store's replay order.
3. Poll assignments only after the job has reconciled in this epoch. RX and TX
   run in bounded slots, check the remaining lease before spawning Croc and stop
   when the lease disappears from the controller's full snapshot.
"""

import asyncio
import errno
import json
import logging
import math
import os
import random
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from ._store_files import check_path, sync_directory
from .controller_client import (
    MAX_RETRY_AFTER_S, ControllerClient, ControllerError, ControllerUnavailable, DerpUnavailable,
)
from .embedded_controller import write_private_json
from .lease_profile import MAX_SESSION_BATCHES, session_budget_ms
from .manifest import DEFAULT_BATCH_SIZE, DEFAULT_PIECE_SIZE
from .node_config import Credentials, LinkBudget, load_credentials, save_credentials
from .node_offer_manifest import OfferManifestError, verify_offer_manifest
from .receive_capacity import free_space, receive_space
from .progress_rates import RateTracker
from .store import NodeStore, StagedUpload, StoreError
from .transport import Batch, CrocError

LOGGER = logging.getLogger(__name__)
FAIL_CODES = ("NO_SLOT", "NO_SPACE", "TRANSPORT_TIMEOUT", "CORRUPT", "DIRECT_PATH_UNAVAILABLE")
WAITING_SOURCE_AFTER_S = 10.0
DELIVERY_NO_SPACE_RETRY_S = 5.0
# Proposed, not measured: automatic retries after NO_SPACE double from 5 s up to 5 min.
DELIVERY_NO_SPACE_RETRY_MAX_S = 300.0
_UNSAFE_NAME = re.compile(r'[<>:"|?*\x00-\x1f]')
_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


class AgentError(RuntimeError):
    """A local API action failed with a code the UI can show."""

    def __init__(self, code: str, message: str = "", status: int = 409):
        super().__init__(code)
        self.code = code
        self.message = message
        self.status = status


class _LocalFailure(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Worker:
    assignment_id: str
    role: str
    job_id: str
    batch_id: int
    link: str
    phase: str = "reserved"
    task: asyncio.Task | None = None
    croc_code: str | None = field(default=None, repr=False)
    lease_deadline: float | None = None
    ready_key: str = field(default_factory=lambda: str(uuid4()))
    cancel_event: threading.Event = field(default_factory=threading.Event)
    batches: tuple[tuple[str, int], ...] = ()
    # Why the agent cancelled this worker, for the log line. None if it was not cancelled.
    stop_reason: str | None = None


_SAFE_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,39}")


def _safe_failure_code(exc: BaseException) -> str:
    """Return a fixed reason code for logs, never a message, path or session code."""
    code = getattr(exc, "code", None)
    if code is None and isinstance(exc, StoreError) and exc.args:
        code = exc.args[0]
    if isinstance(code, str) and _SAFE_CODE.fullmatch(code):
        return code
    if isinstance(exc, OSError):
        number = getattr(exc, "winerror", None) or exc.errno
        return f"OS_ERROR_{number}" if type(number) is int else "OS_ERROR"
    return type(exc).__name__


async def _wait_for_cleanup(future: asyncio.Future) -> bool:
    """Wait until work finishes, even if the task is cancelled meanwhile.

    Return whether a cancellation arrived. The caller raises it after cleanup.
    """
    cancelled = False
    while not future.done():
        try:
            await asyncio.wait({future})
        except asyncio.CancelledError:
            cancelled = True
    return cancelled


def is_uuid4(value: object) -> bool:
    return isinstance(value, str) and _UUID4.fullmatch(value) is not None


def safe_file_name(name: str) -> str:
    """Return a file name that is valid on Windows and POSIX volumes."""
    cleaned = _UNSAFE_NAME.sub("_", name).rstrip(" .") or "ratatoss-file"
    stem = cleaned.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10))}:
        cleaned = f"_{cleaned}"
    return cleaned


def free_destination(directory: Path, name: str) -> Path:
    candidate = directory / safe_file_name(name)
    stem, suffix = candidate.stem, candidate.suffix
    index = 1
    while os.path.lexists(candidate):
        candidate = directory / f"{stem} ({index}){suffix}"
        index += 1
    return candidate


def failure_code(exc: BaseException) -> str:
    code = _safe_failure_code(exc)
    if code in FAIL_CODES:
        return code
    if code in ("INSUFFICIENT_LEASE_BUDGET",):
        return "TRANSPORT_TIMEOUT"
    # Reasons from the direct-only adapter (#89). The detailed code stays in
    # the job's error for the target's UI.
    if code in ("DIRECT_ONLY_UNSUPPORTED", "DIRECT_PATH_LOST", "RELAY_PAYLOAD_DETECTED"):
        return "DIRECT_PATH_UNAVAILABLE"
    if code in ("BATCH_NOT_AVAILABLE", "FORWARDING_NOT_ALLOWED", "TARGET_NOT_ACCEPTED",
                "JOB_NOT_OPEN", "ASSIGNMENT_CONFLICT", "DESTINATION_EXISTS"):
        return "NO_SLOT"
    return "TRANSPORT_TIMEOUT"


def offer_acceptance(manifest_sha256: str, allow_forward: bool, advance_relay: bool) -> dict:
    body = {"decision": "ACCEPT", "manifest_sha256": manifest_sha256, "allow_forward": allow_forward}
    # Old controllers reject unknown fields.
    if advance_relay:
        body["advance_relay"] = True
    return body


class NodeAgent:
    def __init__(
        self, store: NodeStore, client: ControllerClient, *,
        adapters: Callable[[str], object | None], budgets: Mapping[str, LinkBudget],
        relay_links: frozenset[str] = frozenset(),
        rx_slots: int = 1, tx_slots: int = 1, download_dir: Path | None = None,
        max_source_bytes: int, display_name: str | None = None,
        piece_size: int = DEFAULT_PIECE_SIZE, batch_size: int = DEFAULT_BATCH_SIZE,
        heartbeat_s: float = 5.0, poll_s: float = 1.0, status_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
        load_saved_credentials: bool = True,
    ):
        self.store = store
        self._anonymous = client
        self.adapters = adapters
        self.budgets = dict(budgets)
        # ADR 0003: a link may relay file data unless it is a direct-only
        # profile. RX on such a link needs this target's own confirmation.
        self.relay_links = frozenset(relay_links)
        self.rx_slots = rx_slots
        self.tx_slots = tx_slots
        self.download_dir = download_dir
        self.max_source_bytes = max_source_bytes
        self.default_display_name = display_name
        self.piece_size = piece_size
        self.batch_size = batch_size
        self.heartbeat_s = heartbeat_s
        self.poll_s = poll_s
        self.status_s = status_s
        self.clock = clock

        self.credentials: Credentials | None = load_credentials(store.root) if load_saved_credentials else None
        self.client = client.with_token(self.credentials.device_token) if self.credentials else None
        self.online = False
        self.last_error: str | None = None
        self.workers: dict[str, Worker] = {}
        # Counts _stop_job_workers calls per job, so an assignment accepted from a
        # job snapshot read before a stop is not registered after it.
        self._job_stops: dict[str, int] = {}
        self.reconciled: set[str] = set()
        self._connection_epoch: int | None = None
        self.rechecking: set[str] = set()
        self.unpublished: dict[str, dict | None] = {}
        self._publication_lock = asyncio.Lock()
        # Paired agents manage their own publication records and job ownership.
        self._publication_dir = store.root / "controller-publications" if client is not None else None
        self._publication_cancels: set[str] = set()
        self.offers: list[dict] = []
        self.pairs: list[dict] = []
        self.statuses: dict[str, dict] = {}
        self.job_errors: dict[str, str] = {}
        self._delivery_retry_at: dict[str, float] = {}
        self._marker_checked: set[str] = set()
        self._delivery_backoff: dict[str, float] = {}
        self.relay_confirmed: dict[str, set[str]] = {}
        self.open_pair_codes: dict[str, dict] = {}
        self._waiting_since: dict[str, float] = {}
        self._rates = RateTracker()
        self._outbox_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._backoff: dict[str, float] = {}
        self._next_heartbeat = 0.0
        self._next_status = 0.0
        self._run_task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._closing = False
        self._restore_publications()

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        self._run_task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._closing = True
        if self._run_task is not None:
            self._run_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._run_task
        tasks = [worker.task for worker in self.workers.values() if worker.task is not None]
        for worker in self.workers.values():
            worker.stop_reason = worker.stop_reason or "AGENT_STOPPING"
        for task in tasks:
            if not task.cancelling():
                task.cancel()
        for task in tasks:
            with suppress(BaseException):
                await task
        self.workers.clear()

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # Keep the agent alive; the next tick retries.
                LOGGER.exception("Node agent tick failed")
            self._wake.clear()
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_s)

    def wake(self) -> None:
        self._wake.set()

    async def tick(self) -> None:
        """Run one heartbeat/outbox/assignment/status round."""
        if self.client is None:
            return
        now = self.clock()
        if now >= self._next_heartbeat:
            self._next_heartbeat = now + self.heartbeat_s
            await self._heartbeat()
        if not self.online:
            self._reap_expired_workers()
            return
        await self._publish_pending()
        await self._flush_outbox()
        await self._poll_assignments()
        if self.clock() >= self._next_status:
            self._next_status = self.clock() + self.status_s
            await self._refresh_status()

    # ---- helpers ---------------------------------------------------------

    async def _call(self, method: str, path: str, *, body: object = None, key: str | None = None,
                    raw: bool = False):
        if self.client is None:
            raise AgentError("NOT_ENROLLED", "Ghi danh thiết bị trước.", 409)
        try:
            response = await asyncio.to_thread(self.client.request, method, path, body=body, key=key)
        except ControllerUnavailable as exc:
            self.online = False
            self.last_error = exc.code
            raise
        except ControllerError as exc:
            if exc.status == 401:
                self.online = False
                self.last_error = "UNAUTHENTICATED"
            raise
        return response if raw else response.body

    def _free(self, role: str) -> int:
        limit = self.rx_slots if role == "RX" else self.tx_slots
        return limit - sum(worker.role == role for worker in self.workers.values())

    def _open_jobs(self) -> list[dict]:
        return [job for job in self.store.list_open_jobs() if self.owns_job(job)]

    def owns_job(self, job: dict) -> bool:
        return True

    @staticmethod
    def _active(job: dict) -> bool:
        return not job["closed"] and (job["role"] == "SOURCE" or job["consent"] == "ACCEPT")

    # ---- heartbeat and reconcile ----------------------------------------

    async def _heartbeat(self) -> None:
        body = {
            "boot_id": self.store.boot_id,
            "free_rx_slots": max(0, self._free("RX")),
            "free_tx_slots": max(0, self._free("TX")),
            "active_assignment_ids": self.active_assignment_ids(),
        }
        was_online = self.online
        try:
            result = await self._call("POST", "/v1/devices/me/heartbeat", body=body)
        except (ControllerUnavailable, ControllerError):
            self.online = False
            return
        self.online = True
        self.last_error = None
        epoch = result.get("connection_epoch")
        if result.get("reconcile_required") or not was_online or epoch != self._connection_epoch:
            await self._reconcile_all()
            self._connection_epoch = epoch

    def active_assignment_ids(self) -> list[str]:
        return list(self.workers)

    async def _reconcile_all(self) -> None:
        """Queue a full snapshot per job for the new connection epoch.

        A snapshot this boot has not sent yet already reflects the last disk
        scan. Otherwise rescan the disk so the controller sees only batches
        that are still valid after the disconnect.
        """
        self.reconciled.clear()
        for job in await asyncio.to_thread(self._open_jobs):
            if not self._active(job):
                continue
            job_id = job["job_id"]
            events = await asyncio.to_thread(self.store.pending_events, job_id)
            fresh = any(event["event_kind"] == "RECONCILE" and event["boot_id"] == self.store.boot_id
                        and event["sent_boot_id"] is None for event in events)
            if fresh:
                continue
            self.rechecking.add(job_id)
            try:
                await asyncio.to_thread(self.store.reconcile, job_id)
            except StoreError as exc:
                self.job_errors[job_id] = exc.args[0]
            finally:
                self.rechecking.discard(job_id)

    # ---- outbox ----------------------------------------------------------

    async def _flush_outbox(self) -> None:
        for job in await asyncio.to_thread(self._open_jobs):
            if job["job_id"] in self.unpublished:
                continue
            if not await self._flush_job(job["job_id"]):
                return

    async def _flush_job(self, job_id: str) -> bool:
        """Send head events for one job. Return False when the controller is offline."""
        lock = self._outbox_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            # A previous sender may have set a deadline while this caller waited.
            if self._backoff.get(job_id, 0) > self.clock():
                return True
            self._backoff.pop(job_id, None)
            return await self._send_outbox_events(job_id)

    def _defer_outbox(self, job_id: str, retry_after: int | None = None) -> None:
        delay = random.uniform(1, 3) if retry_after is None else max(0, min(retry_after, MAX_RETRY_AFTER_S))
        self._backoff[job_id] = self.clock() + delay

    async def _send_outbox_events(self, job_id: str) -> bool:
        for _ in range(256):
            events = await asyncio.to_thread(self.store.pending_events, job_id)
            if not events:
                return True
            head = events[0]
            key = head["request_key"]
            try:
                await asyncio.to_thread(self.store.mark_event_sent, job_id, key)
            except StoreError:
                continue
            kind = head["event_kind"]
            body = json.loads(head["payload_json"])
            path = {
                "ACK": f"/v1/assignments/{head['assignment_id']}/ack",
                "RECONCILE": f"/v1/jobs/{job_id}/reconcile",
                "RECEIPT": f"/v1/jobs/{job_id}/receipt",
            }[kind]
            try:
                await self._call("POST", path, body=body, key=key)
            except ControllerUnavailable:
                self._defer_outbox(job_id)
                return False
            except ControllerError as exc:
                if exc.retryable or exc.status == 401:
                    self._defer_outbox(job_id, exc.retry_after)
                    return True
                if kind == "RECONCILE" and exc.status == 409:
                    # The controller has not seen this boot online yet. Retry after heartbeat.
                    self._backoff[job_id] = self.clock() + 1
                    self._next_heartbeat = 0
                    return True
                if kind == "RECEIPT" and exc.status == 409:
                    self._backoff[job_id] = self.clock() + 2
                    return True
                # A stale ACK or a job the controller no longer accepts.
                await asyncio.to_thread(self.store.complete_event, job_id, key)
                if kind == "ACK" and exc.status == 409 and job_id in self.reconciled:
                    # Re-announce the verified batches so availability stays in step.
                    self.reconciled.discard(job_id)
                    with suppress(StoreError):
                        await asyncio.to_thread(self.store.announce, job_id)
                if exc.status == 404 and kind != "ACK":
                    await asyncio.to_thread(self.store.close_job, job_id)
                    return True
                continue
            await asyncio.to_thread(self.store.complete_event, job_id, key)
            if kind == "RECONCILE":
                self.reconciled.add(job_id)
            if kind == "RECEIPT":
                self._record_receipt(job_id)
                self._next_status = 0
        return True

    def _record_receipt(self, job_id: str) -> None:
        pass

    # ---- assignments -----------------------------------------------------

    def _reap_expired_workers(self) -> None:
        now = self.clock()
        for assignment_id, worker in list(self.workers.items()):
            if ((worker.task is None or worker.task.done())
                    and worker.lease_deadline is not None and worker.lease_deadline <= now):
                del self.workers[assignment_id]

    async def _poll_assignments(self) -> None:
        # Poll while a slot is free or a transfer runs, as the protocol requires.
        if self._free("RX") <= 0 and self._free("TX") <= 0 and not self.workers:
            return
        sent_at = self.clock()
        try:
            snapshot = await self._call("GET", "/v1/devices/me/assignments")
        except (ControllerUnavailable, ControllerError):
            return
        assignments = {
            assignment["assignment_id"]: assignment
            for assignment in snapshot.get("assignments", [])
            if is_uuid4(assignment.get("assignment_id"))
        }
        for assignment_id, worker in list(self.workers.items()):
            if assignment_id in assignments:
                continue
            if worker.task is None or worker.task.done():
                del self.workers[assignment_id]
            elif worker.phase in ("reserved", "preparing", "downloading", "sending"):
                # The lease left the full snapshot: stop the transfer and discard staging.
                worker.stop_reason = worker.stop_reason or "LEASE_WITHDRAWN"
                if not worker.task.cancelling():
                    worker.task.cancel()
        for assignment_id, assignment in assignments.items():
            worker = self.workers.get(assignment_id)
            if worker is None:
                await self._accept_assignment(assignment, sent_at)
            else:
                self._update_worker(worker, assignment, sent_at)

    async def _accept_assignment(self, assignment: dict, sent_at: float) -> None:
        role = assignment.get("role")
        job_id = assignment.get("job_id")
        batch_id = assignment.get("batch_id")
        assignment_id = assignment["assignment_id"]
        link = assignment.get("relay_profile")
        if role not in ("RX", "TX") or not is_uuid4(job_id) or type(batch_id) is not int:
            return
        if role == "RX" and assignment.get("state") != "OFFERED":
            return
        stops = self._job_stops.get(job_id, 0)
        job = await asyncio.to_thread(self.store.local_job, job_id)
        if job is not None and self._active(job) and job_id not in self.reconciled:
            return  # Wait until this job's reconcile snapshot reached the controller.
        if (role == "RX" and job is not None and job["role"] == "TARGET" and self._active(job)
                and job["advance_relay"] and link in self.relay_links
                and link not in self.relay_confirmed.get(job_id, ())):
            # Automatic activation can issue a lease before the next status poll.
            try:
                status = await self._call("GET", f"/v1/jobs/{job_id}/status")
            except (ControllerUnavailable, ControllerError):
                return
            self._record_status(job, status)
        members = assignment.get("batch_assignments")
        batches = ()
        if members is not None:
            if (not isinstance(members, list) or not 2 <= len(members) <= MAX_SESSION_BATCHES
                    or any(not isinstance(member, dict) or not is_uuid4(member.get("assignment_id"))
                           or type(member.get("batch_id")) is not int for member in members)):
                return
            batches = tuple((member["assignment_id"], member["batch_id"]) for member in members)
            if (batches[0] != (assignment_id, batch_id) or len({key for key, _ in batches}) != len(batches)
                    or tuple(index for _, index in batches) != tuple(range(batch_id, batch_id + len(batches)))):
                return
        reason = None
        if job is None or not self.owns_job(job) or not self._active(job):
            reason = "NO_SLOT"
        elif self._job_stops.get(job_id, 0) != stops:
            # The job was stopped (withdrawn, canceled or closed) while it was read.
            # A paired target is not polled again, so a worker registered now would
            # keep its slot until restart.
            reason = "NO_SLOT"
        elif job["manifest"].manifest_sha256() != assignment.get("manifest_sha256"):
            reason = "NO_SLOT"
        elif not 0 <= batch_id <= batch_id + max(0, len(batches) - 1) < len(job["manifest"].batches):
            reason = "NO_SLOT"
        elif role == "RX" and job["role"] != "TARGET":
            reason = "NO_SLOT"
        elif role == "RX" and link in self.relay_links and link not in self.relay_confirmed.get(job_id, ()):
            # Never receive file data over a relay this target has not confirmed
            # (ADR 0003). Checked before an adapter for the link is created.
            reason = "NO_SLOT"
        elif link not in self.budgets or self.adapters(link) is None:
            reason = "NO_SLOT"
        elif batches and not callable(getattr(self.adapters(link), "receive_batches" if role == "RX" else "send_batches", None)):
            reason = "NO_SLOT"
        elif self._free(role) <= 0:
            reason = "NO_SLOT"
        elif role == "TX" and job["role"] == "TARGET" and not job["allow_forward"]:
            reason = "NO_SLOT"
        if reason is not None:
            await self._report_failure(assignment_id, reason)
            return
        worker = Worker(assignment_id, role, job_id, batch_id, link, batches=batches)
        self.workers[assignment_id] = worker
        if role == "RX":
            receive = self._receive_batches if batches else self._receive
            worker.task = asyncio.create_task(receive(worker, job))
        else:
            self._update_worker(worker, assignment, sent_at)

    def _update_worker(self, worker: Worker, assignment: dict, sent_at: float) -> None:
        if worker.role != "TX" or worker.task is not None:
            return
        code = assignment.get("croc_code")
        remaining = assignment.get("lease_remaining_ms")
        if assignment.get("state") == "OFFERED" and type(remaining) is int:
            # Track the offered lease so the reserved slot is freed if the controller goes away.
            worker.lease_deadline = sent_at + remaining / 1000
        if assignment.get("state") != "RUNNING" or not isinstance(code, str) or type(remaining) is not int:
            return
        worker.croc_code = code
        worker.lease_deadline = sent_at + remaining / 1000
        send = self._send_batches if worker.batches else self._send
        worker.task = asyncio.create_task(send(worker))

    async def _report_failure(self, assignment_id: str, code: str) -> None:
        with suppress(ControllerUnavailable, ControllerError):
            await self._call("POST", f"/v1/assignments/{assignment_id}/fail", body={"code": code},
                             key=str(uuid4()))

    def _check_budget(self, worker: Worker, batch_bytes: int) -> float:
        """Return the adapter timeout in seconds or fail before spawning Croc."""
        budget = self.budgets[worker.link]
        now = self.clock()
        remaining_lease_ms = max(0, math.floor((worker.lease_deadline - now) * 1000))
        result = budget.evaluate(batch_bytes, remaining_lease_ms=remaining_lease_ms,
                                 remaining_adapter_ms=budget.adapter_timeout_ms)
        if not result.fits:
            raise _LocalFailure("INSUFFICIENT_LEASE_BUDGET")
        return budget.adapter_timeout_ms / 1000

    def _log_stop(self, worker: Worker, reason: str, report: str | None = None) -> None:
        """Log why a transfer stopped, with the controller lease left by the local clock.

        ``expired`` tells a lost controller lease from the adapter's own deadline. Only
        fixed codes and numbers are logged: no session code, path or exception text.
        """
        lease_left_ms = None
        if worker.lease_deadline is not None:
            lease_left_ms = math.floor((worker.lease_deadline - self.clock()) * 1000)
        if lease_left_ms is not None and lease_left_ms <= 0:
            expired = "LEASE"
        elif reason == "TRANSPORT_TIMEOUT":
            expired = "ADAPTER"
        else:
            expired = "NONE"
        LOGGER.log(
            logging.INFO if reason == "AGENT_STOPPING" else logging.WARNING,
            "%s batch %d stopped in %s: reason=%s report=%s expired=%s lease_left_ms=%s attempt=%s",
            worker.role, worker.batch_id, worker.phase, reason, report or "-", expired,
            lease_left_ms if lease_left_ms is not None else "-", worker.assignment_id[:8],
        )

    @staticmethod
    async def _store_work(operation, *args, on_cancel=None, **kwargs):
        # Keep ownership of staging paths until a canceled worker's thread
        # has left the store operation.
        task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            if on_cancel is not None:
                on_cancel()
            await _wait_for_cleanup(task)
            if not task.cancelled():
                task.exception()
            raise
        return task.result()

    def _batch(self, job, assignment_id, index):
        segment = job["manifest"].batches[index]
        return Batch(UUID(assignment_id), segment.size, segment.sha256)

    async def _receive_batches(self, worker: Worker, job: dict) -> None:
        report = None
        items = []
        checkpoints = {}
        committed = set()
        accept_measurement = False
        finished = False

        async def commit(batch, sample, stopped_at, setup_ms=None):
            assignment_id = str(batch.attempt_id)
            options = {}
            if accept_measurement and sample is not None:
                options["measurement"] = {"kind": sample.kind, "elapsed_ns": sample.elapsed_ns,
                                          "measured_at": stopped_at}
                if setup_ms is not None:
                    options["measurement"]["setup_ms"] = setup_ms
            await self._store_work(self.store.commit_receive, assignment_id, **options)
            committed.add(assignment_id)

        async def received(batch, sample, stopped_at, *, policy_verified=False):
            checkpoint = (batch, sample, stopped_at)
            checkpoints[str(batch.attempt_id)] = checkpoint
            # Only a policy-verified prefix can be forwarded during the
            # session. The final batch waits for Croc's terminal policy check.
            if policy_verified and len(checkpoints) < len(items):
                await commit(*checkpoint)
                await self._flush_job(worker.job_id)
                self.wake()

        try:
            worker.phase = "preparing"
            for assignment_id, index in worker.batches:
                staging = await self._store_work(self.store.begin_receive, worker.job_id, index, assignment_id)
                items.append((self._batch(job, assignment_id, index), staging))
            sent_at = self.clock()
            try:
                ready = await self._call("POST", f"/v1/assignments/{worker.assignment_id}/ready",
                                         key=worker.ready_key)
            except ControllerError:
                return
            code, remaining = ready.get("croc_code"), ready.get("lease_remaining_ms")
            expected = [{"assignment_id": key, "batch_id": index} for key, index in worker.batches]
            if (not isinstance(code, str) or type(remaining) is not int
                    or ready.get("batch_assignments") != expected):
                report = "NO_SLOT"
                return
            accept_measurement = ready.get("accepts_measurement") is True
            worker.lease_deadline = sent_at + remaining / 1000
            timeout = session_budget_ms(self.budgets[worker.link].adapter_timeout_ms, len(items)) / 1000
            worker.phase = "downloading"
            process = await self.adapters(worker.link).receive_batches(
                items, code, timeout=timeout, lease_deadline=worker.lease_deadline, on_received=received,
            )
            worker.phase = "verifying"
            setup_ms = (getattr(process, "setup_ms", None)
                        if ready.get("accepts_setup_measurement") is True else None)
            pending = [assignment_id for assignment_id, _ in worker.batches if assignment_id not in committed]
            for assignment_id in pending:
                if assignment_id not in checkpoints:
                    raise CrocError("CORRUPT")
                await commit(*checkpoints[assignment_id],
                             setup_ms=setup_ms if assignment_id == pending[-1] else None)
            finished = True
        except asyncio.CancelledError:
            self._log_stop(worker, worker.stop_reason or "CANCELLED")
            raise
        except ControllerUnavailable:
            self._log_stop(worker, "CONTROLLER_UNAVAILABLE")
        except (_LocalFailure, CrocError, StoreError) as exc:
            report = failure_code(exc)
            reason = _safe_failure_code(exc)
            self._log_stop(worker, reason, report)
            self.job_errors[worker.job_id] = reason
        except OSError:
            report = "NO_SPACE"
            self._log_stop(worker, report, report)
        finally:
            for assignment_id, _ in worker.batches:
                if assignment_id not in committed:
                    with suppress(StoreError, OSError):
                        await self._store_work(self.store.abort_receive, assignment_id)
            self.workers.pop(worker.assignment_id, None)
            if report is not None:
                await self._report_failure(worker.assignment_id, report)
        if committed:
            if finished:
                self.job_errors.pop(worker.job_id, None)
                await self._maybe_publish(worker.job_id)
                await self._flush_job(worker.job_id)
            self.wake()

    async def _send_batches(self, worker: Worker) -> None:
        report = None
        held = ExitStack()
        try:
            job = await asyncio.to_thread(self.store.local_job, worker.job_id)
            if job is None:
                raise _LocalFailure("NO_SLOT")

            def pin_all():
                if job["role"] == "SOURCE":
                    needed = sum(job["manifest"].batches[index].size for _, index in worker.batches)
                    available = free_space(self.store.root)
                    if available is not None and available < needed:
                        raise _LocalFailure("NO_SPACE")
                items = []
                for assignment_id, index in worker.batches:
                    if worker.cancel_event.is_set():
                        raise StoreError("TX_CANCELED")
                    context = self.store.tx_batch(worker.job_id, index, cancel_event=worker.cancel_event)
                    items.append((self._batch(job, assignment_id, index), held.enter_context(context)))
                return items

            worker.phase = "preparing"
            items = await self._store_work(pin_all, on_cancel=worker.cancel_event.set)
            worker.phase = "sending"
            timeout = session_budget_ms(self.budgets[worker.link].adapter_timeout_ms, len(items)) / 1000
            send = self.adapters(worker.link).send_batches(
                items, worker.croc_code, timeout=timeout, lease_deadline=worker.lease_deadline,
            )
            await self._send_with_cancel(worker, send)
            if self.job_errors.get(worker.job_id) in {"NO_SPACE", "CROC_RENDEZVOUS_UNREACHABLE"}:
                self.job_errors.pop(worker.job_id)
        except asyncio.CancelledError:
            if (worker.stop_reason is not None or worker.phase == "preparing"
                    or not worker.cancel_event.is_set()):
                self._log_stop(worker, worker.stop_reason or "CANCELLED")
                raise
            report = "CORRUPT"
            self._log_stop(worker, "BATCH_INVALIDATED", report)
        except (_LocalFailure, CrocError, StoreError) as exc:
            report = failure_code(exc)
            self._log_stop(worker, _safe_failure_code(exc), report)
            if isinstance(exc, CrocError) and exc.code == "CROC_RENDEZVOUS_UNREACHABLE":
                self.job_errors[worker.job_id] = exc.code
        except OSError as exc:
            no_space = exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112
            report = "NO_SPACE" if no_space else "TRANSPORT_TIMEOUT"
            self._log_stop(worker, report, report)
        finally:
            worker.phase = "awaiting_ack"
            worker.croc_code = None
            await self._store_work(held.close)
        if report is not None:
            if report == "NO_SPACE":
                self.job_errors[worker.job_id] = report
            await self._report_failure(worker.assignment_id, report)
        self.wake()

    @staticmethod
    async def _send_with_cancel(worker: Worker, operation):
        send = asyncio.create_task(operation)
        try:
            while not send.done():
                await asyncio.wait({send}, timeout=0.2)
                if worker.cancel_event.is_set() and not send.done():
                    send.cancel()
            await send
        except asyncio.CancelledError:
            if not send.done():
                send.cancel()
            await _wait_for_cleanup(send)
            if not send.cancelled():
                send.exception()
            raise

    async def _receive(self, worker: Worker, job: dict) -> None:
        segment = job["manifest"].batches[worker.batch_id]
        committed = False
        report = None
        try:
            worker.phase = "preparing"
            staging = await self._store_work(self.store.begin_receive, worker.job_id, worker.batch_id, worker.assignment_id)
            sent_at = self.clock()
            try:
                ready = await self._call("POST", f"/v1/assignments/{worker.assignment_id}/ready",
                                         key=worker.ready_key)
            except ControllerError as exc:
                self._log_stop(worker, "LEASE_WITHDRAWN" if exc.status == 410 else "READY_REJECTED")
                return
            code, remaining = ready.get("croc_code"), ready.get("lease_remaining_ms")
            if not isinstance(code, str) or type(remaining) is not int:
                return
            worker.lease_deadline = sent_at + remaining / 1000
            timeout = self._check_budget(worker, segment.size)
            adapter = self.adapters(worker.link)
            worker.phase = "downloading"
            process = await adapter.receive(
                staging, code, batch=Batch(UUID(worker.assignment_id), segment.size, segment.sha256),
                timeout=timeout, lease_deadline=worker.lease_deadline,
            )
            worker.phase = "verifying"
            sample = getattr(process, "route_sample", None)
            if ready.get("accepts_measurement") is True and sample is not None:
                measurement = {"kind": sample.kind, "elapsed_ns": sample.elapsed_ns, "measured_at": process.stopped_at}
                setup_ms = getattr(process, "setup_ms", None)
                if ready.get("accepts_setup_measurement") is True and setup_ms is not None:
                    measurement["setup_ms"] = setup_ms
                await asyncio.to_thread(self.store.commit_receive, worker.assignment_id, measurement=measurement)
            else:
                await asyncio.to_thread(self.store.commit_receive, worker.assignment_id)
            committed = True
        except asyncio.CancelledError:
            self._log_stop(worker, worker.stop_reason or "CANCELLED")
            await asyncio.to_thread(self.store.abort_receive, worker.assignment_id, state="CANCELED")
            raise
        except ControllerUnavailable:
            self._log_stop(worker, "CONTROLLER_UNAVAILABLE")
        except (_LocalFailure, CrocError, StoreError) as exc:
            report = failure_code(exc)
            self.job_errors[worker.job_id] = str(getattr(exc, "code", exc))
            self._log_stop(worker, _safe_failure_code(exc), report)
        except OSError as exc:
            report = "NO_SPACE"
            self._log_stop(worker, _safe_failure_code(exc), report)
        finally:
            self.workers.pop(worker.assignment_id, None)
            if not committed:
                with suppress(StoreError, OSError):
                    await asyncio.to_thread(self.store.abort_receive, worker.assignment_id)
        if report is not None:
            await self._report_failure(worker.assignment_id, report)
        if committed:
            self.job_errors.pop(worker.job_id, None)
            await self._maybe_publish(worker.job_id)
            await self._flush_job(worker.job_id)
            self.wake()

    async def _send(self, worker: Worker) -> None:
        report = None
        context = None
        entered = False
        try:
            job = await asyncio.to_thread(self.store.local_job, worker.job_id)
            if job is None:
                raise _LocalFailure("NO_SLOT")
            segment = job["manifest"].batches[worker.batch_id]
            timeout = self._check_budget(worker, segment.size)
            worker.phase = "preparing"
            context = self.store.tx_batch(worker.job_id, worker.batch_id, cancel_event=worker.cancel_event)
            # Collect errors before shielding. Otherwise Python 3.14 emits
            # the preparation traceback if the outer wait is cancelled.
            enter = asyncio.gather(asyncio.to_thread(context.__enter__), return_exceptions=True)
            try:
                path, = await asyncio.shield(enter)
            except asyncio.CancelledError:
                # The preparing thread outlives the cancel. Ask it to stop reading, then wait so
                # the store's hold and partial copy are released below and not left behind.
                worker.cancel_event.set()
                await _wait_for_cleanup(enter)
                entered = not isinstance(enter.result()[0], BaseException)
                raise
            if isinstance(path, BaseException):
                raise path
            entered = True
            adapter = self.adapters(worker.link)
            # Recheck after the store pinned the batch: preparing a source batch reads disk.
            timeout = self._check_budget(worker, segment.size)
            worker.phase = "sending"
            try:
                await self._send_with_cancel(worker, adapter.send(
                    path, worker.croc_code,
                    batch=Batch(UUID(worker.assignment_id), segment.size, segment.sha256),
                    timeout=timeout, lease_deadline=worker.lease_deadline,
                ))
                if self.job_errors.get(worker.job_id) in {"NO_SPACE", "CROC_RENDEZVOUS_UNREACHABLE"}:
                    self.job_errors.pop(worker.job_id)
            except asyncio.CancelledError:
                if worker.cancel_event.is_set():
                    report = "CORRUPT"
                    self._log_stop(worker, "BATCH_INVALIDATED", report)
                else:
                    raise
        except asyncio.CancelledError:
            self._log_stop(worker, worker.stop_reason or "CANCELLED")
            raise
        except (_LocalFailure, CrocError, StoreError) as exc:
            report = failure_code(exc)
            self._log_stop(worker, _safe_failure_code(exc), report)
            if isinstance(exc, CrocError) and exc.code == "CROC_RENDEZVOUS_UNREACHABLE":
                self.job_errors[worker.job_id] = exc.code
        except OSError as exc:
            report = "TRANSPORT_TIMEOUT"
            self._log_stop(worker, _safe_failure_code(exc), report)
        finally:
            # Hold this assignment through the receiver's hash check and ACK.
            # The controller can still list it as RUNNING after this send exits.
            worker.phase = "awaiting_ack"
            worker.croc_code = None
            if entered:
                leave = asyncio.ensure_future(asyncio.to_thread(context.__exit__, None, None, None))
                cancelled = await _wait_for_cleanup(leave)
                with suppress(Exception):
                    leave.result()
                if cancelled:
                    raise asyncio.CancelledError
        if report is not None:
            await self._report_failure(worker.assignment_id, report)
        self.wake()

    def _schedule_no_space_retry(self, job_id: str) -> None:
        delay = min(self._delivery_backoff.get(job_id, DELIVERY_NO_SPACE_RETRY_S / 2) * 2,
                    DELIVERY_NO_SPACE_RETRY_MAX_S)
        self._delivery_backoff[job_id] = delay
        self._delivery_retry_at[job_id] = self.clock() + delay

    def _no_space_marker(self, job_id: str) -> Path | None:
        try:
            return Path(self.store.jobs) / job_id / "delivery-no-space"
        except (TypeError, ValueError, AttributeError):
            return None

    def _restore_no_space(self, job_id: str) -> None:
        """Recover a NO_SPACE delivery error recorded before a restart."""
        if job_id in self._marker_checked or job_id in self.job_errors:
            return
        self._marker_checked.add(job_id)
        marker = self._no_space_marker(job_id)
        try:
            found = marker is not None and marker.is_file()
        except OSError:
            found = False
        if found:
            self.job_errors[job_id] = "NO_SPACE"
            self._delivery_retry_at[job_id] = self.clock() + DELIVERY_NO_SPACE_RETRY_S
            self._delivery_backoff[job_id] = DELIVERY_NO_SPACE_RETRY_S

    def _set_no_space_marker(self, job_id: str, present: bool) -> None:
        marker = self._no_space_marker(job_id)
        if marker is None:
            return
        try:
            if present:
                if marker.parent.is_dir() and not os.path.lexists(marker):
                    # Exclusive create: never write through a file or link already at this path.
                    os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600))
            else:
                marker.unlink(missing_ok=True)
        except OSError:
            pass  # Best effort: a full disk can refuse even this empty file.

    async def _recover_publishing(self, job_id: str, job):
        """Let the store settle an interrupted publication before free space is judged.

        Recovery commits an output already in place, or rolls back to PLANNED and
        reclaims the job's own staging copy, which may be what fills the volume.
        Returns the refreshed job, or None when recovery could not run (for example
        SQLite is still out of space). The store call is a no-op unless the delivery is
        PUBLISHING or a staging copy is still deferred (for example locked by Windows).
        """
        if job["delivery_state"] not in ("PLANNED", "PUBLISHING"):
            return job
        try:
            await asyncio.to_thread(self.store.recover_delivery, job_id)
        except (StoreError, OSError, sqlite3.OperationalError):
            return None
        return await asyncio.to_thread(self.store.local_job, job_id)

    async def _maybe_publish(self, job_id: str, *, automatic: bool = False) -> None:
        self._restore_no_space(job_id)
        job = await asyncio.to_thread(self.store.local_job, job_id)
        if (
            job is None or job["closed"] or job["role"] != "TARGET" or job["consent"] != "ACCEPT"
            or job["delivery_state"] not in ("PLANNED", "PUBLISHING")
            or len(job["inventory"]) != len(job["manifest"].batches)
            or job_id in self.rechecking
            or (automatic and self.clock() < self._delivery_retry_at.get(job_id, -math.inf))
        ):
            return
        if automatic and self.job_errors.get(job_id) == "NO_SPACE":
            job = await self._recover_publishing(job_id, job)
            if job is None:
                self._schedule_no_space_retry(job_id)
                return
            if job["delivery_state"] == "PLANNED":
                # Never reassemble a whole file into a volume already known to be too small.
                free = await asyncio.to_thread(free_space, Path(job["delivery_path"]).parent)
                if free is None or free < job["manifest"].size:
                    self._schedule_no_space_retry(job_id)
                    return
        with suppress(AgentError):
            await self._assemble_delivery(job_id)

    async def _assemble_delivery(self, job_id: str, destination: Path | None = None) -> Path:
        self.rechecking.add(job_id)
        try:
            saved = await asyncio.to_thread(self.store.publish_delivery, job_id, destination=destination)
        except (StoreError, OSError, ValueError, sqlite3.OperationalError) as exc:
            if isinstance(exc, sqlite3.OperationalError):
                if "disk is full" not in str(exc).lower():
                    raise
                code = "NO_SPACE"
            elif isinstance(exc, StoreError):
                code = exc.args[0]
            elif isinstance(exc, OSError) and (exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112):
                code = "NO_SPACE"
            else:
                code = "DELIVERY_NOT_AVAILABLE"
            self.job_errors[job_id] = code
            self._marker_checked.add(job_id)
            self._set_no_space_marker(job_id, code == "NO_SPACE")
            if code == "NO_SPACE":
                self._schedule_no_space_retry(job_id)
                raise AgentError(code, "Không đủ dung lượng để lưu tệp. Hãy giải phóng dung lượng và thử lại.", 507) from None
            if code == "PATH_CONFLICT":
                raise AgentError(code, "Đã có tệp cùng tên ở vị trí lưu. Hãy chọn tên khác.") from None
            raise AgentError(code, "Không lưu được tệp trong thư mục nhận.") from None
        else:
            self.job_errors.pop(job_id, None)
            self._delivery_retry_at.pop(job_id, None)
            self._delivery_backoff.pop(job_id, None)
            self._set_no_space_marker(job_id, False)
            return saved
        finally:
            self.rechecking.discard(job_id)

    async def retry_delivery(self, job_id: str, file_name: str) -> dict:
        """Publish held batches after a capacity or filename conflict."""
        invalid_name = AgentError("INVALID_FILE_NAME", "Nhập một tên tệp hợp lệ, không kèm đường dẫn.", 400)
        if file_name:
            try:
                name_bytes = len(file_name.encode("utf-8"))
            except UnicodeEncodeError:
                raise invalid_name from None
            stem = file_name.partition(".")[0].rstrip(" ")
            reserved = re.fullmatch(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])", stem, re.IGNORECASE)
            if name_bytes > 255 or "/" in file_name or "\\" in file_name or reserved \
                    or safe_file_name(file_name) != file_name:
                raise invalid_name

        self._restore_no_space(job_id)
        job = await asyncio.to_thread(self.store.local_job, job_id)
        if job is None or not self.owns_job(job):
            raise AgentError("NOT_FOUND", status=404)
        state_conflict = AgentError("STATE_CONFLICT", "Lượt nhận hiện không thể lưu lại.")
        if (not self._active(job) or job["role"] != "TARGET" or job_id in self.rechecking
                or len(job["inventory"]) != len(job["manifest"].batches)):
            raise state_conflict
        if job["delivery_state"] == "PATH_CONFLICT":
            if not file_name:
                raise invalid_name
            previous = Path(job["delivery_path"])
            destination = previous.with_name(file_name)
            if destination == previous:
                raise AgentError("PATH_CONFLICT", "Đã có tệp cùng tên ở vị trí lưu. Hãy chọn tên khác.")
        elif (not file_name and job["delivery_state"] in ("PLANNED", "PUBLISHING")
              and self.job_errors.get(job_id) == "NO_SPACE"):
            destination = None
            no_space = AgentError("NO_SPACE", "Không đủ dung lượng để lưu tệp. Hãy giải phóng dung lượng và thử lại.", 507)
            job = await self._recover_publishing(job_id, job)
            if job is None:
                raise no_space
            if job["delivery_state"] == "PLANNED":
                free = await asyncio.to_thread(free_space, Path(job["delivery_path"]).parent)
                if free is not None and free < job["manifest"].size:
                    raise no_space
        else:
            raise state_conflict
        saved = await self._assemble_delivery(job_id, destination)
        self.wake()
        return {"job_id": job_id, "location": str(saved)}

    # ---- status ----------------------------------------------------------

    async def _refresh_status(self, *, discover: bool = True) -> None:
        if discover:
            with suppress(ControllerUnavailable, ControllerError):
                self.offers = (await self._call("GET", "/v1/offers")).get("offers", [])
            with suppress(ControllerUnavailable, ControllerError):
                self.pairs = (await self._call("GET", "/v1/pairs")).get("pairs", [])
        for job in await asyncio.to_thread(self._open_jobs):
            job_id = job["job_id"]
            if job_id in self.unpublished:
                continue
            try:
                status = await self._call("GET", f"/v1/jobs/{job_id}/status")
            except ControllerUnavailable:
                return
            except ControllerError as exc:
                if exc.status == 404:
                    await self._close_missing_job(job_id)
                continue
            self._record_status(job, status)
            if status.get("state") != "OPEN":
                await self._stop_job_workers(job_id)
                await asyncio.to_thread(self.store.close_job, job_id)
            elif job["role"] == "TARGET":
                await self._maybe_publish(job_id, automatic=True)

    def _record_status(self, job: dict, status: dict) -> None:
        job_id = job["job_id"]
        self.statuses[job_id] = status
        if job["role"] == "TARGET":
            confirmations = (status.get("target") or {}).get("relay_confirmations") or []
            self.relay_confirmed[job_id] = set(confirmations)

    async def _close_missing_job(self, job_id: str) -> None:
        await self._stop_job_workers(job_id, "JOB_NOT_FOUND")
        await asyncio.to_thread(self.store.close_job, job_id)

    async def _stop_job_workers(self, job_id: str, reason: str = "JOB_STOPPED") -> None:
        """Stop a job's transfers and release their slots and store holds.

        A stopped job is not polled again (a paired target's agent stops ticking), so its
        workers cannot wait for the lease to leave the controller's snapshot.
        """
        self._job_stops[job_id] = self._job_stops.get(job_id, 0) + 1
        current = asyncio.current_task()
        tasks = []
        for worker in list(self.workers.values()):
            if worker.job_id != job_id:
                continue
            worker.stop_reason = worker.stop_reason or reason
            if worker.task is not None and worker.task is not current:
                if not worker.task.cancelling():
                    worker.task.cancel()
                tasks.append(worker.task)
        if tasks:
            await asyncio.wait(tasks)
            await asyncio.gather(*tasks, return_exceptions=True)
        for assignment_id, worker in list(self.workers.items()):
            if worker.job_id == job_id and (worker.task is None or worker.task.done()):
                del self.workers[assignment_id]

    # ---- local API actions ----------------------------------------------

    async def enroll(self, enrollment_code: str, display_name: str) -> dict:
        if self.credentials is not None:
            raise AgentError("ALREADY_ENROLLED", "Thiết bị đã ghi danh.")
        try:
            response = await asyncio.to_thread(
                self._anonymous.request, "POST", "/v1/devices/enroll",
                body={"enrollment_code": enrollment_code, "display_name": display_name}, auth=False,
            )
        except ControllerUnavailable:
            raise AgentError("CONTROLLER_UNAVAILABLE", "Không gọi được controller.", 503) from None
        except ControllerError as exc:
            raise AgentError("ENROLLMENT_FAILED", "Mã ghi danh không hợp lệ hoặc đã hết hạn.",
                             400 if exc.status < 500 else 503) from None
        body = response.body
        credentials = Credentials(body["device_id"], body["device_token"], body["display_name"])
        await asyncio.to_thread(save_credentials, self.store.root, credentials)
        self.credentials = credentials
        self.client = self._anonymous.with_token(credentials.device_token)
        self._next_heartbeat = 0
        self.wake()
        return {"device_id": credentials.device_id, "display_name": credentials.display_name}

    async def _action(self, method: str, path: str, *, body: object = None, key: str | None = None):
        try:
            return await self._call(method, path, body=body, key=key)
        except ControllerUnavailable as exc:
            raise AgentError(exc.code, "Không gọi được controller.", 503) from None
        except ControllerError as exc:
            raise AgentError(exc.code, exc.message, exc.status if exc.status < 500 else 503) from None

    async def open_pair(self) -> dict:
        result = await self._action("POST", "/v1/pairs", key=str(uuid4()))
        self.open_pair_codes[result["pair_id"]] = result
        self._next_status = 0
        return result

    async def claim_pair(self, pair_code: str) -> dict:
        result = await self._action("POST", "/v1/pairs/claim", body={"pair_code": pair_code},
                                    key=str(uuid4()))
        self._next_status = 0
        self.wake()
        return result

    async def decide_pair(self, pair_id: str, decision: str) -> dict:
        result = await self._action("POST", f"/v1/pairs/{pair_id}/decision",
                                    body={"decision": decision}, key=str(uuid4()))
        self.open_pair_codes.pop(pair_id, None)
        self._next_status = 0
        self.wake()
        return result

    async def create_job(self, source: Path | StagedUpload, target_device_ids: list[str]) -> dict:
        if self.credentials is None:
            raise AgentError("NOT_ENROLLED", "Ghi danh thiết bị trước.")
        job_id = str(uuid4())
        targets = list(target_device_ids)
        try:
            await self.prepare_publication(job_id, targets)
            manifest = await asyncio.to_thread(
                self.store.import_source, job_id, self.credentials.device_id, source,
                max_bytes=self.max_source_bytes, piece_size=self.piece_size, batch_size=self.batch_size,
            )
        except (StoreError, ValueError, OSError, sqlite3.OperationalError) as exc:
            if isinstance(exc, sqlite3.OperationalError):
                if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL:
                    raise
                code = "NO_SPACE"
            elif isinstance(exc, OSError) and (
                exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112
            ):
                code = "NO_SPACE"
            else:
                code = exc.args[0] if isinstance(exc, StoreError) else "SOURCE_NOT_AVAILABLE"
            self.discard_publication(job_id)
            if code == "NO_SPACE":
                raise AgentError(code, "Không đủ chỗ để nhập tệp.", 507) from None
            raise AgentError(code, "Không đọc được tệp nguồn.", 400) from None
        self.unpublished[job_id] = {
            "job_id": job_id, "manifest": json.loads(manifest.to_json()),
            "target_device_ids": targets,
        }
        await self._publish(job_id)
        return {"job_id": job_id, "published": job_id not in self.unpublished}

    async def prepare_publication(self, job_id: str, target_ids: list[str]) -> None:
        if self._publication_dir is not None:
            await asyncio.to_thread(self._write_publication, job_id, {"target_device_ids": target_ids})

    def discard_publication(self, job_id: str) -> None:
        directory = self._publication_dir
        if directory is not None:
            try:
                (directory / f"{job_id}.json").unlink()
            except FileNotFoundError:
                return
            sync_directory(directory)

    def _write_publication(self, job_id: str, record: dict) -> None:
        write_private_json(self._publication_dir / f"{job_id}.json", record)
        sync_directory(self.store.root)

    def _restore_publications(self) -> None:
        directory = self._publication_dir
        if directory is None or self.credentials is None:
            return
        try:
            check_path(directory, directory=True)
            entries = sorted(directory.iterdir())
        except FileNotFoundError:
            return
        for path in entries:
            job_id = path.stem
            if path.suffix != ".json" or not is_uuid4(job_id):
                continue
            job = self.store.local_job(job_id)
            if job is None:
                self.discard_publication(job_id)
                continue
            if job["role"] != "SOURCE" or job["source_device_id"] != self.credentials.device_id:
                continue
            try:
                target_ids = self._read_publication(path)
            except (ValueError, OSError):
                if not job["closed"]:
                    # Keep the job pending when its exact request cannot be recovered.
                    self.unpublished[job_id] = None
                    self.job_errors[job_id] = "PUBLICATION_NOT_AVAILABLE"
                continue
            if target_ids is None:
                self.store.close_job(job_id)
                self._publication_cancels.add(job_id)
                self.statuses[job_id] = {"state": "CANCELED"}
            elif job["closed"]:
                self.discard_publication(job_id)
            else:
                self.unpublished[job_id] = {
                    "job_id": job_id, "manifest": json.loads(job["manifest"].to_json()),
                    "target_device_ids": target_ids,
                }

    @staticmethod
    def _read_publication(path: Path) -> list[str] | None:
        check_path(path)
        record = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(record, dict):
            if record.keys() == {"cancel"} and record["cancel"] is True:
                return None
            targets = record.get("target_device_ids")
            if record.keys() == {"target_device_ids"} and isinstance(targets, list) and all(map(is_uuid4, targets)):
                return targets
        raise ValueError("Invalid source publication record")

    async def _publish(self, job_id: str) -> None:
        # Creation from the API and retries from the agent loop share this queue.
        async with self._publication_lock:
            body = self.unpublished.get(job_id)
            if body is None:
                return
            try:
                await self._call("POST", "/v1/jobs", body=body, key=job_id)
            except ControllerUnavailable:
                self.job_errors[job_id] = "CONTROLLER_UNAVAILABLE"
                return
            except ControllerError as exc:
                if exc.retryable:
                    self.job_errors[job_id] = exc.code
                    return
                await asyncio.to_thread(self.store.close_job, job_id)
                if self._publication_dir is not None:
                    await asyncio.to_thread(self.discard_publication, job_id)
                del self.unpublished[job_id]
                raise AgentError(exc.code, exc.message or "Controller từ chối tạo lượt gửi.", exc.status) from None
            await asyncio.to_thread(self.store.announce, job_id)
            if self._publication_dir is not None:
                await asyncio.to_thread(self.discard_publication, job_id)
            del self.unpublished[job_id]
            self.job_errors.pop(job_id, None)
            self._next_status = 0
            self.wake()

    async def _publish_pending(self) -> None:
        for job_id in tuple(self._publication_cancels):
            async with self._publication_lock:
                await self._finish_publication_cancel(job_id)
        for job_id in list(self.unpublished):
            with suppress(AgentError):
                await self._publish(job_id)

    async def _record_publication_cancel(self, job_id: str) -> None:
        await asyncio.to_thread(self._write_publication, job_id, {"cancel": True})
        del self.unpublished[job_id]
        self._publication_cancels.add(job_id)
        self.statuses[job_id] = {"state": "CANCELED"}
        self.wake()

    async def _finish_publication_cancel(self, job_id: str) -> None:
        if job_id not in self._publication_cancels:
            return
        await asyncio.to_thread(self.store.close_job, job_id)
        try:
            result = await self._call("POST", f"/v1/jobs/{job_id}/cancel", key=job_id)
        except ControllerUnavailable:
            return
        except ControllerError as exc:
            # The creation may never have committed, or the job may be terminal.
            if exc.status not in (404, 409):
                self.job_errors[job_id] = exc.code
                return
        else:
            self.statuses[job_id] = result
        await asyncio.to_thread(self.discard_publication, job_id)
        self._publication_cancels.discard(job_id)
        self.job_errors.pop(job_id, None)

    async def decide_offer(self, offer_id: str, decision: str, allow_forward: bool,
                           advance_relay: bool = False) -> dict:
        if decision == "DECLINE":
            result = await self._action("POST", f"/v1/offers/{offer_id}/decision",
                                        body={"decision": "DECLINE"}, key=str(uuid4()))
            self._next_status = 0
            return result
        if decision != "ACCEPT" or not isinstance(allow_forward, bool) or not isinstance(advance_relay, bool):
            raise AgentError("INVALID_REQUEST", status=400)
        try:
            response = await self._call("GET", f"/v1/offers/{offer_id}", raw=True)
        except ControllerUnavailable as exc:
            raise AgentError(exc.code, "Không gọi được controller.", 503) from None
        except ControllerError as exc:
            raise AgentError(exc.code, exc.message, exc.status if exc.status < 500 else 503) from None
        try:
            verified = verify_offer_manifest(response.raw)
        except OfferManifestError as exc:
            raise AgentError(exc.code, "Manifest của lượt gửi không hợp lệ.", 409) from None
        offer = response.body
        if offer.get("state") != "PENDING" or offer.get("offer_id") != offer_id:
            raise AgentError("STATE_CONFLICT", "Lượt gửi không còn chờ quyết định.")
        job_id, source_id = offer.get("job_id"), offer.get("source_device_id")
        if not is_uuid4(job_id) or not is_uuid4(source_id):
            raise AgentError("INVALID_OFFER_PAYLOAD", status=409)
        existing = await asyncio.to_thread(self.store.local_job, job_id)
        if existing is not None and existing["consent"] == "ACCEPT":
            key = existing["consent_request_key"]
            allow_forward = existing["allow_forward"]
            advance_relay = existing["advance_relay"]
            destination = Path(existing["delivery_path"])
        elif existing is not None:
            raise AgentError("STATE_CONFLICT", "Lượt gửi đã có quyết định khác trên máy này.")
        else:
            key = str(uuid4())
        try:
            if existing is None:
                directory = self._download_directory()
                space = await asyncio.to_thread(receive_space, verified.manifest.size, self.store.jobs, directory)
                if space is None:
                    raise AgentError("NO_SPACE", "Không kiểm tra được dung lượng trống để nhận tệp.", 507)
                if not space["sufficient"]:
                    raise AgentError("NO_SPACE", "Không đủ dung lượng trống để nhận tệp.", 507)
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                destination = free_destination(directory, verified.manifest.name)
            await asyncio.to_thread(
                self.store.register_target, job_id, source_id, offer_id, verified.manifest, destination,
                consent_request_key=key, allow_forward=allow_forward, advance_relay=advance_relay,
            )
        except (StoreError, ValueError, OSError) as exc:
            code = exc.args[0] if isinstance(exc, StoreError) else "DESTINATION_UNAVAILABLE"
            raise AgentError(code, "Không chuẩn bị được vị trí lưu.", 409) from None
        try:
            result = await self._action(
                "POST", f"/v1/offers/{offer_id}/decision", key=key,
                body=offer_acceptance(verified.manifest_sha256, allow_forward, advance_relay),
            )
        except AgentError as exc:
            if exc.status in (404, 409, 410):
                await asyncio.to_thread(self.store.withdraw_target, job_id)
            raise
        await asyncio.to_thread(self.store.announce, job_id)
        await self._maybe_publish(job_id)
        self._next_status = 0
        self.wake()
        return result

    def _download_directory(self) -> Path:
        if self.download_dir is not None:
            return self.download_dir
        downloads = Path.home() / "Downloads"
        return downloads if downloads.is_dir() else self.store.root / "received"

    async def _offer_space(self, size: int) -> dict | None:
        return await asyncio.to_thread(receive_space, size, self.store.jobs, self._download_directory())

    async def confirm_relay(self, offer_id: str, relay_profile: str) -> dict:
        """Send this target's own confirmation that a relay may carry its missing batches."""
        job = await asyncio.to_thread(self.store.local_job_for_offer, offer_id)
        if job is None or not self.owns_job(job) or job["consent"] != "ACCEPT" or job["closed"]:
            raise AgentError("STATE_CONFLICT", "Lượt nhận không còn hiệu lực trên máy này.")
        proposal = ((self.statuses.get(job["job_id"]) or {}).get("target") or {}).get("relay_proposal")
        if not proposal or proposal.get("relay_profile") != relay_profile:
            raise AgentError("STALE_RELAY_PROPOSAL", "Đề nghị chuyển đường truyền đã thay đổi.")
        result = await self._action("POST", f"/v1/offers/{offer_id}/relay-consent",
                                    body={"relay_profile": relay_profile}, key=str(uuid4()))
        self.relay_confirmed.setdefault(job["job_id"], set()).add(relay_profile)
        self._next_status = 0
        self.wake()
        return result

    async def withdraw_offer(self, offer_id: str) -> dict:
        job = await asyncio.to_thread(self.store.local_job_for_offer, offer_id)
        if job is not None and self.owns_job(job) and job["consent"] == "ACCEPT" and not job["closed"]:
            # Block local RX/TX before telling the controller.
            await asyncio.to_thread(self.store.withdraw_target, job["job_id"])
            await self._stop_job_workers(job["job_id"], "TARGET_WITHDREW")
        result = await self._action("POST", f"/v1/offers/{offer_id}/withdraw", key=str(uuid4()))
        self._next_status = 0
        self.wake()
        return result

    async def cancel_job(self, job_id: str) -> dict:
        async with self._publication_lock:
            if job_id in self.unpublished:
                if self._publication_dir is None:
                    await asyncio.to_thread(self.store.close_job, job_id)
                    del self.unpublished[job_id]
                    return {"job_id": job_id, "state": "CANCELED"}
                record = asyncio.create_task(self._record_publication_cancel(job_id))
                try:
                    await asyncio.shield(record)
                except asyncio.CancelledError:
                    # Keep the lock until the in-memory queue matches the disk.
                    await record
                    raise
                except OSError:
                    raise AgentError("PUBLICATION_NOT_AVAILABLE", "Không lưu được yêu cầu hủy lượt gửi.", 503) from None
            if job_id in self._publication_cancels:
                await self._finish_publication_cancel(job_id)
                return {"job_id": job_id, "state": "CANCELED"}
        result = await self._action("POST", f"/v1/jobs/{job_id}/cancel", key=str(uuid4()))
        await self._stop_job_workers(job_id, "USER_CANCELLED")
        await asyncio.to_thread(self.store.close_job, job_id)
        # The closed job is no longer polled, so keep the controller's answer for the UI.
        if isinstance(result, dict) and result.get("state"):
            self.statuses[job_id] = {**self.statuses.get(job_id, {}), **result}
        self._next_status = 0
        return result

    # ---- snapshot for the UI --------------------------------------------

    async def snapshot(self) -> dict:
        """Build the view the loopback UI renders. It never includes tokens or Croc codes."""
        jobs = await asyncio.to_thread(self.store.list_jobs, include_all_open=True)
        jobs = [job for job in jobs if self.owns_job(job)]
        local_offers = {job["offer_id"]: job for job in jobs if job["offer_id"]}
        offers = []
        for offer in self.offers:
            if offer.get("state") not in ("PENDING", "ACCEPTED"):
                continue
            local = local_offers.get(offer.get("offer_id"))
            accepted_here = local is not None and local["consent"] == "ACCEPT"
            space = await self._offer_space(offer.get("size")) if offer["state"] == "PENDING" else None
            offers.append({
                "offer_id": offer.get("offer_id"), "source_name": offer.get("source_display_name"),
                "file_name": offer.get("file_name"), "size_bytes": offer.get("size"),
                "expires_at": offer.get("expires_at"),
                "save_location": local["delivery_path"] if local is not None else None,
                "reason": None, "state": offer.get("state"), "ui": "idle",
                "allow_forward": bool(local["allow_forward"]) if local is not None else False,
                "advance_relay": bool(local and local["advance_relay"]),
                "can_act": offer.get("state") == "PENDING" or accepted_here,
                "space": space,
            })
        return {
            "device": {
                "enrolled": self.credentials is not None,
                "device_id": self.credentials.device_id if self.credentials else None,
                "display_name": (self.credentials.display_name if self.credentials
                                 else self.default_display_name),
                "controller": "online" if self.online else "offline",
                "error": self.last_error,
                "rx_slots": self.rx_slots, "tx_slots": self.tx_slots,
                "rx_active": self.rx_slots - self._free("RX"),
                "tx_active": self.tx_slots - self._free("TX"),
                "links": sorted(self.budgets),
            },
            "pairs": [self._pair_view(pair) for pair in self.pairs],
            "offers": offers,
            "jobs": [self._job_view(job) for job in jobs if not job["closed"] or job["job_id"] in self.statuses],
        }

    def _pair_view(self, pair: dict) -> dict:
        view = {key: pair.get(key) for key in ("pair_id", "state", "expires_at", "comparison_code",
                                               "peer_device_id")}
        mine = self.credentials.device_id if self.credentials else None
        for side in ("initiator", "claimant"):
            participant = pair.get(side)
            if isinstance(participant, dict) and participant.get("device_id") != mine:
                view["peer_name"] = participant.get("display_name")
            if isinstance(participant, dict) and participant.get("device_id") == mine:
                view["confirmed_by_me"] = participant.get("confirmed_at") is not None
        opened = self.open_pair_codes.get(pair.get("pair_id"))
        if opened is not None and pair.get("state") == "OPEN":
            view["pair_code"] = opened.get("pair_code")
        return view

    def _target_view(self, job_id: str, total: int, target: dict, *, closed: bool = False) -> dict:
        """Progress of one target as the source sees it, kept apart from the others."""
        verified = bool(target.get("receipt"))
        state = target.get("state")
        if closed and state in ("PENDING", "ACCEPTED"):
            # A stale answer from before the job closed; the target can no longer act on it.
            state = "CLOSED"
        if closed:
            # Connection state only matters while the job can still move.
            connection = "ok"
        elif not self.online:
            connection = "controller_offline"
        elif target.get("connection") == "OFFLINE":
            connection = "peer_offline"
        else:
            connection = "ok"
        shown = min(target.get("verified_bytes", 0), total)
        rate = self._rates.observe(
            (job_id, target.get("device_id")), shown, total, self.clock(),
            live=connection == "ok" and not closed and state in ("PENDING", "ACCEPTED"), complete=verified)
        return {
            "device_id": target.get("device_id"), "device_name": target.get("display_name"),
            "state": state, "relay": target.get("relay"),
            "progress": {
                "job_id": job_id, "total_bytes": total, **rate,
                "verified_bytes": shown, "activity": [],
                "connection": connection, "rechecking": False,
                "receipt": "sent" if verified else "pending", "file_verified": verified, "location": None,
                "eta": None, "outcome": "complete" if verified else (
                    "open" if state in ("PENDING", "ACCEPTED") else "closed"),
            },
        }

    def _job_view(self, job: dict) -> dict:
        job_id = job["job_id"]
        manifest = job["manifest"]
        status = self.statuses.get(job_id, {})
        activity = []
        for worker in self.workers.values():
            if worker.job_id != job_id:
                continue
            if worker.role == "RX":
                activity.append("verifying" if worker.phase == "verifying" else "downloading")
            elif job["role"] == "TARGET" and worker.phase == "sending":
                activity.append("forwarding")
        if job_id in self.rechecking and job["delivery_state"] in ("PLANNED", "PUBLISHING") \
                and len(job["inventory"]) == len(manifest.batches):
            activity.append("assembling")
        state = status.get("state", "OPEN")
        if job["closed"] and state == "OPEN":
            # The job closed locally before a final status arrived; never show it as open.
            state = "CLOSED"
        if job["role"] == "TARGET":
            mine = status.get("target") or {}
            receipt = "sent" if mine.get("receipt") else "pending"
            file_verified = job["delivery_state"] == "PUBLISHED"
            verified_bytes = job["verified_bytes"]
            outcome = "complete" if receipt == "sent" and file_verified else (
                "open" if state == "OPEN" else "closed")
            results = None
        else:
            targets = status.get("targets") or []
            receipt = "sent" if targets and all(target.get("receipt") for target in targets) else "pending"
            file_verified = receipt == "sent"
            verified_bytes = min((target.get("verified_bytes", 0) for target in targets), default=0)
            outcome = {"OPEN": "open", "COMPLETE": "complete"}.get(state)
            if outcome is None:
                if any(target.get("receipt") for target in targets):
                    outcome = "partial"
                else:
                    outcome = "canceled" if state == "CANCELED" else "no_delivery"
            results = [{
                "device_name": target.get("display_name"), "file_verified": bool(target.get("receipt")),
                **({} if target.get("receipt") else {"reason": target.get("state")}),
            } for target in targets]
        missing = len(job["inventory"]) < len(manifest.batches)
        if job["closed"]:
            connection = "ok"
        elif not self.online:
            connection = "controller_offline"
        elif job["role"] == "SOURCE" and any(target.get("connection") == "OFFLINE"
                                             for target in status.get("targets") or []):
            connection = "peer_offline"
        elif job["role"] == "TARGET" and missing and state == "OPEN" and not activity \
                and job["consent"] == "ACCEPT":
            since = self._waiting_since.setdefault(job_id, self.clock())
            connection = "waiting_source" if self.clock() - since >= WAITING_SOURCE_AFTER_S else "ok"
        else:
            self._waiting_since.pop(job_id, None)
            connection = "ok"
        shown_bytes = min(verified_bytes, manifest.size)
        rate = self._rates.observe(
            (job_id, None), shown_bytes, manifest.size, self.clock(),
            live=connection == "ok" and not job["closed"] and state == "OPEN", complete=file_verified)
        progress = {
            "job_id": job_id, "total_bytes": manifest.size, **rate,
            "verified_bytes": shown_bytes, "activity": activity,
            "connection": connection, "rechecking": job_id in self.rechecking, "receipt": receipt,
            "file_verified": file_verified, "location": job["delivery_path"] if file_verified else None,
            "eta": None, "outcome": outcome,
        }
        if results is not None and outcome == "partial":
            progress["recipient_results"] = results
        extra = {}
        if job["role"] == "TARGET":
            self._restore_no_space(job_id)
        error = self.job_errors.get(job_id)
        if state == "OPEN" and connection == "controller_offline" and self.last_error == DerpUnavailable.code:
            error = DerpUnavailable.code
        elif state != "OPEN" and error == "CROC_RENDEZVOUS_UNREACHABLE":
            error = None
        if job["role"] == "TARGET":
            target_status = status.get("target") or {}
            proposal = target_status.get("relay_proposal")
            visible = job["consent"] == "ACCEPT" and state == "OPEN"
            extra["relay_proposal"] = proposal if visible else None
            # One stable ID per invitation wave lets the UI notify exactly once (issue #179).
            extra["relay_invitation_id"] = target_status.get("relay_invitation_id") if visible and proposal else None
            extra["offer_id"] = job["offer_id"]
            path_conflict = job["delivery_state"] == "PATH_CONFLICT"
            no_space = error == "NO_SPACE" and job["delivery_state"] in ("PLANNED", "PUBLISHING")
            extra["can_retry_delivery"] = (path_conflict or no_space) and not missing and self._active(job) \
                and state == "OPEN"
            if path_conflict:
                error = "PATH_CONFLICT"
            elif file_verified and error in ("PATH_CONFLICT", "NO_SPACE"):
                error = None
        else:
            extra["targets"] = [self._target_view(job_id, manifest.size, target, closed=job["closed"])
                                for target in status.get("targets") or []]
        return {**extra,
            "job_id": job_id, "role": job["role"], "file_name": manifest.name,
            "scheduler": status.get("scheduler"),
            **({"scheduler_note": status["scheduler_note"]}
               if isinstance(status.get("scheduler_note"), str) and status["scheduler_note"] else {}),
            "state": state if job_id not in self.unpublished else "UNPUBLISHED",
            "consent": job["consent"], "allow_forward": job["allow_forward"],
            "error": error, "progress": progress,
        }
