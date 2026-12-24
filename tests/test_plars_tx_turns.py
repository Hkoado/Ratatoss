"""Turns on the origin's only TX slot, replayed through the installed controller.

The network model below is synthetic. Setup and batch times are rounded from the
512 MiB four-machine run in #11, and a route without a time never connects.
"""

import heapq
import unittest
from collections import defaultdict
from types import SimpleNamespace
from uuid import uuid4

from ratatoss.controller import connections, leases
from ratatoss.controller.plars import OPENING_BATCHES
from ratatoss.plars_selection import Batch, Device, Route, Snapshot, select_assignments

import test_embedded_plars as fixtures
import test_paired_batch_sessions as sessions

BATCH_COUNT = 64
# Paused routes are looked at again at least this often.
STEP_MS = 5_000
FAIL_AFTER_MS = 18_000


class Replay:
    """Drive one job on a virtual clock with one RX and one TX slot per device."""

    def __init__(self, case, targets, network, *, size_mib=512, forward=True, name="scheduler.bin"):
        self.now = 1_800_000_000_000
        self.start = self.now
        self.case = case
        self.network = network
        self.forward = forward
        self.managers = dict(targets)
        for manager in self.managers.values():
            case.pair_managers(manager)
        self.runtime, self.sender = case.loopback(clock=lambda: self.now)
        # Only this replay ticks. The server's own loop would act between steps.
        self.tick, self.runtime.tick = self.runtime.tick, lambda: None
        self.job, self.manifest = case.sized_job(self.sender, list(self.managers.values()), size_mib, name=name)
        self.job_id = self.job["job_id"]
        self.batches = list(range(len(self.manifest.batches)))
        self.names = {case.a.identity.device_id: "A",
                      **{manager.identity.device_id: name for name, manager in self.managers.items()}}
        self.ids = {name: device for device, name in self.names.items()}
        self.clients = {}
        self.verified = {"A": set(self.batches), **{name: set() for name in self.managers}}
        self.boots = {name: str(uuid4()) for name in self.verified}
        self.active = {name: {} for name in self.verified}
        self.reconciled = set()
        self.offline = set()
        self.events = []
        self.sessions = []
        self.acks = {name: [] for name in self.managers}
        self.done = {}

    @property
    def first_ack(self):
        return {name: times[0] for name, times in self.acks.items() if times}

    @property
    def elapsed(self):
        return self.now - self.start

    def accept(self, name):
        self.clients[name] = self.case.accept(self.sender, self.job, self.managers[name], forward=self.forward)[0]

    def beat(self, registry, name):
        device, roles = self.ids[name], list(self.active[name].values())
        connections.heartbeat(registry, device, self.boots[name], int("RX" not in roles), int("TX" not in roles),
                              sorted(self.active[name]), batch_sessions=True)
        if name not in self.reconciled:
            connections.reconcile(registry, device, self.job_id, self.boots[name], sorted(self.verified[name]))
            self.reconciled.add(name)

    def begin(self, registry, name):
        """Start the sessions this receiver was granted since the last step."""
        device, runtime = self.ids[name], self.runtime
        for item in leases.list_assignments(registry, device, runtime.codes, job_id=self.job_id)["assignments"]:
            if item["role"] != "RX" or item["assignment_id"] in self.active[name]:
                continue
            source = self.names[item["source_device_id"]]
            members = item.get("batch_assignments", [item])
            session = SimpleNamespace(source=source, target=name, at=self.elapsed, key=item["assignment_id"],
                                      batches=[member["batch_id"] for member in members], failed=False)
            self.sessions.append(session)
            self.active[name][session.key] = "RX"
            self.active[source][session.key] = "TX"
            leases.ready(registry, device, session.key, runtime.codes, runtime.config.lease_profiles)
            timing = self.network(source, name, self.elapsed)
            if timing is None:
                heapq.heappush(self.events, (self.now + FAIL_AFTER_MS, len(self.sessions), -1, session, None, None))
                continue
            setup_ms, batch_ms = timing
            for index, member in enumerate(members):
                heapq.heappush(self.events, (self.now + setup_ms + (index + 1) * batch_ms,
                                             len(self.sessions), index, session, member, timing))

    def finish(self, registry, session, member, timing):
        device = self.ids[session.target]
        if member is None:
            session.failed = True
            leases.fail(registry, device, session.key, "DIRECT_PATH_UNAVAILABLE")
        else:
            batch_id = member["batch_id"]
            self.case.assertNotIn(batch_id, self.verified[session.target], "a verified batch was sent again")
            setup_ms, batch_ms = timing
            leases.ack(registry, device, member["assignment_id"], self.manifest.batches[batch_id].sha256,
                       measurement=leases.RouteMeasurement("wan", batch_ms * 1_000_000, registry.now_ms, setup_ms))
            self.verified[session.target].add(batch_id)
            self.acks[session.target].append(self.elapsed)
            if len(self.verified[session.target]) == len(self.batches):
                self.done[session.target] = self.elapsed
        if member is None or batch_id == session.batches[-1]:
            for name in (session.source, session.target):
                self.active[name].pop(session.key)

    def step(self):
        present = [name for name in ("A", *self.clients) if name not in self.offline]
        with self.runtime.transaction() as registry:
            while self.events and self.events[0][0] <= self.now:
                *_, session, member, timing = heapq.heappop(self.events)
                self.finish(registry, session, member, timing)
            for name in present:
                self.beat(registry, name)
        self.tick()
        with self.runtime.transaction() as registry:
            for name in present[1:]:
                self.begin(registry, name)

    def run(self, accept_at, *, until=None, limit_ms=3_000_000):
        pending = dict(accept_at)
        while self.elapsed < limit_ms:
            for name in [name for name, at in pending.items() if at <= self.elapsed]:
                del pending[name]
                self.accept(name)
            self.step()
            if until is not None and until(self):
                return self
            if not pending and len(self.done) == len(self.managers):
                return self
            self.now = min([self.now + STEP_MS, *(event[0] for event in self.events[:1]),
                            *(self.start + at for at in pending.values())])
        return self

    def from_origin(self):
        return [session for session in self.sessions if session.source == "A"]


def four_machines(source, target, _elapsed):
    """W1 has no working path to the other receivers, as in the 512 MiB run."""
    if "W1" in (source, target) and "A" not in (source, target):
        return None
    return {("A", "W1"): (16_000, 4_000), ("A", "MAC"): (18_000, 4_000), ("A", "W2"): (14_000, 4_000)}.get(
        (source, target), (15_000, 2_700))


def all_connected(source, _target, _elapsed):
    return (15_000, 4_000) if source == "A" else (15_000, 2_700)


class TxTurnTests(fixtures.Fixture):
    pair_managers = fixtures.EmbeddedPlarsTests.pair_managers
    loopback = fixtures.EmbeddedPlarsTests.loopback
    accept = fixtures.EmbeddedPlarsTests.accept
    assignments = staticmethod(fixtures.EmbeddedPlarsTests.assignments)
    sized_job = sessions.PairedBatchSessionTests.sized_job

    def replay(self, network, *, names=("W1", "W2", "MAC"), **options):
        managers = [self.b, *(self.node(name, 13 + index) for index, name in enumerate(names[1:]))]
        return Replay(self, zip(names, managers), network, **options)

    def test_late_receivers_get_a_turn_before_the_first_one_has_the_file(self):
        replay = self.replay(four_machines).run(
            {"W1": 0, "W2": 9_000, "MAC": 24_000}, until=lambda run: len(run.first_ack) == 3)
        first, second = replay.from_origin()[:2]
        self.assertEqual((first.target, first.at), ("W1", 0), "a ready receiver starts at once")
        self.assertLessEqual(len(first.batches), OPENING_BATCHES)
        self.assertNotEqual(second.target, "W1")
        self.assertNotIn("W2", {session.target for session in replay.from_origin()},
                         "W2 gets its batches from MAC, so the origin sends them once")
        self.assertLess(max(replay.first_ack.values()), 150_000)

    def test_a_single_receiver_keeps_one_long_session(self):
        replay = self.replay(all_connected, names=("W1",)).run({"W1": 0})
        self.assertEqual([len(session.batches) for session in replay.sessions], [BATCH_COUNT])

    def first_session_beside_an_open_offer(self, accepted_ms):
        replay = self.replay(all_connected, names=("W1", "W2"), size_mib=64)
        replay.now += accepted_ms
        replay.run({"W1": accepted_ms}, until=lambda run: run.sessions)
        session, = replay.sessions
        self.assertEqual(session.target, "W1", "an unanswered offer never gets a lease")
        return len(session.batches)

    def test_a_fresh_offer_shortens_the_session(self):
        self.assertEqual(self.first_session_beside_an_open_offer(59_999), OPENING_BATCHES)

    def test_an_offer_open_for_a_minute_no_longer_shortens_the_session(self):
        self.assertEqual(self.first_session_beside_an_open_offer(60_000), 8)

    def test_an_offline_receiver_without_batches_does_not_shorten_sessions(self):
        replay = self.replay(all_connected, names=("W1", "W2"), size_mib=64)
        replay.offline.add("W2")
        replay.run({"W2": 0, "W1": 0}, until=lambda run: run.sessions)
        session, = replay.sessions
        self.assertEqual((session.target, len(session.batches)), ("W1", 8))

    def test_only_a_gained_batch_restarts_the_waiting_clock(self):
        replay = self.replay(lambda source, target, _: None, names=("W1", "W2"), size_mib=64)
        waits = []

        def record(run):
            with run.runtime.transaction(write=False) as registry:
                busy = defaultdict(list)
                _, devices = run.runtime._plars.members(registry, run.job_id, run.ids["A"], busy, busy)
            waits.append((run.elapsed, {run.names[device.device_id]: device.idle_ms for device in devices}))
            return run.elapsed > 90_000

        replay.run({"W1": 0, "W2": 0}, until=record)
        self.assertGreater(sum(session.failed for session in replay.sessions), 2)
        for elapsed, idle in waits:
            self.assertEqual((idle["W1"], idle["W2"]), (elapsed, elapsed))

    def test_a_receiver_that_keeps_failing_does_not_hold_back_the_others(self):
        def network(source, target, elapsed):
            return None if target == "W1" else all_connected(source, target, elapsed)

        replay = self.replay(network).run(
            {"W1": 0, "W2": 0, "MAC": 0}, until=lambda run: len(run.done) == 2)
        self.assertEqual(set(replay.done), {"W2", "MAC"})
        self.assertGreater(sum(session.target == "W1" for session in replay.sessions), 2, "W1 is still retried")
        self.assertLess(max(replay.first_ack.values()), 120_000)

    def test_isolated_receivers_all_finish_from_the_origin(self):
        def network(source, _target, _elapsed):
            return (15_000, 4_000) if source == "A" else None

        replay = self.replay(network, size_mib=128).run({"W1": 0, "W2": 9_000, "MAC": 24_000})
        self.assertEqual(set(replay.done), {"W1", "W2", "MAC"})
        # finish() also checks that no verified batch is sent again.
        self.assertEqual(sum(len(session.batches) for session in replay.from_origin() if not session.failed), 48)


class SessionLimitTests(unittest.TestCase):
    """The limit is part of ranking, reservation and the granted run."""

    def snapshot(self, limit, *, held=(), missing=range(12), **options):
        batches = tuple(Batch(batch_id, 8 * 1024**2) for batch_id in range(12))
        every = frozenset(range(12))
        origin = Device("A", True, True, every, (), (0,), False, True, True)
        peer = Device("P", True, True, frozenset(held), (), (), True, True)
        target = Device("T", True, True, every - frozenset(missing), (0,), (0,), True, True)
        route = Route("A", "T", 16_000_000, 15_000, True, link="direct", eligible_batches=every,
                      session_runs=True, session_limit=limit)
        return Snapshot(batches, (origin, peer, target), (route,), link_slots=(("direct", 4),), **options)

    def chosen(self, *args, **options):
        selection, = select_assignments(self.snapshot(*args, **options)).selections
        return selection

    def test_estimate_covers_the_limited_run(self):
        limited, full = self.chosen(4), self.chosen(None)
        self.assertEqual((limited.batch_ids, len(full.batch_ids)), ((0, 1, 2, 3), 12))
        self.assertEqual(limited.finish_in_ms, 15_000 + 4 * 8 * 1024**2 * 8 * 1000 // 16_000_000 + 1)
        self.assertEqual(limited.origin_bytes, 4 * 8 * 1024**2)

    def test_limited_run_prefers_batches_no_forwarder_has(self):
        self.assertEqual(self.chosen(4, held=(0, 1, 2, 3)).batch_ids, (4, 5, 6, 7))

    def test_limited_run_stops_at_a_hole_and_at_the_end(self):
        self.assertEqual(self.chosen(4, missing=(2, 3, 9)).batch_ids, (9,))
        self.assertEqual(self.chosen(4, missing=(10, 11)).batch_ids, (10, 11))
