"""Invariants of limited PLARS sessions, on synthetic snapshots."""

import random
import unittest
from collections import Counter
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ratatoss.controller.config import ControllerConfig, load_embedded_plars
from ratatoss.controller.leases import LeaseProfile
from ratatoss.controller.plars import OPENING_BATCHES, PlarsScheduler
from ratatoss.controller.plars_policy import Mode, paths_for_mode
from ratatoss.controller.plars_flow import HANDOVER_MS, SLOW_AFTER_MS, Flow, read_flow
from ratatoss.controller.schedule import FixedSchedule, _RouteChooser
from ratatoss.plars_selection import (
    Batch, Device, Route, SharedResource, Snapshot, select_assignments,
)


SEED = 180_2026
MIB = 1024**2
LINK = 'direct'
ROOT = Path(__file__).resolve().parents[1]
PROFILE = '''
max_sessions = 4

[plars]
alpha = 0.25
tolerance_ms = 0
starvation_ms = 30000
cooldown_ms = 10000
min_gain_ms = 2000
min_gain_permille = 100
decision_log = "plars.jsonl"
mode = "swarm"

[plars.bottlenecks]
uplink = {capacity}

[links.direct]
max_sessions = 4
origin_resources = ["uplink"]
origin_wan = true
peer_resources = []
peer_wan = false
'''


def flow_of(rates=None, *, broken=(), slow=(), sending=('A',)):
    return Flow(rates or {}, frozenset(broken), frozenset(slow), frozenset(sending), frozenset(), frozenset())


def scheduler():
    policy = SimpleNamespace(telemetry=None)
    schedule = FixedSchedule({}, {LINK: 8}, 8)
    profile = LeaseProfile(8_000_000, 15_000, 0, 0, 120_000, 120_000)
    return PlarsScheduler(ControllerConfig(schedule, {LINK: profile}, plars=policy))


def custom_config(profile, capacity, targets):
    profiles = {LINK: profile}
    with patch.object(Path, 'open', return_value=BytesIO(PROFILE.format(capacity=capacity).encode())):
        max_sessions, slots, policy = load_embedded_plars(ROOT / 'embedded-plars.toml', profiles, 'A')
    schedule = FixedSchedule({('A', target): LINK for target in targets}, slots, max_sessions)
    return ControllerConfig(schedule, profiles, plars=policy)


def shape(count):
    return tuple(Batch(batch, MIB) for batch in range(count)), frozenset(range(count))


def origin(batches, slots=(0,)):
    return Device('A', True, True, batches, tx_slot_free_in_ms=slots,
                  can_transmit=True, is_origin=True)


def receiver(name, batches=frozenset(), *, rx=(0,), tx=(), **kwargs):
    return Device(name, True, True, batches, rx, tx, is_target=True,
                  can_transmit=bool(tx), **kwargs)


def path(source, target, batches, *, rate=8 * MIB, setup=0, **kwargs):
    return Route(source, target, rate, setup, link=LINK, eligible_batches=batches,
                 lease_setup_ms=setup, session_runs=True, **kwargs)


def unlimited(snapshot):
    return replace(snapshot, routes=tuple(replace(route, session_limit=None) for route in snapshot.routes))


def snapshot_for_random_case(rng):
    batches, all_ids = shape(rng.randint(1, 20))
    if rng.choice((False, True)):
        batches = (*batches[:-1], replace(batches[-1], size=rng.randint(1, 1000)))
    ready_times = (0, 0, 0, 6_000, 15_000)
    devices = [origin(all_ids, tuple(rng.choices(ready_times, k=rng.randint(1, 3))))]
    for name in 'BCDE'[:rng.randint(2, 4)]:
        held = frozenset(batch for batch in all_ids if rng.random() < 0.28)
        devices.append(receiver(name, held, rx=tuple(rng.choices(ready_times, k=rng.randint(1, 3))),
                                tx=tuple(rng.choices(ready_times, k=rng.randint(0, 2))),
                                idle_ms=rng.randint(0, 60_000), eta_ms=rng.randint(0, 30_000)))
    routes = []
    for source in devices:
        for target in devices[1:]:
            if source == target or not source.can_transmit or rng.random() < 0.2:
                continue
            allowed = frozenset(batch for batch in all_ids if rng.random() < 0.9)
            routes.append(replace(path(source.device_id, target.device_id, allowed,
                                       rate=rng.choice((4 * MIB, 8 * MIB, 24 * MIB)),
                                       setup=rng.choice((0, 2_000, 15_000)),
                                       resources=rng.choice(((), (), ('uplink',))),
                                       lease_goodput_bps=rng.choice((None, 4 * MIB))),
                                  session_runs=rng.choice((True, True, False))))
    leased = frozenset((target.device_id, batch) for target in devices[1:] for batch in all_ids
                       if batch not in target.verified_batches and rng.random() < 0.08)
    return Snapshot(batches, tuple(devices), tuple(routes),
                    resources=(SharedResource('uplink', rng.choice((0, 4 * MIB, 24 * MIB))),),
                    leased=leased, seed_first=rng.choice((True, False)), starvation_ms=30_000,
                    link_slots=((LINK, rng.randint(1, 6)),), max_selections=rng.randint(1, 7))


class SchedulingTests(unittest.TestCase):
    def check_grants(self, snapshot, result):
        used = set(snapshot.leased)
        tx, rx, links = Counter(), Counter(), Counter()
        routes = {(r.source_id, r.target_id, r.link): r for r in snapshot.routes}
        devices = {device.device_id: device for device in snapshot.devices}
        for grant in result.selections:
            route = routes[grant.source_id, grant.target_id, grant.link]
            run = grant.batch_ids or (grant.batch_id,)
            if route.session_limit is not None:
                self.assertLessEqual(len(run), route.session_limit)
            self.assertIn(grant.batch_id, run)
            for batch in run:
                key = grant.target_id, batch
                self.assertNotIn(key, used)
                self.assertNotIn(batch, devices[grant.target_id].verified_batches)
                self.assertIn(batch, devices[grant.source_id].verified_batches)
                if route.eligible_batches is not None:
                    self.assertIn(batch, route.eligible_batches)
                used.add(key)
            tx[grant.source_id] += 1
            rx[grant.target_id] += 1
            links[grant.link] += 1
        for device in devices.values():
            self.assertLessEqual(tx[device.device_id], device.tx_slot_free_in_ms.count(0))
            self.assertLessEqual(rx[device.device_id], device.rx_slot_free_in_ms.count(0))
        for link, slots in snapshot.link_slots:
            self.assertLessEqual(links[link], slots)
        if snapshot.max_selections is not None:
            self.assertLessEqual(len(result.selections), snapshot.max_selections)

    def take_turns(self, snapshot, unanswered=frozenset(), external=(), engine=None, **flow):
        engine = engine or scheduler()
        engine.flow = flow_of(**flow)
        limited = engine.open_receivers(snapshot, unanswered, external)
        return limited, select_assignments(limited)

    def test_seeded_random_invariants(self):
        rng = random.Random(SEED)
        stalled = Counter()
        first_stall = {}
        for index in range(400):
            snapshot = snapshot_for_random_case(rng)
            explicit = replace(snapshot, routes=tuple(
                replace(route, session_limit=rng.choice((None, 1, 4, 8))) if route.session_runs else route
                for route in snapshot.routes
            ))
            baseline = select_assignments(unlimited(snapshot))
            limited, turns_result = self.take_turns(snapshot, rng.choice((frozenset(), frozenset({'pending'}))))
            for name, current, result in (
                ('unlimited', snapshot, baseline), ('select_assignments', explicit, select_assignments(explicit)),
                ('open_receivers', limited, turns_result),
            ):
                with self.subTest(seed=SEED, case=index, selector=name):
                    self.check_grants(current, result)
                if baseline.selections and not result.selections:
                    stalled[name] += 1
                    first_stall.setdefault(name, (index, baseline.selections, result.waiting))
        self.assertFalse(stalled, f'seed={SEED}; stalled={dict(stalled)}; first={first_stall}')

    def test_ready_peer_does_not_lose_work_to_waiting_capped_route(self):
        batches, ids = shape(8)
        peer = Device('P', True, True, ids, tx_slot_free_in_ms=(0,), can_transmit=True)
        snapshot = Snapshot(batches, (origin(ids, (10_000,)), peer, receiver('B')),
                            (path('A', 'B', ids), path('P', 'B', ids, rate=4 * MIB)),
                            link_slots=((LINK, 2),))
        baseline, = select_assignments(snapshot).selections
        self.assertEqual((baseline.source_id, baseline.finish_in_ms), ('P', 16_000))
        limited, result = self.take_turns(snapshot, frozenset({'pending'}))
        self.assertEqual(limited.routes[0].session_limit, OPENING_BATCHES)
        self.assertTrue(result.selections, result.waiting)

    def test_turn_calculation_keeps_existing_explicit_caps(self):
        batches, ids = shape(8)
        snapshot = Snapshot(batches, (origin(ids), receiver('B')),
                            (path('A', 'B', ids, session_limit=1),), link_slots=((LINK, 1),))
        limited, result = self.take_turns(snapshot, frozenset({'pending'}))
        self.assertEqual((limited.routes[0].session_limit, len(result.selections[0].batch_ids)), (1, 1))

    def test_relay_sessions_stay_short_and_one_per_receiver(self):
        batches, ids = shape(64)
        batches = tuple(replace(batch, size=8 * MIB) for batch in batches)
        config = scheduler().config
        config = replace(config, schedule=replace(config.schedule, relay_links=frozenset({'relay'})))
        snapshot = Snapshot(batches, (origin(ids), receiver('B')),
                            (path('A', 'B', ids), replace(path('A', 'B', ids), link='relay')),
                            link_slots=((LINK, 2), ('relay', 2)))
        for rate, expected in ((None, OPENING_BATCHES), (MIB, OPENING_BATCHES), (32 * MIB * 8, 16), (4 * MIB * 8, 15)):
            with self.subTest(rate=rate):
                task = PlarsScheduler(config)
                task.flow = replace(flow_of(), relay_rates={('A', 'B'): rate} if rate else {})
                direct, relay = task.open_receivers(snapshot, frozenset(), ()).routes
                self.assertIsNone(direct.session_limit)
                self.assertEqual(relay.session_limit, expected)
        task.flow = replace(flow_of(), relayed=frozenset({'B'}))
        self.assertEqual([route.link for route in task.one_relay(snapshot).routes], [LINK])

    def test_an_allowed_relay_carries_what_only_a_broken_direct_pair_covers(self):
        batches, ids = shape(4)
        relay = replace(path('A', 'B', ids), link='relay', session_runs=False)
        snapshot = Snapshot(batches, (origin(ids), receiver('B')), (path('A', 'B', ids), relay),
                            link_slots=((LINK, 2), ('relay', 2)))
        for broken, links in ((frozenset(), {LINK}), (frozenset({('A', 'B')}), {LINK, 'relay'})):
            with self.subTest(broken=bool(broken)):
                kept, _ = paths_for_mode(snapshot, Mode('swarm'), frozenset({'relay'}),
                                         allow_relay_fallback=True, broken=broken)
                self.assertEqual({route.link for route in kept.routes if route.eligible_batches}, links)

    def test_a_receiver_tries_healthy_paths_then_its_relay_then_broken_paths(self):
        batches, ids = shape(8)
        peer = Device('P', True, True, ids, tx_slot_free_in_ms=(0,), can_transmit=True)
        config = scheduler().config
        task = PlarsScheduler(replace(config, schedule=replace(config.schedule, relay_links=frozenset({'relay'}))))
        task.flow = flow_of(broken={('A', 'B'), ('A', 'C')})
        relay = {name: replace(path('A', name, ids), link='relay') for name in 'BC'}
        direct = {name: path('A', name, ids) for name in 'BC'}
        devices = origin(ids, (0, 0)), peer, receiver('B'), receiver('C')

        def links(*routes):
            snapshot = Snapshot(batches, devices, routes, link_slots=((LINK, 4), ('relay', 4)))
            _, result = task.yield_broken(snapshot)
            return {item.target_id: (item.source_id, item.link) for item in result.selections}

        self.assertEqual(links(direct['B'], relay['B'], path('P', 'B', ids, rate=MIB)), {'B': ('P', LINK)})
        self.assertEqual(links(direct['B'], relay['B'], direct['C']), {'B': ('A', 'relay'), 'C': ('A', LINK)})
        # A receiver with a healthy pair does not push back one that only has its relay.
        devices = origin(ids), replace(devices[2], idle_ms=99_000), replace(devices[3], idle_ms=0)
        task.flow = flow_of(broken={('A', 'B')})
        self.assertEqual(links(direct['B'], relay['B'], direct['C']), {'B': ('A', 'relay')})

    def test_empty_and_single_batch(self):
        for count in (0, 1):
            with self.subTest(count=count):
                batches, ids = shape(count)
                snapshot = Snapshot(batches, (origin(ids), receiver('B'), receiver('C')),
                                    tuple(path('A', dst, ids) for dst in 'BC'), link_slots=((LINK, 2),))
                limited, result = self.take_turns(snapshot)
                self.check_grants(limited, result)
                self.assertEqual(len(result.selections), count)
                if count:
                    self.assertEqual(result.selections[0].batch_ids, (0,))

    def test_other_job_shortens_a_session_only_if_it_competes(self):
        batches, ids = shape(8)
        sender, target = origin(ids), receiver('B')
        snapshot = Snapshot(batches, (sender, target), (path('A', 'B', ids),),
                            link_slots=((LINK, 3),))
        for same_source, expected in ((True, OPENING_BATCHES), (False, len(ids))):
            with self.subTest(same_source=same_source):
                other_sender = sender if same_source else replace(sender, device_id='P')
                external = ((other_sender, receiver('C'), path(other_sender.device_id, 'C', ids),
                             ids, {batch.batch_id: batch.size for batch in batches}),)
                limited, result = self.take_turns(snapshot, external=external)
                self.check_grants(limited, result)
                self.assertEqual(len(result.selections[0].batch_ids), expected)

    def test_opening_receiver_in_other_job_shortens_an_already_capped_turn(self):
        batches, ids = shape(100)
        batches = tuple(replace(batch, size=8 * MIB) for batch in batches)
        sender = origin(ids)
        devices = (sender, receiver('B', frozenset({0})), receiver('C', frozenset({0})))
        routes = tuple(path('A', dst, ids, rate=20_000_000, setup=15_000, lease_goodput_bps=20_000_000)
                       for dst in 'BC')
        snapshot = Snapshot(batches, devices, routes, link_slots=((LINK, 3),))
        external = ((sender, receiver('D'), path('A', 'D', ids), ids,
                     {batch.batch_id: batch.size for batch in batches}),)
        limited, result = self.take_turns(snapshot, external=external)
        self.check_grants(limited, result)
        selection, = result.selections
        self.assertLessEqual(len(selection.batch_ids), OPENING_BATCHES, f'ETA={selection.finish_in_ms} ms')

    def test_selected_run_matches_actual_session_with_custom_profile(self):
        batches, ids = shape(8)
        batches = (*batches[:-1], replace(batches[-1], size=1024))
        profile = LeaseProfile(8_000_000, 1_000, 0, 0, 4_000, 4_000)
        devices = (origin(ids), receiver('B'))
        config = custom_config(profile, profile.min_goodput_bps, 'B')
        engine = PlarsScheduler(config)
        registry = SimpleNamespace(rows=lambda *_: [])
        chooser = _RouteChooser(registry, config.schedule, config.lease_profiles)
        routes, _, _ = engine.routes(chooser, 'job', devices, batches, frozenset())
        route, = routes
        self.assertEqual(route.eligible_batches, ids)
        snapshot = Snapshot(batches, devices, (replace(route, session_runs=True),),
                            resources=(SharedResource('uplink', 1_000_000),), link_slots=((LINK, 1),))
        limited, result = self.take_turns(snapshot, frozenset({'pending'}), engine=engine)
        selection, = result.selections
        reserved = {(selection.target_id, batch) for batch in selection.batch_ids}
        granted = engine.session_batches(limited, limited.routes[0], selection, reserved)
        self.assertEqual(granted, selection.batch_ids, f'ETA={selection.finish_in_ms} ms')


class BrokenPairTests(unittest.TestCase):
    """A retry of a broken pair only uses what healthy pairs leave over."""

    def targets(self, *, tx, links=2, most=None):
        batches, ids = shape(2)
        snapshot = Snapshot(
            batches, (origin(ids, tx), receiver('B'), receiver('C', idle_ms=60_000)),
            (path('A', 'B', ids, resources=('uplink',)), path('A', 'C', ids, resources=('uplink',))),
            resources=(SharedResource('uplink', 100 * MIB),), link_slots=((LINK, links),),
            starvation_ms=30_000, max_selections=most)
        engine = scheduler()
        engine.flow = flow_of({('A', 'B'): 8 * MIB}, broken=[('A', 'C')])
        _, result = engine.yield_broken(snapshot)
        return {item.target_id for item in result.selections}

    def test_a_starved_broken_pair_does_not_take_the_last_slot(self):
        self.assertEqual(self.targets(tx=(0,)), {'B'})
        self.assertEqual(self.targets(tx=(0, 0), links=1), {'B'})
        self.assertEqual(self.targets(tx=(0, 0), most=1), {'B'})

    def test_a_broken_pair_is_retried_in_a_free_slot(self):
        self.assertEqual(self.targets(tx=(0, 0)), {'B', 'C'})


class CrossingTests(unittest.TestCase):
    """The origin sends a batch once when a proven peer can pass it on."""

    def eligible(self, flow, *, leased=frozenset(), peer_batches=frozenset({0, 1})):
        batches, ids = shape(8)
        peer = Device('P', True, True, peer_batches, (0,), (0,), can_transmit=True)
        snapshot = Snapshot(batches, (origin(ids), peer, receiver('B')),
                            (path('A', 'B', ids), path('P', 'B', ids), path('A', 'P', ids)), leased=leased)
        engine = scheduler()
        engine.flow = flow
        return ids - engine.keep_crossing(snapshot).routes[0].eligible_batches

    def test_origin_leaves_batches_to_a_measured_peer(self):
        proven = {('P', 'B'): 5 * MIB, ('A', 'B'): 8 * MIB}
        leased = frozenset({('P', 2), ('P', 3)})
        self.assertEqual(self.eligible(flow_of(proven), leased=leased), {0, 1, 2, 3})
        self.assertEqual(self.eligible(flow_of(proven, slow=[('A', 'P')]), leased=leased), {0, 1},
                         "a slow session is no promise that the peer gets the batch soon")

    def test_origin_keeps_batches_of_an_unknown_broken_or_slow_peer(self):
        self.assertEqual(self.eligible(flow_of({('A', 'B'): 8 * MIB})), set())
        self.assertEqual(self.eligible(flow_of({('P', 'B'): 5 * MIB}, broken=[('P', 'B')])), set())
        self.assertEqual(self.eligible(flow_of({('P', 'B'): MIB, ('A', 'B'): 8 * MIB})), set())

    def test_an_unmeasured_receiver_counts_as_fast_as_the_best_other_pair(self):
        slow_peer = {('P', 'B'): MIB, ('A', 'P'): 8 * MIB}
        self.assertEqual(self.eligible(flow_of(slow_peer)), set())
        self.assertEqual(self.eligible(flow_of({**slow_peer, ('P', 'B'): 5 * MIB})), {0, 1})

    def test_a_free_origin_joins_once_a_peer_holds_every_batch(self):
        proven, everything = {('P', 'B'): 5 * MIB, ('A', 'B'): 8 * MIB}, frozenset(range(8))
        self.assertEqual(self.eligible(flow_of(proven, sending=['P']), peer_batches=everything), set())
        self.assertEqual(self.eligible(flow_of(proven), peer_batches=everything), everything,
                         "a busy origin still leaves the work to the peer")

    def test_origin_does_not_wait_for_a_peer_without_a_route(self):
        # An offline peer, or a pair in its retry pause, has no route.
        batches, ids = shape(8)
        peer = Device('P', False, True, ids, (0,), (0,), can_transmit=True)
        snapshot = Snapshot(batches, (origin(ids), peer, receiver('B')), (path('A', 'B', ids),))
        engine = scheduler()
        engine.flow = flow_of({('P', 'B'): 5 * MIB})
        self.assertEqual(engine.keep_crossing(snapshot).routes[0].eligible_batches, ids)


class OrderTests(unittest.TestCase):
    def order(self, *targets, limit=OPENING_BATCHES):
        batches, ids = shape(16)
        snapshot = Snapshot(batches, (origin(ids), *targets),
                            tuple(path('A', target.device_id, ids) for target in targets),
                            link_slots=((LINK, 2),), opening_batches=limit)
        return select_assignments(snapshot).selections[0]

    def test_a_receiver_that_can_forward_to_more_others_goes_first(self):
        some = frozenset(range(4))
        self.assertEqual(self.order(receiver('B', some), receiver('C', some, reach=2)).target_id, 'C')

    def test_a_receiver_about_to_finish_goes_before_it(self):
        self.assertEqual(self.order(receiver('B', frozenset(range(12))),
                                    receiver('C', frozenset(range(4)), reach=2)).target_id, 'B')

    def test_a_later_receiver_opens_at_the_end_of_the_file(self):
        batches, ids = shape(16)
        targets = receiver('B', frozenset(range(4)), rx=()), receiver('C')
        routes = tuple(path('A', name, ids, session_limit=OPENING_BATCHES) for name in 'BC')
        snapshot = Snapshot(batches, (origin(ids), *targets), routes, link_slots=((LINK, 2),),
                            opening_batches=OPENING_BATCHES)
        selection, = select_assignments(snapshot).selections
        self.assertEqual((selection.target_id, selection.batch_ids), ('C', (12, 13, 14, 15)))


class FlowTests(unittest.TestCase):
    NOW = 1_000_000

    def flow(self, rates, *, age_ms=0, batches=8, closed=(), origin='O', seeded=0, link=LINK):
        """Read the flow while A sends ``batches`` batches of 8 MiB to B."""
        live = [{'job_id': 'job', 'batch_id': batch, 'source_device_id': 'A', 'target_device_id': 'B',
                 'session_id': 'one', 'assignment_id': str(batch), 'created_at_ms': self.NOW - age_ms,
                 'relay_profile': link}
                for batch in range(batches)]
        registry = SimpleNamespace(now_ms=self.NOW, rows=lambda sql, _=(): (
            [{'job_id': 'job', 'origin': origin, 'seeded': seeded}] if 'AS seeded' in sql else
            [{'batch_id': batch, 'size_bytes': 8 * MIB} for batch in range(batches)]
            if 'job_batches' in sql else list(closed)))
        measured = {(source, target, 'direct'): {'goodput_bps': rate} for (source, target), rate in rates.items()}
        return read_flow(registry, live, measured, lambda *_pair: LINK)

    def test_next_session_opens_only_when_the_current_one_ends_soon(self):
        rate = {('A', 'B'): 8 * MIB}
        soon = HANDOVER_MS // 8000
        self.assertEqual(self.flow(rate, batches=soon).free_slots('TX', 'A', 1, 1), 1)
        self.assertEqual(self.flow(rate, batches=soon + 1).free_slots('TX', 'A', 1, 1), 0)

    def test_a_relay_session_leaves_both_ends_open_for_a_direct_one(self):
        flow = self.flow({}, link='relay')
        self.assertEqual((flow.free_slots('RX', 'B', 1, 1), flow.free_slots('TX', 'A', 1, 1)), (1, 1))
        self.assertEqual(flow.relayed, {'B'})
        self.assertEqual(self.flow({}).free_slots('RX', 'B', 1, 1), 0)

    def test_an_idle_device_starts_one_session_and_an_older_node_never_two(self):
        flow = self.flow({('A', 'B'): 8 * MIB}, batches=1)
        self.assertEqual(flow.free_slots('TX', 'C', 2, 0), 1)
        self.assertEqual(flow.free_slots('TX', 'A', 0, 1), 0, "a Node with one slot reports none free")

    def test_a_slow_receiver_stops_holding_the_sender_after_the_timeout(self):
        rates = {('A', 'B'): MIB, ('A', 'C'): 8 * MIB}
        self.assertEqual(self.flow(rates, age_ms=SLOW_AFTER_MS - 1).next_tx, frozenset())
        late = self.flow(rates, age_ms=SLOW_AFTER_MS)
        self.assertEqual((late.next_tx, late.slow), ({'A'}, {('A', 'B')}))
        self.assertEqual(late.next_rx, frozenset(), "the slow receiver itself gets no second session")
        near = self.flow({('A', 'B'): 5 * MIB, ('A', 'C'): 8 * MIB}, age_ms=SLOW_AFTER_MS)
        self.assertEqual((near.next_tx, near.slow), (frozenset(), frozenset()))

    def test_only_a_clearly_faster_origin_serves_two_receivers(self):
        rates = {('A', 'B'): 4 * MIB, ('B', 'C'): 2 * MIB}
        self.assertEqual(self.flow(rates, origin='A').next_tx, {'A'})
        self.assertEqual(self.flow({**rates, ('B', 'C'): 2 * MIB + 1}, origin='A').next_tx, frozenset())
        self.assertEqual(self.flow(rates).next_tx, frozenset(), "a peer keeps its uplink for one receiver")
        self.assertEqual(self.flow({}, origin='A').next_tx, frozenset(), "nothing measured yet")

    def test_a_receiver_that_got_nothing_tries_a_second_sender(self):
        def ended(source, delivered, at_ms):
            return {'source_device_id': source, 'target_device_id': 'B', 'relay_profile': LINK,
                    'delivered': delivered, 'lost': not delivered, 'ended_at_ms': at_ms}

        lost, worked = ended('C', 0, 1), ended('D', 1, 2)
        self.assertEqual(self.flow({}, closed=[lost]).free_slots('RX', 'B', 1, 1), 1)
        self.assertEqual(self.flow({}, closed=[lost, worked]).free_slots('RX', 'B', 1, 1), 0)

    def test_a_loss_on_another_profile_does_not_mark_the_pair(self):
        def lost(link):
            return {'source_device_id': 'A', 'target_device_id': 'C', 'relay_profile': link,
                    'delivered': 0, 'lost': 1, 'ended_at_ms': 1}

        self.assertEqual(self.flow({}, closed=[lost(LINK)]).broken, {('A', 'C')})
        self.assertEqual(self.flow({}, closed=[lost('old-direct')]).broken, frozenset())

    def test_an_origin_opens_a_second_session_while_no_peer_is_measured(self):
        self.assertEqual(self.flow({('A', 'B'): MIB // 2}, origin='A').next_tx, {'A'})

    def test_a_receiver_opens_for_a_free_origin_once_every_batch_is_seeded(self):
        self.assertEqual(self.flow({}, seeded=1).next_rx, {'B'})
        self.assertEqual(self.flow({}, seeded=0).next_rx, frozenset())
        self.assertEqual(self.flow({}, seeded=1, origin='A').next_rx, frozenset(), "the origin already serves it")
