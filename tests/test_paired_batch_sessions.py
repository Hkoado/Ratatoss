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

from ratatoss.controller import plars
from ratatoss.controller.plars import PlarsScheduler
from ratatoss.controller_client import ControllerClient
from ratatoss.manifest import build_manifest
from ratatoss.paired_node import PairedNode
from ratatoss.plars_selection import (
    WAIT_FOR_SLOT, Batch, Device, Route, Selection, SelectionRound, Snapshot, select_assignments,
)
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
    write_profile = fixtures.EmbeddedPlarsTests.write_profile

    def sized_job(self, sender, targets, size_mib, *, tail_bytes=0, name="scheduler.bin"):
        file = self.root / name
        with file.open("wb") as stream:
            stream.truncate(size_mib * 1024**2 + tail_bytes)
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
        record = next(item for item in reversed(fixtures.EmbeddedPlarsTests.trace(self)) if item["selections"])
        selection, = record["selections"]
        route, = [item for item in record["inputs"]["routes"]
                  if (item["source_id"], item["target_id"]) == (selection["source_id"], selection["target_id"])]
        payload = 17 * 1024**2
        self.assertEqual(selection["batch_ids"], [0, 1, 2])
        self.assertEqual(selection["finish_in_ms"], route["setup_ms"] + route["verify_ms"]
                         + (payload * 8000 + route["goodput_bps"] - 1) // route["goodput_bps"])
        self._ack_session(receiver, job_id, offered, manifest)
        self.assertEqual(self.assignments(receiver, job_id), [])

    def test_short_tail_does_not_pull_the_session_to_a_slower_peer(self):
        third, fourth = self.node("C", 13), self.node("D", 14)
        for target in (self.b, third, fourth):
            self.pair_managers(target)
        runtime, sender = self.loopback()
        job, _ = self.sized_job(sender, [self.b, third, fourth], 16, tail_bytes=1024)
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
        self.touch(lan, job_id, [0, 1, 2])
        self.touch(wan, job_id, [0, 1, 2])
        self.touch(sender, job_id, [0, 1, 2], scoped=False)
        self.touch(receiver, job_id, [])
        runtime.tick()
        offered, = self.assignments(receiver, job_id)
        self.assertEqual(offered["source_device_id"], fourth.identity.device_id)
        self.assertEqual([item["batch_id"] for item in offered["batch_assignments"]], [0, 1, 2])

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

    def test_grouping_yields_the_tx_slot_to_another_jobs_ready_receiver(self):
        third = self.node("C", 13)
        for target in (self.b, third):
            self.pair_managers(target)
        runtime, sender = self.loopback()
        first_job, first_manifest = self.sized_job(sender, [self.b], 17, name="first.bin")
        second_job, _ = self.sized_job(sender, [third], 9, name="second.bin")
        first_id, second_id = first_job["job_id"], second_job["job_id"]
        first, _ = self.accept(sender, first_job, self.b, forward=False)
        second, _ = self.accept(sender, second_job, third, forward=False)
        boots = [str(uuid4()) for _ in range(3)]
        with self._ticking(runtime):
            self._beat(first, boots[0], {first_id: []})
            self._beat(second, boots[1], {second_id: []})
            self._beat(sender, boots[2], {first_id: [0, 1, 2], second_id: [0, 1]}, scoped=False)
            runtime.tick()
            granted, = self.assignments(first, first_id)
            self.assertNotIn("batch_assignments", granted)
            self.assertEqual(self.assignments(second, second_id), [])
            # The selection ranked the whole run, but the session carries one batch.
            self._assert_logged_finish(first_id, [granted["batch_id"]], 8 * 1024**2)
            self._ack_single(first, first_id, granted, first_manifest)
            self._beat(first, boots[0], {first_id: [granted["batch_id"]]})
            self._beat(second, boots[1], {second_id: []})
            self._beat(sender, boots[2], {first_id: [0, 1, 2], second_id: [0, 1]}, scoped=False)
            runtime.tick()
            self.assertEqual(self.assignments(first, first_id), [])
            self.assertEqual(len(self.assignments(second, second_id)), 1)

    def test_a_job_granted_its_last_batch_this_tick_does_not_cut_another_session(self):
        # The first receiver keeps a free RX slot, so only the batches granted
        # earlier in the tick show that it no longer waits.
        first, second = self._two_jobs_sharing_two_sessions(first_mib=8, first_rx=2)
        self.assertEqual([item["batch_id"] for item in self.assignments(*first)], [0])
        grouped, = self.assignments(*second)
        self.assertEqual([item["batch_id"] for item in grouped["batch_assignments"]], [0, 1, 2])

    def test_a_receiver_whose_slot_was_taken_this_tick_does_not_cut_another_session(self):
        # The first receiver still misses a batch, but its only RX slot went to
        # the grant earlier in the tick, so it cannot use a released slot.
        first, second = self._two_jobs_sharing_two_sessions(first_mib=9, first_rx=1, legacy_first=True)
        single, = self.assignments(*first)
        self.assertNotIn("batch_assignments", single)
        grouped, = self.assignments(*second)
        self.assertEqual([item["batch_id"] for item in grouped["batch_assignments"]], [0, 1, 2])

    def _two_jobs_sharing_two_sessions(self, *, first_mib, first_rx, legacy_first=False):
        """Run one tick for two jobs from one origin under a limit of two sessions."""
        self.write_profile(fixtures.PROFILE.replace("max_sessions = 4\n\n[plars]", "max_sessions = 2\n\n[plars]")
                           .replace("uplink = 8000000", "uplink = 1000000000")
                           .replace("local-ap = 20000000", "local-ap = 1000000000"))
        third = self.node("C", 13)
        for target in (self.b, third):
            self.pair_managers(target)
        runtime, sender = self.loopback()
        first_job, _ = self.sized_job(sender, [self.b], first_mib, name="first.bin")
        second_job, _ = self.sized_job(sender, [third], 17, name="second.bin")
        first_id, second_id = first_job["job_id"], second_job["job_id"]
        first, _ = self.accept(sender, first_job, self.b, forward=False)
        second, _ = self.accept(sender, second_job, third, forward=False)
        self._beat(first, str(uuid4()), {first_id: []}, rx=first_rx)
        self._beat(second, str(uuid4()), {second_id: []})
        self._beat(sender, str(uuid4()), {first_id: list(range((first_mib + 7) // 8)), second_id: [0, 1, 2]},
                   tx=2, scoped=False)
        if legacy_first:
            with runtime.transaction() as registry:
                # A legacy receiver opens one batch per session.
                device_id = self.b.identity.device_id
                registry.pending_slot_reports[device_id] = replace(registry.slot_report(device_id),
                                                                   batch_sessions=False)
        runtime.tick()
        return (first, first_id), (second, second_id)

    def test_overlapping_runs_never_grant_a_batch_twice(self):
        third = self.node("C", 13)
        for target in (self.b, third):
            self.pair_managers(target)
        runtime, sender = self.loopback()
        job, _ = self.sized_job(sender, [self.b, third], 16, tail_bytes=1024)
        job_id = job["job_id"]
        receiver, _ = self.accept(sender, job, self.b, forward=True)
        peer, _ = self.accept(sender, job, third, forward=True)
        origin, target, forwarder = (device.identity.device_id for device in (self.a, self.b, third))
        # The origin's seed names batch 2 and grows over batch 1, while the
        # peer's run [0, 1] was chosen in the same round. The peer's RX is busy
        # elsewhere, so nothing else competes and the seed can grow.
        chosen = (
            Selection(origin, target, 2, 100_000_000, 1_000, 1024, 1024, "direct", (2,), 100_000_000),
            Selection(forwarder, target, 0, 100_000_000, 2_000, 0, 0, "direct", (0, 1), 100_000_000),
        )
        original = plars.select_assignments

        def select(snapshot):
            if any(device.device_id == target and device.is_target for device in snapshot.devices):
                return SelectionRound(chosen, (), ())
            return original(snapshot)

        with patch.object(plars, "select_assignments", select):
            self.touch(receiver, job_id, [], rx=2)
            self.touch(peer, job_id, [0, 1], rx=0)
            self.touch(sender, job_id, [1, 2], scoped=False)
            runtime.tick()
        granted = {item["source_device_id"]: [entry["batch_id"] for entry in item.get("batch_assignments", [item])]
                   for item in self.assignments(receiver, job_id) if item["role"] == "RX"}
        self.assertEqual(granted, {origin: [1, 2], forwarder: [0]})

    def test_a_waiting_faster_run_keeps_its_batches_from_a_slower_free_route(self):
        batch_ids = frozenset({0, 1, 2})
        batches = (Batch(0, 8 * 1024**2), Batch(1, 8 * 1024**2), Batch(2, 1024))
        lan = Device("L", True, True, batch_ids, (), (0,), False, True)
        wan = Device("W", True, True, batch_ids, (), (1_000,), False, True)
        target = Device("T", True, True, frozenset(), (0, 0), (), True)
        routes = (
            Route("L", "T", 20_000_000, 200, False, link="direct", eligible_batches=batch_ids, session_runs=True),
            Route("W", "T", 100_000_000, 200, True, link="direct", eligible_batches=batch_ids, session_runs=True),
        )
        result = select_assignments(Snapshot(batches, (lan, wan, target), routes, (), link_slots=(("direct", 4),)))
        self.assertEqual(result.selections, ())
        self.assertEqual([(item.target_id, item.reason) for item in result.waiting], [("T", WAIT_FOR_SLOT)])

    def test_new_jobs_arriving_every_round_do_not_starve_older_jobs(self):
        now = [1_000_000]
        devices = [self.b, *(self.node(name, region) for name, region in (("C", 13), ("D", 14), ("E", 15), ("F", 16)))]
        for device in devices:
            self.pair_managers(device)
        runtime, sender = self.loopback(clock=lambda: now[0])
        jobs, receivers, verified, boots = [], [], [], {}

        def add_job():
            index = len(jobs)
            job, manifest = self.sized_job(sender, [devices[index]], 17, name=f"job-{index}.bin")
            jobs.append((job["job_id"], manifest))
            receivers.append(self.accept(sender, job, devices[index], forward=False)[0])
            verified.append([])

        def serve():
            """Report every member with its inventory, tick, ACK the one grant and return its job."""
            for index, receiver in enumerate(receivers):
                self._beat(receiver, boots.setdefault(index, str(uuid4())), {jobs[index][0]: verified[index]})
            self._beat(sender, boots.setdefault("sender", str(uuid4())),
                       {job_id: [0, 1, 2] for job_id, _ in jobs}, scoped=False)
            runtime.tick()
            issued = [(index, item) for index, receiver in enumerate(receivers)
                      for item in self.assignments(receiver, jobs[index][0]) if item["role"] == "RX"]
            self.assertEqual(len(issued), 1, issued)
            index, item = issued[0]
            self.assertNotIn("batch_assignments", item, "another job is waiting for the same TX")
            self._ack_single(receivers[index], jobs[index][0], item, jobs[index][1])
            verified[index].append(item["batch_id"])
            return index

        add_job()
        add_job()
        served = []
        with self._ticking(runtime):
            for round_ in range(5):
                if round_ >= 2:
                    add_job()
                served.append(serve())
                now[0] += 10_000
        # Each round serves the job that waited longest since its last grant,
        # or since it arrived. A newcomer every round still waits its turn.
        self.assertEqual(served, [0, 1, 0, 1, 2])

    def test_short_tail_on_a_single_batch_peer_does_not_split_the_file(self):
        third, fourth = self.node("C", 13), self.node("D", 14)
        for target in (self.b, third, fourth):
            self.pair_managers(target)
        runtime, sender = self.loopback()
        job, _ = self.sized_job(sender, [self.b, third, fourth], 16, tail_bytes=1024)
        job_id = job["job_id"]
        lan, _ = self.accept(sender, job, self.b, forward=True)
        receiver, _ = self.accept(sender, job, third, forward=False)
        wan, _ = self.accept(sender, job, fourth, forward=True)
        with runtime.transaction() as registry:
            registry.db.executemany(
                "INSERT INTO route_measurements VALUES (?, ?, ?, ?, ?)",
                ((peer.identity.device_id, third.identity.device_id, kind, registry.now_ms, rate)
                 for peer, kind, rate in ((self.a, "wan", 10_000_000), (self.b, "lan", 100_000_000),
                                          (fourth, "wan", 100_000_000))),
            )
        self.touch(lan, job_id, [0, 1, 2])
        self.touch(wan, job_id, [0, 1, 2])
        self.touch(sender, job_id, [0, 1, 2], scoped=False)
        self.touch(receiver, job_id, [])
        with runtime.transaction() as registry:
            # A legacy LAN peer can only open one batch per session.
            lan_id = self.b.identity.device_id
            registry.pending_slot_reports[lan_id] = replace(registry.slot_report(lan_id), batch_sessions=False)
        runtime.tick()
        offered, = self.assignments(receiver, job_id)
        self.assertEqual(offered["source_device_id"], fourth.identity.device_id)
        self.assertEqual([item["batch_id"] for item in offered["batch_assignments"]], [0, 1, 2])

    def test_seed_grant_grown_into_a_session_logs_its_whole_finish(self):
        third = self.node("C", 13)
        for target in (self.b, third):
            self.pair_managers(target)
        runtime, sender = self.loopback()
        job, _ = self.sized_job(sender, [self.b, third], 16, tail_bytes=1024)
        job_id = job["job_id"]
        seed, _ = self.accept(sender, job, self.b, forward=True)
        receiver, _ = self.accept(sender, job, third, forward=True)
        with runtime.transaction() as registry:
            registry.db.execute(
                "INSERT INTO route_measurements VALUES (?, ?, 'lan', ?, ?)",
                (self.b.identity.device_id, third.identity.device_id, registry.now_ms, 750_000_000),
            )
        self.touch(seed, job_id, [])
        self.touch(receiver, job_id, [])
        self.touch(sender, job_id, [0, 1, 2], tx=2, scoped=False)
        runtime.tick()
        offered, = self.assignments(seed, job_id)
        self.assertEqual([item["batch_id"] for item in offered["batch_assignments"]], [0, 1, 2])
        self.assertEqual(self.assignments(receiver, job_id), [])
        self._assert_logged_finish(job_id, [0, 1, 2], 16 * 1024**2 + 1024)

    def _assert_logged_finish(self, job_id, batch_ids, payload):
        record = next(item for item in reversed(fixtures.EmbeddedPlarsTests.trace(self))
                      if item["job_id"] == job_id and item["selections"])
        selection, = record["selections"]
        route, = [item for item in record["inputs"]["routes"]
                  if (item["source_id"], item["target_id"], item.get("link"))
                  == (selection["source_id"], selection["target_id"], selection.get("link"))]
        self.assertEqual(selection.get("batch_ids", [selection["batch_id"]]), batch_ids)
        self.assertEqual(selection["finish_in_ms"], route["setup_ms"] + route["verify_ms"]
                         + (payload * 8000 + route["goodput_bps"] - 1) // route["goodput_bps"])

    def test_equal_routes_without_setup_samples_spare_the_origin(self):
        self.assertEqual(self._source_with_setup(None), "peer")

    def test_learned_setup_changes_the_chosen_source(self):
        self.assertEqual(self._source_with_setup({"origin": 500, "peer": 30_000}), "origin")

    def _source_with_setup(self, setup):
        third = self.node("C", 13)
        for target in (self.b, third):
            self.pair_managers(target)
        runtime, sender = self.loopback()
        job, _ = self.sized_job(sender, [self.b, third], 8)
        job_id = job["job_id"]
        peer, _ = self.accept(sender, job, self.b, forward=True)
        receiver, _ = self.accept(sender, job, third, forward=False)
        sources = {"origin": self.a.identity.device_id, "peer": self.b.identity.device_id}
        with runtime.transaction() as registry:
            for name, device_id in sources.items():
                registry.db.execute("INSERT INTO route_measurements VALUES (?, ?, 'wan', ?, 100000000)",
                                    (device_id, third.identity.device_id, registry.now_ms))
                if setup is not None:
                    registry.db.execute("INSERT INTO route_setup_measurements VALUES (?, ?, 'wan', ?, ?)",
                                        (device_id, third.identity.device_id, registry.now_ms, setup[name]))
        self.touch(peer, job_id, [0])
        self.touch(sender, job_id, [0], scoped=False)
        self.touch(receiver, job_id, [])
        runtime.tick()
        offered, = self.assignments(receiver, job_id)
        return next(name for name, device_id in sources.items() if device_id == offered["source_device_id"])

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
        self._ack_single(receiver, job_id, offered, manifest)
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

    def test_one_origin_tx_seeds_the_lan_group_once_and_serves_the_remote_target(self):
        self.pair_managers(self.b)
        third, fourth = self.node("C", 13), self.node("D", 14)
        self.pair_managers(third)
        self.pair_managers(fourth)
        runtime, sender = self.loopback()
        job, manifest = self.make_job(sender, [self.b, third, fourth])
        job_id = job["job_id"]
        clients = {
            self.b.identity.device_id: self.accept(sender, job, self.b, forward=True)[0],
            third.identity.device_id: self.accept(sender, job, third, forward=True)[0],
            fourth.identity.device_id: self.accept(sender, job, fourth, forward=False)[0],
        }
        with runtime.transaction() as registry:
            registry.db.execute(
                "INSERT INTO route_measurements VALUES (?, ?, 'lan', ?, ?)",
                (self.b.identity.device_id, third.identity.device_id, registry.now_ms, 750_000_000),
            )
        verified = {device_id: set() for device_id in clients}
        # Keep each boot, as a running Node does (see _beat).
        origin = self.a.identity.device_id
        boots = {device_id: str(uuid4()) for device_id in (*clients, origin)}
        grants = []
        for _ in range(10):
            for device_id, client in clients.items():
                self._beat(client, boots[device_id], {job_id: sorted(verified[device_id])})
            self._beat(sender, boots[origin], {job_id: [0, 1]}, scoped=False)
            runtime.tick()
            issued = [(device_id, item) for device_id, client in clients.items()
                      for item in self.assignments(client, job_id) if item["role"] == "RX"]
            if not issued:
                break
            for device_id, item in issued:
                batches = [entry["batch_id"] for entry in item.get("batch_assignments", [item])]
                grants.append((item["source_device_id"], device_id, batches))
                if "batch_assignments" in item:
                    self._ack_session(clients[device_id], job_id, item, manifest)
                else:
                    self._ack_single(clients[device_id], job_id, item, manifest)
                verified[device_id].update(batches)
        self.assertEqual(grants[0][0], origin)
        self.assertEqual(len(grants[0][2]), 1, "a waiting receiver shares the only origin TX")
        group = {self.b.identity.device_id, third.identity.device_id}
        self.assertEqual(sorted(batch for source, target, batches in grants
                                if source == origin and target in group for batch in batches), [0, 1])
        self.assertTrue(all(source == self.b.identity.device_id
                            for source, target, _ in grants if target == third.identity.device_id))
        self.assertEqual(verified, {device_id: {0, 1} for device_id in clients})

    @staticmethod
    def _beat(client, boot, verified, *, rx=1, tx=1, scoped=True):
        """Report a device under a boot the caller keeps, as one step for the scheduler.

        A running Node keeps its boot. A new one drops the device from the
        reconciled state until it reconciles again. The device first reports
        no free slots, reconciles every job, then reports its slots, so a tick
        landing between two requests never grants on a half-updated view.
        """
        scope = {"job_scope": next(iter(verified))} if scoped else {}
        for free_rx, free_tx in ((0, 0), (rx, tx)):
            client.request("POST", "/v1/devices/me/heartbeat", body={
                "boot_id": boot, "free_rx_slots": free_rx, "free_tx_slots": free_tx, "active_assignment_ids": [],
            }, **scope)
            if not free_rx and not free_tx:
                for job_id, batches in verified.items():
                    client.request("POST", f"/v1/jobs/{job_id}/reconcile", key=str(uuid4()),
                                   body={"boot_id": boot, "verified_batch_ids": batches},
                                   **({"job_scope": job_id} if scoped else {}))

    @contextmanager
    def _ticking(self, runtime):
        """Tick after every controller request, so a background tick can land in any gap."""
        original = ControllerClient.request

        def request(client, *args, **kwargs):
            response = original(client, *args, **kwargs)
            runtime.tick()
            return response

        with patch.object(ControllerClient, "request", request):
            yield

    @staticmethod
    def _ack_single(client, job_id, granted, manifest):
        client.request("POST", f"/v1/assignments/{granted['assignment_id']}/ready",
                       key=str(uuid4()), job_scope=job_id)
        client.request("POST", f"/v1/assignments/{granted['assignment_id']}/ack",
                       key=str(uuid4()), job_scope=job_id,
                       body={"batch_sha256": manifest.batches[granted["batch_id"]].sha256})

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
