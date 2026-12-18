"""Installed controller behavior for grouped leases and measured forwarding."""

import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import errno
import json
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from ratatoss.controller.plars import PlarsScheduler
from ratatoss.manifest import build_manifest
from ratatoss.paired_node import PairedNode
from ratatoss.plars_selection import Batch, Device, Route, Snapshot, select_assignments
from ratatoss.store import NodeStore
from ratatoss.transport import CrocError, RouteSample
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

    def sized_job(self, sender, targets, size_mib):
        file = self.root / "scheduler.bin"
        with file.open("wb") as stream:
            stream.truncate(size_mib * 1024**2)
        manifest = build_manifest(file, piece_size=1024**2, batch_size=8 * 1024**2)
        job = sender.post("/v1/jobs", key=str(uuid4()), body={
            "manifest": json.loads(manifest.to_json()),
            "target_device_ids": [target.identity.device_id for target in targets],
        })
        return job, manifest

    def test_short_tail_stays_in_one_ordered_session(self):
        self.pair_managers(self.b)
        _, sender = self.loopback()
        job, manifest = self.sized_job(sender, [self.b], 17)
        job_id = job["job_id"]
        receiver, _ = self.accept(sender, job, self.b, forward=True)
        self.touch(receiver, job_id, [])
        self.touch(sender, job_id, [0, 1, 2], scoped=False)
        offered, = wait_for(lambda: self.assignments(receiver, job_id))
        self.assertEqual(offered["batch_id"], 0)
        self.assertEqual([item["batch_id"] for item in offered["batch_assignments"]], [0, 1, 2])
        self.assertEqual(len({item["assignment_id"] for item in offered["batch_assignments"]}), 3)
        self._ack_session(receiver, job_id, offered, manifest)
        self.assertEqual(self.assignments(receiver, job_id), [])

    def test_free_slots_keep_one_recipient_in_one_session(self):
        self.pair_managers(self.b)
        runtime, sender = self.loopback()
        job, manifest = self.sized_job(sender, [self.b], 17)
        job_id = job["job_id"]
        receiver, _ = self.accept(sender, job, self.b, forward=False)
        self.touch(receiver, job_id, [], rx=2)
        self.touch(sender, job_id, [0, 1, 2], tx=2, scoped=False)
        runtime.tick()
        offered, = self.assignments(receiver, job_id)
        self.assertEqual([item["batch_id"] for item in offered["batch_assignments"]], [0, 1, 2])
        records = [json.loads(line) for line in
                   (self.a.data_dir / "plars.jsonl").read_text(encoding="utf-8").splitlines()]
        logged = [item for record in records if record["job_id"] == job_id for item in record["selections"]]
        self.assertEqual([item["batch_ids"] for item in logged], [[0, 1, 2]])

    def test_session_does_not_bridge_verified_batch(self):
        self.pair_managers(self.b)
        runtime, sender = self.loopback()
        job, manifest = self.sized_job(sender, [self.b], 17)
        job_id = job["job_id"]
        receiver, _ = self.accept(sender, job, self.b, forward=False)
        self.touch(receiver, job_id, [1])
        self.touch(sender, job_id, [0, 1, 2], scoped=False)
        offered, = wait_for(lambda: self.assignments(receiver, job_id))
        self.assertNotIn("batch_assignments", offered)
        self._ack_session(receiver, job_id, offered, manifest)
        next_batch = ({0, 2} - {offered["batch_id"]}).pop()
        self.touch(receiver, job_id, [1, offered["batch_id"]])
        self.touch(sender, job_id, [0, 1, 2], scoped=False)
        runtime.tick()
        offered, = self.assignments(receiver, job_id)
        self.assertEqual(offered["batch_id"], next_batch)
        self.assertNotIn("batch_assignments", offered)

    def test_low_short_batch_measurement_does_not_block_only_route(self):
        self.pair_managers(self.b)
        runtime, sender = self.loopback()
        job, manifest = self.sized_job(sender, [self.b], 9)
        job_id = job["job_id"]
        receiver, _ = self.accept(sender, job, self.b, forward=False)
        self.touch(receiver, job_id, [])
        self.touch(sender, job_id, [1], scoped=False)
        tail, = wait_for(lambda: self.assignments(receiver, job_id))
        self.assertEqual(tail["batch_id"], 1)
        receiver.request("POST", f"/v1/assignments/{tail['assignment_id']}/ready",
                         key=str(uuid4()), job_scope=job_id)
        receiver.request("POST", f"/v1/assignments/{tail['assignment_id']}/ack",
                         key=str(uuid4()), job_scope=job_id, body={
                             "batch_sha256": manifest.batches[1].sha256,
                             "measurement": {"kind": "lan", "elapsed_ns": 10_000_000_000,
                                             "measured_at": datetime.now(timezone.utc).isoformat()},
                         })
        self.touch(receiver, job_id, [1])
        self.touch(sender, job_id, [0, 1], scoped=False)
        runtime.tick()
        full = self.assignments(receiver, job_id)
        self.assertEqual([item["batch_id"] for item in full], [0])
        assignment_id = full[0]["assignment_id"]
        receiver.request("POST", f"/v1/assignments/{assignment_id}/ready",
                         key=str(uuid4()), job_scope=job_id)
        receiver.request("POST", f"/v1/assignments/{assignment_id}/ack",
                         key=str(uuid4()), job_scope=job_id,
                         body={"batch_sha256": manifest.batches[0].sha256})
        records = fixtures.EmbeddedPlarsTests.trace(self)
        samples = records[-1]["inputs"]["route_samples"]
        sample, = [item for item in samples if item["source_id"] == self.a.identity.device_id]
        self.assertEqual(sample["setup_samples"], 0)

    def test_locked_adapter_timeout_still_rejects_full_batch(self):
        self.pair_managers(self.b)
        budget = replace(BUDGET, min_goodput_bps=3_000_000, adapter_timeout_ms=13_000)
        with patch.object(fixtures, "BUDGET", budget):
            runtime, sender = self.loopback()
        job, _ = self.sized_job(sender, [self.b], 9)
        job_id = job["job_id"]
        receiver, _ = self.accept(sender, job, self.b, forward=False)
        self.touch(receiver, job_id, [1])
        self.touch(sender, job_id, [0, 1], scoped=False)
        runtime.tick()
        self.assertEqual(self.assignments(receiver, job_id), [])
        records = fixtures.EmbeddedPlarsTests.trace(self)
        self.assertIn("LEASE_BUDGET", {item["reason"] for item in records[-1]["rejected"]})

    def test_group_ack_learns_setup_once_and_keeps_legacy_peer_compatible(self):
        self.pair_managers(self.b)
        third = self.node("C", 13)
        self.pair_managers(third)
        runtime, sender = self.loopback()
        job, manifest = self.make_job(sender, [self.b, third])
        job_id = job["job_id"]
        receiver, _ = self.accept(sender, job, self.b, forward=True)
        other, _ = self.accept(sender, job, third, forward=True)
        self.touch(other, job_id, [], rx=0)
        self.touch(receiver, job_id, [])
        self.touch(sender, job_id, [0, 1], scoped=False)
        offered, = wait_for(lambda: self.assignments(receiver, job_id))
        ready = receiver.request("POST", f"/v1/assignments/{offered['assignment_id']}/ready",
                                 key=str(uuid4()), job_scope=job_id).body
        self.assertTrue(ready.get("accepts_setup_measurement"))
        first, last = offered["batch_assignments"]
        stamp = datetime.now(timezone.utc).isoformat()
        for item, setup in ((first, 12_000), (last, 2_000), (last, 9_000)):
            receiver.request("POST", f"/v1/assignments/{item['assignment_id']}/ack",
                             key=str(uuid4()), job_scope=job_id, body={
                                 "batch_sha256": manifest.batches[item["batch_id"]].sha256,
                                 "measurement": {"kind": "lan", "elapsed_ns": 1000,
                                                 "measured_at": stamp, "setup_ms": setup},
                             })
        runtime.tick()
        samples = fixtures.EmbeddedPlarsTests.trace(self)[-1]["inputs"]["route_samples"]
        learned = {(item["source_id"], item["target_id"]): item["setup_samples"] for item in samples}
        self.assertEqual(learned[self.a.identity.device_id, self.b.identity.device_id], 1)
        self.assertEqual(learned[self.a.identity.device_id, third.identity.device_id], 0)
        self.assertNotIn((self.b.identity.device_id, self.a.identity.device_id), learned)
        with runtime.transaction(write=False) as registry:
            sample, = registry.rows("SELECT source_device_id, target_device_id, kind, setup_ms "
                                    "FROM route_setup_measurements")
        self.assertEqual(tuple(sample), (self.a.identity.device_id, self.b.identity.device_id, "lan", 2_000))

    def test_fast_wan_peer_competes_with_measured_lan_peer(self):
        third, fourth = self.node("C", 13), self.node("D", 14)
        for target in (self.b, third, fourth):
            self.pair_managers(target)
        runtime, sender = self.loopback()
        job, _ = self.sized_job(sender, [self.b, third, fourth], 8)
        job_id = job["job_id"]
        lan, _ = self.accept(sender, job, self.b, forward=True)
        receiver, _ = self.accept(sender, job, third, forward=False)
        wan, _ = self.accept(sender, job, fourth, forward=True)
        with runtime.transaction() as registry:
            registry.db.executemany(
                "INSERT INTO route_measurements VALUES (?, ?, ?, ?, ?)",
                ((peer.identity.device_id, third.identity.device_id, kind, registry.now_ms, rate)
                 for peer, kind, rate in ((self.a, "wan", 10_000_000), (self.b, "lan", 20_000_000),
                                          (fourth, "wan", 100_000_000))),
            )
        self.touch(lan, job_id, [0])
        self.touch(wan, job_id, [0])
        self.touch(sender, job_id, [0], scoped=False)
        self.touch(receiver, job_id, [])
        offered, = wait_for(lambda: self.assignments(receiver, job_id))
        self.assertEqual(offered["source_device_id"], fourth.identity.device_id)

    def test_two_ready_targets_share_one_tx_at_batch_boundary(self):
        self._check_tx_slot_contention(1)

    def test_two_free_tx_slots_allow_parallel_grouped_sessions(self):
        self._check_tx_slot_contention(2)

    def test_session_limit_shared_by_ready_targets_caps_the_group_at_one_batch(self):
        batch_ids = frozenset({0, 1})
        origin = Device("A", True, True, batch_ids, (), (0, 0), False, True, True)
        targets = tuple(Device(name, True, True, frozenset(), (0,), (), True) for name in ("B", "C"))
        routes = tuple(Route("A", target.device_id, 100_000_000, 200, True, (), link="direct",
                             eligible_batches=batch_ids) for target in targets)
        batches = (Batch(0, 8 * 1024**2), Batch(1, 8 * 1024**2))
        snapshot = Snapshot(batches, (origin, *targets), routes, (), link_slots=(("direct", 4),), max_selections=1)
        selected, = select_assignments(snapshot).selections
        self.assertTrue(PlarsScheduler.session_contended(
            snapshot, routes[0], selected, (selected,), {dev.device_id: dev for dev in snapshot.devices},
            {batch.batch_id: batch.size for batch in batches}, {(selected.target_id, selected.batch_id)},
        ))

    def _check_tx_slot_contention(self, slots):
        third = self.node("C", 13)
        for target in (self.b, third):
            self.pair_managers(target)
        runtime, sender = self.loopback()
        job, _ = self.sized_job(sender, [self.b, third], 16)
        job_id = job["job_id"]
        first, _ = self.accept(sender, job, self.b, forward=False)
        second, _ = self.accept(sender, job, third, forward=False)
        self.touch(first, job_id, [])
        self.touch(second, job_id, [])
        self.touch(sender, job_id, [0, 1], tx=slots, scoped=False)
        runtime.tick()
        granted = self.assignments(first, job_id) + self.assignments(second, job_id)
        self.assertEqual(len(granted), slots)
        for item in granted:
            self.assertEqual(len(item.get("batch_assignments", [item])), slots)

    def test_previous_relay_consent_does_not_preempt_a_direct_seed(self):
        third = self.node("C", 13)
        for target in (self.b, third):
            self.pair_managers(target)
        runtime, sender = self.loopback(relay=True)
        job, _ = self.sized_job(sender, [self.b, third], 16)
        job_id = job["job_id"]
        seed, _ = self.accept(sender, job, self.b, forward=True)
        receiver, offer_id = self.accept(sender, job, third, forward=False)
        with runtime.transaction() as registry:
            registry.db.execute("INSERT INTO relay_consents VALUES (?, 'relay', ?)", (offer_id, registry.now_ms))
            registry.db.execute("INSERT INTO route_measurements VALUES (?, ?, 'lan', ?, ?)",
                                (self.b.identity.device_id, third.identity.device_id, registry.now_ms, 200_000_000))
        self.touch(seed, job_id, [])
        self.touch(receiver, job_id, [])
        self.touch(sender, job_id, [0, 1], tx=2, scoped=False)
        runtime.tick()
        direct, = self.assignments(seed, job_id)
        self.assertEqual(direct["relay_profile"], "direct")
        self.assertEqual(self.assignments(receiver, job_id), [])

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
        self.touch(sender, job_id, [0, 1], tx=2, scoped=False)
        selected, = wait_for(lambda: self.assignments(seed, job_id))
        direct, = wait_for(lambda: self.assignments(remote, job_id))
        self.assertEqual(direct["source_device_id"], self.a.identity.device_id)
        self.assertEqual(self.assignments(receiver, job_id), [])
        self._ack_session(seed, job_id, selected, manifest)
        forwarded, = wait_for(lambda: self.assignments(receiver, job_id))
        self.assertTrue(self.assignments(remote, job_id))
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
        for item in selected.get("batch_assignments", [selected]):
            seed.request("POST", f"/v1/assignments/{item['assignment_id']}/ack",
                         key=str(uuid4()), job_scope=job_id,
                         body={"batch_sha256": manifest.batches[item["batch_id"]].sha256})

    def test_paired_node_commits_first_batch_before_the_session_ends(self):
        self._paired_flow("early")

    def test_paired_node_reports_setup_when_croc_completes_files_out_of_order(self):
        self._paired_flow("early", reverse=True)

    def test_direct_policy_failure_does_not_publish_unproven_batches(self):
        self._paired_flow("unsafe")

    def test_disk_fits_one_batch_and_group_failure_falls_back_to_single_leases(self):
        self._paired_flow("disk")

    def _paired_flow(self, mode, *, reverse=False):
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
                    for index, (batch, path) in enumerate(reversed(items) if reverse else items):
                        path.write_bytes(payloads[batch.attempt_id])
                        if mode == "unsafe":
                            await on_received(batch, None, "2026-12-17T07:00:00.000Z")
                        else:
                            sample = RouteSample("lan", 819_200) if mode == "early" else None
                            await on_received(batch, sample, datetime.now(timezone.utc).isoformat(),
                                              policy_verified=True)
                            if index == 0:
                                first.set()
                                await resume.wait()
                    complete.set()
                    if mode == "unsafe":
                        raise CrocError("RELAY_PAYLOAD_DETECTED")
                    return SimpleNamespace(setup_ms=1_000)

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
                    first_batch = int(reverse)
                    self.assertEqual(receiver.store.inventory(job_id), (first_batch,))
                    with sender.runtime.transaction(write=False) as registry:
                        self.assertIsNotNone(registry.row(
                            "SELECT 1 FROM inventory WHERE job_id=? AND device_id=? AND batch_id=?",
                            (job_id, self.b.identity.device_id, first_batch),
                        ))
                        self.assertIsNone(registry.row("SELECT 1 FROM route_setup_measurements"))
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
                if mode == "early":
                    with sender.runtime.transaction(write=False) as registry:
                        setup, = registry.rows("SELECT setup_ms FROM route_setup_measurements")
                    self.assertEqual(setup["setup_ms"], 1_000)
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
