"""Installed controller behavior for grouped leases and measured forwarding."""

import asyncio
from contextlib import contextmanager
import errno
from uuid import uuid4

from ratatoss.paired_node import PairedNode
from ratatoss.store import NodeStore
from ratatoss.transport import CrocError
from test_node_agent import BUDGET

import test_embedded_plars as fixtures
from test_pairing import wait_for


class PairedBatchSessionTests(fixtures.Fixture):
    pair_managers = fixtures.EmbeddedPlarsTests.pair_managers
    loopback = fixtures.EmbeddedPlarsTests.loopback
    make_job = fixtures.EmbeddedPlarsTests.make_job
    accept = fixtures.EmbeddedPlarsTests.accept
    touch = fixtures.EmbeddedPlarsTests.touch
    assignments = staticmethod(fixtures.EmbeddedPlarsTests.assignments)

    def test_one_recipient_gets_both_batches_in_one_session(self):
        self.pair_managers(self.b)
        _, sender = self.loopback()
        job, manifest = self.make_job(sender, [self.b])
        job_id = job["job_id"]
        receiver, _ = self.accept(sender, job, self.b, forward=True)
        self.touch(sender, job_id, [0, 1], scoped=False)
        self.touch(receiver, job_id, [])
        offered, = wait_for(lambda: self.assignments(receiver, job_id))
        self.assertEqual([item["batch_id"] for item in offered["batch_assignments"]], [0, 1])
        first, second = offered["batch_assignments"]
        self.assertLess(first["assignment_id"], second["assignment_id"])
        ready = receiver.request("POST", f"/v1/assignments/{offered['assignment_id']}/ready",
                                 key=str(uuid4()), job_scope=job_id).body
        self.assertEqual(ready["batch_assignments"], offered["batch_assignments"])
        authorized, = sender.request("GET", "/v1/devices/me/assignments").body["assignments"]
        self.assertEqual(authorized["croc_code"], ready["croc_code"])
        for item in offered["batch_assignments"]:
            batch_id = item["batch_id"]
            receiver.request("POST", f"/v1/assignments/{item['assignment_id']}/ack",
                             key=str(uuid4()), job_scope=job_id,
                             body={"batch_sha256": manifest.batches[batch_id].sha256})
            if batch_id == 0:
                self.assertEqual(len(sender.request("GET", "/v1/devices/me/assignments").body["assignments"]), 1)
        self.assertEqual(sender.request("GET", "/v1/devices/me/assignments").body["assignments"], [])
        self.assertEqual(sender.request("GET", f"/v1/jobs/{job_id}/status").body["scheduler"], "PLARS")

    def test_interrupted_session_retries_only_the_unverified_batch(self):
        self.pair_managers(self.b)
        _, sender = self.loopback()
        job, manifest = self.make_job(sender, [self.b])
        job_id = job["job_id"]
        receiver, _ = self.accept(sender, job, self.b, forward=False)
        self.touch(sender, job_id, [0, 1], scoped=False)
        self.touch(receiver, job_id, [])
        offered, = wait_for(lambda: self.assignments(receiver, job_id))
        assignment_id = offered["assignment_id"]
        receiver.request("POST", f"/v1/assignments/{assignment_id}/ready",
                         key=str(uuid4()), job_scope=job_id)
        receiver.request("POST", f"/v1/assignments/{assignment_id}/ack",
                         key=str(uuid4()), job_scope=job_id,
                         body={"batch_sha256": manifest.batches[0].sha256})
        receiver.request("POST", f"/v1/assignments/{assignment_id}/fail",
                         key=str(uuid4()), job_scope=job_id, body={"code": "TRANSPORT_TIMEOUT"})
        self.touch(sender, job_id, [0, 1], scoped=False)
        self.touch(receiver, job_id, [0])
        retry, = wait_for(lambda: self.assignments(receiver, job_id))
        self.assertEqual(retry["batch_id"], 1)
        self.assertNotIn("batch_assignments", retry)
        self.assertNotEqual(retry["assignment_id"], offered["batch_assignments"][1]["assignment_id"])

    def test_measured_peer_seeds_its_group_while_origin_serves_remote_target(self):
        self.pair_managers(self.b)
        third = self.node("C", 13)
        fourth = self.node("D", 14)
        self.pair_managers(third)
        self.pair_managers(fourth)
        runtime, sender = self.loopback()
        job, manifest = self.make_job(sender, [self.b, third, fourth])
        job_id = job["job_id"]
        seed, _ = self.accept(sender, job, self.b, forward=True)
        receiver, _ = self.accept(sender, job, third, forward=True)
        remote, _ = self.accept(sender, job, fourth, forward=False)
        with runtime.transaction() as registry:
            registry.db.execute(
                "INSERT INTO route_measurements VALUES (?, ?, 'lan', ?, ?)",
                (self.b.identity.device_id, third.identity.device_id, registry.now_ms, 750_000_000),
            )
        self.touch(seed, job_id, [])
        self.touch(receiver, job_id, [])
        self.touch(remote, job_id, [])
        self.touch(sender, job_id, [0, 1], scoped=False)

        def first_origin_grant():
            selected = self.assignments(seed, job_id)
            direct = self.assignments(remote, job_id)
            return (selected, direct) if selected or direct else None

        selected, direct = wait_for(first_origin_grant)
        if direct and not selected:
            remote_ready, = direct
            self._ack_session(remote, job_id, remote_ready, manifest)
            self.touch(sender, job_id, [0, 1], scoped=False)
        selected, = wait_for(lambda: self.assignments(seed, job_id))
        self.assertEqual(self.assignments(receiver, job_id), [])
        self._ack_session(seed, job_id, selected, manifest)
        self.touch(sender, job_id, [0, 1], scoped=False)
        forwarded, = wait_for(lambda: self.assignments(receiver, job_id))
        if not direct:
            wait_for(lambda: self.assignments(remote, job_id))
        self.assertEqual(forwarded["source_device_id"], self.b.identity.device_id)
        self.assertEqual([item["batch_id"] for item in forwarded["batch_assignments"]], [0, 1])
        with runtime.transaction(write=False) as registry:
            assignments = registry.rows(
                "SELECT source_device_id, target_device_id, batch_id FROM assignments WHERE job_id=?",
                (job_id,),
            )
        self.assertCountEqual(
            [row["batch_id"] for row in assignments
             if row["source_device_id"] == self.a.identity.device_id
             and row["target_device_id"] in {self.b.identity.device_id, third.identity.device_id}],
            [0, 1],
        )
        self.assertTrue(any(row["source_device_id"] == self.a.identity.device_id
                            and row["target_device_id"] == fourth.identity.device_id for row in assignments))

    @staticmethod
    def _ack_session(seed, job_id, selected, manifest):
        seed.request("POST", f"/v1/assignments/{selected['assignment_id']}/ready",
                     key=str(uuid4()), job_scope=job_id)
        for item in selected["batch_assignments"]:
            seed.request("POST", f"/v1/assignments/{item['assignment_id']}/ack",
                         key=str(uuid4()), job_scope=job_id,
                         body={"batch_sha256": manifest.batches[item["batch_id"]].sha256})

    def test_paired_node_commits_first_batch_before_the_session_ends(self):
        self._paired_flow("early")

    def test_direct_policy_failure_does_not_publish_unproven_batches(self):
        self._paired_flow("unsafe")

    def test_disk_fits_one_batch_and_group_failure_falls_back_to_single_leases(self):
        self._paired_flow("disk")

    def _paired_flow(self, mode):
        self.pair_managers(self.b)

        async def scenario():
            sent = asyncio.Event()
            first = asyncio.Event()
            resume = asyncio.Event()
            complete = asyncio.Event()
            payloads = {}
            session_sizes = []
            singles = {}

            class Sender:
                async def send(self, path, _code, *, batch, **_kwargs):
                    session_sizes.append(1)
                    payloads[batch.attempt_id] = path.read_bytes()
                    singles.setdefault(batch.attempt_id, asyncio.Event()).set()

                async def send_batches(self, items, _code, **_kwargs):
                    session_sizes.append(len(items))
                    payloads.update({batch.attempt_id: path.read_bytes() for batch, path in items})
                    sent.set()
                    await complete.wait()

            class Receiver:
                async def receive(self, path, _code, *, batch, **_kwargs):
                    await singles.setdefault(batch.attempt_id, asyncio.Event()).wait()
                    path.write_bytes(payloads[batch.attempt_id])

                async def receive_batches(self, items, _code, *, on_received, **_kwargs):
                    await sent.wait()
                    for index, (batch, path) in enumerate(items):
                        path.write_bytes(payloads[batch.attempt_id])
                        if mode == "unsafe":
                            await on_received(batch, None, "2026-12-17T07:00:00.000Z")
                        else:
                            await on_received(batch, None, "2026-12-17T07:00:00.000Z", policy_verified=True)
                            if index == 0:
                                first.set()
                                await resume.wait()
                    complete.set()
                    if mode == "unsafe":
                        raise CrocError("RELAY_PAYLOAD_DETECTED")

            def node(manager, adapter):
                download = manager.data_dir / "downloads"
                download.mkdir(exist_ok=True)
                return PairedNode(NodeStore(manager.data_dir), manager, {"direct": BUDGET},
                                  lambda _link: adapter, download_dir=download, poll_s=0.1)

            sender, receiver = node(self.a, Sender()), node(self.b, Receiver())
            if mode == "disk":
                original_tx = sender.store.tx_batch
                pinned = set()

                @contextmanager
                def limited_tx(job_id, index, **kwargs):
                    if pinned:
                        raise OSError(errno.ENOSPC, "fixture fits one staged batch")
                    with original_tx(job_id, index, **kwargs) as path:
                        pinned.add(index)
                        try:
                            yield path
                        finally:
                            pinned.remove(index)

                sender.store.tx_batch = limited_tx
            fixture = self.root / "two-batches.bin"
            data = b"A" * 4096 + b"B" * 4096
            fixture.write_bytes(data)
            sender.source.piece_size = 1024
            sender.source.batch_size = 4096

            async def until(predicate):
                async with asyncio.timeout(15):
                    while not (value := await predicate()):
                        await asyncio.sleep(0.05)
                    return value

            async def pending():
                return next((o for o in (await receiver.snapshot())["offers"] if o["state"] == "PENDING"), None)

            await sender.start()
            await receiver.start()
            try:
                result = await sender.create_job(fixture, [self.b.identity.device_id])
                job_id = result["job_id"]
                offer = await until(pending)
                await receiver.decide_offer(offer["offer_id"], "ACCEPT", True)
                if mode == "early":
                    await asyncio.wait_for(first.wait(), timeout=15)
                    self.assertEqual(receiver.store.inventory(job_id), (0,))
                    with sender.runtime.transaction(write=False) as registry:
                        self.assertIsNotNone(registry.row(
                            "SELECT 1 FROM inventory WHERE job_id=? AND device_id=? AND batch_id=0",
                            (job_id, self.b.identity.device_id),
                        ))
                    self.assertFalse(complete.is_set())
                    resume.set()

                if mode == "unsafe":
                    async def failed():
                        with sender.runtime.transaction(write=False) as registry:
                            return registry.row(
                                "SELECT 1 FROM audit WHERE job_id=? AND result_code='DIRECT_PATH_UNAVAILABLE'",
                                (job_id,),
                            )

                    await until(failed)
                    self.assertEqual(receiver.store.inventory(job_id), ())
                    self.assertFalse((receiver.download_dir / fixture.name).exists())
                    with sender.runtime.transaction(write=False) as registry:
                        self.assertIsNone(registry.row("SELECT 1 FROM receipts WHERE job_id=?", (job_id,)))
                    return

                async def published():
                    return sender.source.statuses.get(job_id, {}).get("state") == "COMPLETE"

                await until(published)
                self.assertEqual(session_sizes, [1, 1] if mode == "disk" else [2])
                self.assertEqual((receiver.download_dir / fixture.name).read_bytes(), data)
                if mode == "disk":
                    with sender.runtime.transaction(write=False) as registry:
                        self.assertIsNotNone(registry.row(
                            "SELECT 1 FROM audit WHERE job_id=? AND result_code='NO_SPACE'", (job_id,),
                        ))
            finally:
                resume.set()
                complete.set()
                await asyncio.gather(sender.stop(), receiver.stop())

        asyncio.run(scenario())
