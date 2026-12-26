"""Paired Node recovery with real local and controller stores."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from ratatoss.agent import Worker
from ratatoss.controller import connections, leases, schedule
from ratatoss.controller.registry import HEARTBEAT_TIMEOUT_MS, OFFER_TTL_MS, RegistryError
from ratatoss.controller_client import ControllerError, ControllerUnavailable, Response
from ratatoss.paired_node import SESSION_SLOTS, PairedNode
from ratatoss.store import NodeStore
from test_control_state import ControllerFixture, new_id
from test_node_agent import BUDGET


class PairedNodeRecoveryTests(ControllerFixture):
    def setUp(self):
        super().setUp()
        self.store = self.enterContext(NodeStore(self.path.parent / "node"))
        self.boots[self.target] = self.store.boot_id
        pairing = SimpleNamespace(
            identity=SimpleNamespace(device_id=self.target), set_job_dial_keys=Mock(),
        )
        self.send = AsyncMock()
        self.node = PairedNode(self.store, pairing, {"direct": BUDGET},
                               lambda _: SimpleNamespace(send=self.send))

    def save_consent(self, job, *, forward=False):
        job_id = job["job_id"]
        self.store.register_target(
            job_id, self.source, job["offers"][0]["offer_id"], self.manifest,
            self.path.with_name(f"{job_id}.bin"), consent_request_key=new_id(), allow_forward=forward,
        )
        return self.store.local_job(job_id)

    def test_offline_controller_does_not_hold_completed_forward_past_lease(self):
        with self.transaction() as registry:
            job = self.save_consent(self.create(registry, self.target), forward=True)
        job_id = job["job_id"]
        received_id = new_id()
        self.store.begin_receive(job_id, 0, received_id).write_bytes(b"a")
        verified = self.store.commit_receive(received_id)

        async def run():
            now = 100.0
            agent = self.node.target(self.source, job_id)
            agent.clock = lambda: now
            agent.online = True
            worker = Worker(new_id(), "TX", job_id, 0, "direct", lease_deadline=200.0)
            agent.workers[worker.assignment_id] = worker
            worker.task = asyncio.create_task(agent._send(worker))
            await worker.task
            self.send.assert_awaited_once()
            self.assertEqual(worker.phase, "awaiting_ack")

            with patch.object(agent.client, "prepare", side_effect=ControllerUnavailable):
                await self.node._run_target(job)
                self.assertFalse(agent.online)
                self.assertEqual(self.node.source._free("TX"), SESSION_SLOTS - 1)
                now = 200.0
                running = Worker(new_id(), "RX", job_id, 0, "direct", lease_deadline=now)
                release = asyncio.Event()
                agent.workers[running.assignment_id] = running
                running.task = asyncio.create_task(release.wait())
                try:
                    await self.node._run_target(job)
                    self.assertEqual(self.node.source._free("TX"), SESSION_SLOTS)
                    self.assertIs(agent.workers[running.assignment_id], running)
                    self.assertFalse(running.task.done())
                finally:
                    release.set()
                    await running.task

            self.assertEqual(self.store.inventory(job_id), (0,))
            self.assertEqual(verified.read_bytes(), b"a")

        asyncio.run(run())

    def test_offline_controller_does_not_hold_an_offered_forward_past_lease(self):
        with self.transaction() as registry:
            job = self.save_consent(self.create(registry, self.target), forward=True)
        job_id = job["job_id"]

        async def run():
            now = 100.0
            agent = self.node.target(self.source, job_id)
            agent.clock = lambda: now
            agent.online = True
            # The controller offered a forward; it went offline before the receiver was ready.
            worker = Worker(new_id(), "TX", job_id, 0, "direct")
            agent.workers[worker.assignment_id] = worker
            agent._update_worker(worker, {"state": "OFFERED", "lease_remaining_ms": 30_000}, now)
            self.assertIsNone(worker.task)

            with patch.object(agent.client, "prepare", side_effect=ControllerUnavailable):
                now = 129.0
                await self.node._run_target(job)
                self.assertEqual(self.node.source._free("TX"), SESSION_SLOTS - 1)
                now = 130.0
                await self.node._run_target(job)
                self.assertEqual(self.node.source._free("TX"), SESSION_SLOTS)
                self.assertNotIn(worker.assignment_id, agent.workers)

        asyncio.run(run())

    def test_every_target_job_reconciles_after_shared_heartbeat_expires(self):
        with self.transaction() as registry:
            jobs = [self.prepare(registry), self.prepare(registry)]
        agents = []
        flags = []
        for job in jobs:
            local = self.save_consent(job)
            agent = self.node.target(self.source, local["job_id"])
            agents.append(agent)

            def request(method, path, *, body, key, job=job):
                self.assertEqual(method, "POST")
                with self.transaction() as registry:
                    if path == "/v1/devices/me/heartbeat":
                        response = connections.heartbeat(
                            registry, self.target, body["boot_id"], body["free_rx_slots"],
                            body["free_tx_slots"], body["active_assignment_ids"],
                        )
                        flags.append(response["reconcile_required"])
                    else:
                        self.assertEqual(path, f"/v1/jobs/{job['job_id']}/reconcile")
                        response = self.reconcile(registry, self.target, job, body["verified_batch_ids"])
                return Response(200, response, b"")

            agent.client = SimpleNamespace(request=request)

        async def heartbeat_and_flush():
            for agent in agents:
                await agent._heartbeat()
                await agent._flush_job(agent.job_id)

        async def run():
            await heartbeat_and_flush()
            self.assertTrue(all(agent.online for agent in agents))
            self.now += HEARTBEAT_TIMEOUT_MS - 1
            with self.transaction() as registry:
                self.connect(registry, self.source)
            self.now += 1
            flags.clear()
            await heartbeat_and_flush()
            self.assertEqual(flags, [True, False])

        asyncio.run(run())
        issued_jobs = set()
        profiles = {"relay": self.profile}
        with self.transaction() as registry:
            for _ in jobs:
                issued = schedule.issue_assignments(registry, self.schedule, profiles)
                if not issued:
                    break
                for assignment in issued:
                    issued_jobs.add(registry.row(
                        "SELECT job_id FROM assignments WHERE assignment_id = ?", (assignment,),
                    )[0])
                    leases.ready(registry, self.target, assignment, self.codes, profiles)
                    leases.ack(registry, self.target, assignment, self.manifest.batches[0].sha256)
                self.connect(registry, self.target, slots=1)
        self.assertEqual(issued_jobs, {job["job_id"] for job in jobs})

    def test_expired_replayed_accept_closes_job_and_is_not_retried(self):
        with self.transaction() as registry:
            job = self.save_consent(self.create(registry, self.target))
        self.now += OFFER_TTL_MS
        job_id = job["job_id"]
        agent = self.node.target(self.source, job_id)
        user_file = self.path.with_name(f"{job_id}.bin")
        user_file.write_bytes(b"existing file")

        def decision(method, path, *, key, body):
            self.assertEqual(method, "POST")
            self.assertEqual(path, f"/v1/offers/{job['offer_id']}/decision")
            self.assertEqual(key, job["consent_request_key"])
            with self.transaction() as registry:
                with self.assertRaises(RegistryError) as error:
                    registry.offer_decision(self.target, job["offer_id"], body)
            self.assertEqual(error.exception.status, 410)
            raise ControllerError(410, "EXPIRED")

        async def run():
            with patch.object(agent.client, "pair_request", side_effect=decision) as request:
                await self.node.tick()
                await self.node.tick()
                self.assertTrue(self.store.local_job(job_id)["closed"])
                request.assert_called_once()
            view = agent._job_view(self.store.local_job(job_id))
            self.assertEqual(view["state"], "CANCELED")
            self.assertEqual(view["error"], "EXPIRED")
            self.assertEqual(user_file.read_bytes(), b"existing file")

        asyncio.run(run())
