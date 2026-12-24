"""Issue #155 transport lifecycle regressions.

(1) Cancelling a job while its batch is being forwarded releases the TX slot and the
    store's hold, even when no later assignment poll runs for that job.
(2) Cancelling during TX batch preparation waits for the preparing thread and leaves
    no staging, no store hold and no worker; the verified batch stays.
(3) A stopped or failed transfer logs a safe reason code before any stall policy
    changes. Logs carry no Croc code or local path.

Samples are synthetic. No Croc binary, controller or network is used.
"""

import asyncio
import logging
import shutil
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from ratatoss.agent import NodeAgent, Worker
from ratatoss.manifest import build_manifest
from ratatoss.node_config import LinkBudget
from ratatoss.paired_node import SESSION_SLOTS, PairedNode
from ratatoss.store import NodeStore
from ratatoss.transport import CrocError

PAYLOAD = b"abcdefghij"
PIECE, BATCH = 3, 6
LINK = "direct"
SESSION_CODE = "synthetic-session-code"
BUDGET = LinkBudget(1_000_000, 30_000, 5_000, 10_000, 180_000)
LEASE_MS = 170_000
WAIT_S = 5


class FakeClient:
    def __init__(self):
        self.calls = []
        self.assignments = []

    def request(self, method, path, *, body=None, key=None):
        self.calls.append((method, path, body))
        if path.endswith("/ready"):
            return SimpleNamespace(body={"croc_code": SESSION_CODE, "lease_remaining_ms": LEASE_MS})
        if path == "/v1/devices/me/assignments":
            return SimpleNamespace(body={"assignments": self.assignments})
        return SimpleNamespace(body={})

    def failures(self):
        return [body["code"] for method, path, body in self.calls if path.endswith("/fail")]


class FakeAdapter:
    """Blocks a send until cancelled, or raises a prepared error."""

    def __init__(self):
        self.started = asyncio.Event()
        self.sends = 0
        self.block = True
        self.error = None
        self.before_error = None

    async def _run(self):
        self.started.set()
        if self.error is not None:
            if self.before_error is not None:
                self.before_error()
            raise self.error
        if self.block:
            await asyncio.Event().wait()

    async def send(self, path, code, *, batch, timeout, lease_deadline):
        self.sends += 1
        await self._run()

    async def receive(self, path, code, *, batch, timeout, lease_deadline):
        await self._run()


class TransportLifecycle(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent / f".tmp-issue155-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.sample = self.root / "sample.bin"
        self.sample.write_bytes(PAYLOAD)
        (self.root / "downloads").mkdir()
        self.manifest = build_manifest(self.sample, piece_size=PIECE, batch_size=BATCH)
        self.store = NodeStore(self.root / "node")
        self.addCleanup(self.store.close)
        self.now = [1_000.0]

    def make_agent(self, adapter):
        agent = NodeAgent(
            self.store, None, adapters=lambda _link: adapter, budgets={LINK: BUDGET},
            max_source_bytes=1 << 20, piece_size=PIECE, batch_size=BATCH,
            load_saved_credentials=False, clock=lambda: self.now[0],
        )
        agent.client = FakeClient()
        return agent

    def forwarding_target(self):
        job_id = str(uuid4())
        self.store.register_target(job_id, str(uuid4()), str(uuid4()), self.manifest,
                                   self.root / "downloads" / "sample.bin",
                                   consent_request_key=str(uuid4()), allow_forward=True)
        assignment = str(uuid4())
        self.store.begin_receive(job_id, 0, assignment).write_bytes(PAYLOAD[:BATCH])
        self.store.commit_receive(assignment)
        return job_id

    def source_job(self):
        job_id = str(uuid4())
        self.store.import_source(job_id, str(uuid4()), self.sample, max_bytes=1 << 20,
                                 piece_size=PIECE, batch_size=BATCH)
        return job_id

    def start_tx(self, agent, job_id, batch_id=0):
        worker = Worker(str(uuid4()), "TX", job_id, batch_id, LINK)
        agent.workers[worker.assignment_id] = worker
        agent._update_worker(worker, {"state": "RUNNING", "croc_code": SESSION_CODE,
                                      "lease_remaining_ms": LEASE_MS}, self.now[0])
        self.assertIsNotNone(worker.task)
        return worker

    def available(self, job_id):
        """Verified batches of a job, open or closed."""
        with self.store._db() as db:
            return self.store._inventory(db, job_id)

    def residue(self, job_id):
        return sorted(path.name for path in (self.store.jobs / job_id).iterdir() if path.name.startswith("tx-"))

    def assertSafeLogs(self, output):
        text = "\n".join(output)
        self.assertNotIn(SESSION_CODE, text)
        self.assertNotIn(str(self.root), text)

    # (1) -----------------------------------------------------------------

    def test_cancel_mid_forward_releases_tx_slot_and_store_hold(self):
        async def run():
            adapter = FakeAdapter()
            agent = self.make_agent(adapter)
            job_id = self.forwarding_target()
            batch = self.store.jobs / job_id / "batch-0.bin"
            worker = self.start_tx(agent, job_id)
            await asyncio.wait_for(adapter.started.wait(), WAIT_S)
            self.assertEqual(agent._free("TX"), 0)

            # Same order as cancel_job() and _refresh_status() on a closed job. A paired
            # target agent is not polled again once its job closes.
            await agent._stop_job_workers(job_id)
            await asyncio.to_thread(self.store.close_job, job_id)
            await asyncio.wait({worker.task}, timeout=WAIT_S)

            self.assertTrue(worker.task.done())
            self.assertEqual(agent.workers, {}, "a stopped job's TX worker still holds a slot")
            self.assertEqual(agent._free("TX"), 1)
            node = SimpleNamespace(agents=lambda: (agent,))
            self.assertEqual(PairedNode.free_slots(node, "TX"), SESSION_SLOTS)
            self.assertEqual(self.store._active_tx, {})
            self.assertEqual(self.residue(job_id), [])
            self.assertEqual(batch.read_bytes(), PAYLOAD[:BATCH])
            self.assertEqual(self.available(job_id), (0,))

            # Another job sends without a restart.
            adapter.started = asyncio.Event()
            adapter.block = False
            other = self.source_job()
            next_worker = self.start_tx(agent, other)
            await asyncio.wait({next_worker.task}, timeout=WAIT_S)
            self.assertEqual(adapter.sends, 2)
            self.assertEqual(self.residue(other), [])

        asyncio.run(run())

    def test_cancel_grouped_forward_releases_both_pins(self):
        async def run():
            adapter = FakeAdapter()

            async def send_batches(items, _code, **_kwargs):
                self.assertEqual(len(items), 2)
                await adapter._run()

            adapter.send_batches = send_batches
            agent = self.make_agent(adapter)
            job_id = self.forwarding_target()
            second = str(uuid4())
            self.store.begin_receive(job_id, 1, second).write_bytes(PAYLOAD[BATCH:])
            self.store.commit_receive(second)
            leader = str(uuid4())
            worker = Worker(leader, "TX", job_id, 0, LINK,
                            batches=((leader, 0), (str(uuid4()), 1)))
            agent.workers[leader] = worker
            agent._update_worker(worker, {"state": "RUNNING", "croc_code": SESSION_CODE,
                                          "lease_remaining_ms": LEASE_MS}, self.now[0])
            try:
                await asyncio.wait_for(adapter.started.wait(), WAIT_S)
                self.assertEqual(len(self.store._active_tx), 2)
                with self.assertLogs("ratatoss.agent", level="WARNING") as log:
                    await agent._stop_job_workers(job_id)
                self.assertIn("reason=JOB_STOPPED", "\n".join(log.output))
                self.assertSafeLogs(log.output)
                self.assertEqual(agent._free("TX"), 1)
                self.assertEqual(self.store._active_tx, {})
                self.assertEqual(self.residue(job_id), [])
                self.assertEqual(self.available(job_id), (0, 1))
            finally:
                await agent._stop_job_workers(job_id)

        asyncio.run(run())

    # (2) -----------------------------------------------------------------

    def test_cancel_during_batch_preparation_leaves_no_residue(self):
        gate, started, finished = threading.Event(), threading.Event(), threading.Event()
        original = self.store._read_blocks

        def gated(incoming, size):
            try:
                blocks = b"".join(original(incoming, size))
                started.set()
                yield blocks[:size // 2]
                gate.wait(WAIT_S)
                yield blocks[size // 2:]
            finally:
                finished.set()

        async def run():
            adapter = FakeAdapter()
            agent = self.make_agent(adapter)
            job_id = self.source_job()
            snapshot = (self.store.jobs / job_id / "source.bin").read_bytes()
            loop_errors = []
            asyncio.get_running_loop().set_exception_handler(lambda _, context: loop_errors.append(context))
            self.store._read_blocks = gated
            worker = self.start_tx(agent, job_id)
            self.assertTrue(await asyncio.to_thread(started.wait, WAIT_S))

            stopper = asyncio.create_task(agent._stop_job_workers(job_id))
            await asyncio.sleep(0.05)
            gate.set()
            await asyncio.wait_for(stopper, WAIT_S)
            self.assertTrue(finished.is_set(), "the worker stopped before its preparation thread")
            await asyncio.to_thread(self.store.close_job, job_id)

            self.assertTrue(worker.task.done())
            self.assertEqual(agent.workers, {})
            self.assertEqual(adapter.sends, 0)
            self.assertEqual(self.store._active_tx, {})
            self.assertEqual(self.residue(job_id), [])
            self.assertEqual(self.available(job_id), (0, 1))
            self.assertEqual((self.store.jobs / job_id / "source.bin").read_bytes(), snapshot)
            self.assertFalse(loop_errors, "Cancelled preparation emitted an unhandled exception")

        asyncio.run(run())

    def test_cancel_during_group_preparation_skips_remaining_batches(self):
        entered, resume = threading.Event(), threading.Event()
        read_sizes = []
        read_blocks = self.store._read_blocks

        def gated(incoming, size):
            read_sizes.append(size)
            if len(read_sizes) == 1:
                entered.set()
                if not resume.wait(WAIT_S):
                    raise TimeoutError("Test did not resume the first batch")
            yield from read_blocks(incoming, size)

        async def run():
            adapter = FakeAdapter()
            agent = self.make_agent(adapter)
            job_id = self.source_job()
            self.store._read_blocks = gated
            leader = str(uuid4())
            worker = Worker(leader, "TX", job_id, 0, LINK,
                            batches=((leader, 0), (str(uuid4()), 1)))
            agent.workers[leader] = worker
            agent._update_worker(worker, {"state": "RUNNING", "croc_code": SESSION_CODE,
                                          "lease_remaining_ms": LEASE_MS}, self.now[0])
            stopper = None
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, WAIT_S))
                with self.assertLogs("ratatoss.agent", level="WARNING") as logs:
                    stopper = asyncio.create_task(agent._stop_job_workers(job_id))
                    async with asyncio.timeout(WAIT_S):
                        while not worker.task.cancelling():
                            await asyncio.sleep(0)
                    # Let the cancellation handler signal the still-blocked thread.
                    await asyncio.sleep(0)
                    resume.set()
                    await asyncio.wait_for(stopper, WAIT_S)
                self.assertEqual(read_sizes, [BATCH])
                self.assertIn("reason=JOB_STOPPED", "\n".join(logs.output))
                self.assertSafeLogs(logs.output)
                self.assertEqual(agent.client.failures(), [])
                self.assertEqual(agent._free("TX"), 1)
                self.assertEqual(self.store._active_tx, {})
                self.assertEqual(self.residue(job_id), [])
                self.assertEqual(self.available(job_id), (0, 1))
            finally:
                resume.set()
                if stopper is not None:
                    await stopper
                await agent._stop_job_workers(job_id)

        asyncio.run(run())

    def test_lease_withdrawn_during_preparation_releases_store_hold(self):
        gate, started = threading.Event(), threading.Event()
        original = self.store._read_blocks

        def gated(incoming, size):
            started.set()
            gate.wait(WAIT_S)
            yield from original(incoming, size)

        async def run():
            adapter = FakeAdapter()
            agent = self.make_agent(adapter)
            job_id = self.source_job()
            self.store._read_blocks = gated
            worker = self.start_tx(agent, job_id)
            self.assertTrue(await asyncio.to_thread(started.wait, WAIT_S))

            agent.client.assignments = []  # The lease left the controller's snapshot.
            with self.assertLogs("ratatoss.agent", logging.INFO) as logs:
                await agent._poll_assignments()
                await asyncio.sleep(0.05)
                gate.set()
                await asyncio.wait({worker.task}, timeout=WAIT_S)
                # Let a preparation thread the worker left behind finish, if any.
                await asyncio.sleep(0.2)
                self.assertTrue(worker.task.done())
                self.assertEqual(self.store._active_tx, {}, "the store still holds the cancelled batch")
                self.assertEqual(self.residue(job_id), [])
                self.assertEqual(adapter.sends, 0)
                self.assertEqual(self.available(job_id), (0, 1))
            self.assertTrue(any("LEASE_WITHDRAWN" in line for line in logs.output), logs.output)
            self.assertSafeLogs(logs.output)

        asyncio.run(run())

    def test_withdrawal_during_assignment_poll_leaves_no_tx_worker(self):
        # A withdrawn target's agent is not polled again, so a TX worker registered
        # from the job snapshot read before the withdrawal would hold the Node's
        # only TX slot until restart.
        gate, entered = threading.Event(), threading.Event()
        original = self.store.local_job

        async def run():
            agent = self.make_agent(FakeAdapter())
            job_id = self.forwarding_target()
            agent.reconciled.add(job_id)

            def stale_read(requested):
                job = original(requested)
                if requested == job_id and not entered.is_set():
                    entered.set()
                    gate.wait(WAIT_S)
                return job

            self.store.local_job = stale_read
            assignment = {
                "assignment_id": str(uuid4()), "role": "TX", "job_id": job_id, "batch_id": 0,
                "relay_profile": LINK, "state": "OFFERED",
                "manifest_sha256": self.manifest.manifest_sha256(),
            }
            accepting = asyncio.create_task(agent._accept_assignment(assignment, self.now[0]))
            self.assertTrue(await asyncio.to_thread(entered.wait, WAIT_S))

            # Same order as PairedNode._send_withdrawal under the consent lock.
            await asyncio.to_thread(self.store.withdraw_target, job_id)
            await agent._stop_job_workers(job_id)
            gate.set()
            await asyncio.wait_for(accepting, WAIT_S)

            self.assertEqual(agent.workers, {}, "a withdrawn job's TX worker still holds a slot")
            node = SimpleNamespace(agents=lambda: (agent,))
            self.assertEqual(PairedNode.free_slots(node, "TX"), SESSION_SLOTS)
            self.assertIn("NO_SLOT", agent.client.failures())

        asyncio.run(run())

    # (3) -----------------------------------------------------------------

    def test_tx_failure_logs_detail_and_reported_code(self):
        async def run():
            adapter = FakeAdapter()
            adapter.error = CrocError("CROC_EXIT_NONZERO")
            agent = self.make_agent(adapter)
            job_id = self.source_job()
            with self.assertLogs("ratatoss.agent", logging.INFO) as logs:
                worker = self.start_tx(agent, job_id)
                await asyncio.wait({worker.task}, timeout=WAIT_S)
            self.assertEqual(agent.client.failures(), ["TRANSPORT_TIMEOUT"])
            line = next(line for line in logs.output if "CROC_EXIT_NONZERO" in line)
            self.assertIn("report=TRANSPORT_TIMEOUT", line)
            self.assertIn("expired=NONE", line)
            self.assertSafeLogs(logs.output)
            self.assertEqual(self.residue(job_id), [])

        asyncio.run(run())

    def test_timeout_log_separates_controller_lease_from_local_deadline(self):
        async def run(after_lease):
            adapter = FakeAdapter()
            adapter.error = CrocError("TRANSPORT_TIMEOUT")
            if after_lease:
                adapter.before_error = lambda: self.now.__setitem__(0, self.now[0] + LEASE_MS / 1000 + 1)
            agent = self.make_agent(adapter)
            job_id = self.source_job()
            with self.assertLogs("ratatoss.agent", logging.INFO) as logs:
                worker = self.start_tx(agent, job_id)
                await asyncio.wait({worker.task}, timeout=WAIT_S)
            self.assertEqual(agent.client.failures(), ["TRANSPORT_TIMEOUT"])
            self.assertSafeLogs(logs.output)
            return "\n".join(logs.output)

        self.assertIn("expired=LEASE", asyncio.run(run(True)))
        self.assertIn("expired=ADAPTER", asyncio.run(run(False)))

    def test_rx_failure_logs_detail_and_reported_code(self):
        async def run():
            adapter = FakeAdapter()
            adapter.error = CrocError("DIRECT_PATH_LOST")
            agent = self.make_agent(adapter)
            job_id = str(uuid4())
            self.store.register_target(job_id, str(uuid4()), str(uuid4()), self.manifest,
                                       self.root / "downloads" / "sample.bin",
                                       consent_request_key=str(uuid4()))
            job = self.store.local_job(job_id)
            worker = Worker(str(uuid4()), "RX", job_id, 0, LINK)
            agent.workers[worker.assignment_id] = worker
            with self.assertLogs("ratatoss.agent", logging.INFO) as logs:
                worker.task = asyncio.create_task(agent._receive(worker, job))
                await asyncio.wait({worker.task}, timeout=WAIT_S)
            self.assertEqual(agent.client.failures(), ["DIRECT_PATH_UNAVAILABLE"])
            line = next(line for line in logs.output if "DIRECT_PATH_LOST" in line)
            self.assertIn("RX", line)
            self.assertIn("report=DIRECT_PATH_UNAVAILABLE", line)
            self.assertSafeLogs(logs.output)
            self.assertEqual(agent.workers, {})

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
