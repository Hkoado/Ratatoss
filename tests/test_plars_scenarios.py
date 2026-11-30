"""Deterministic A/B/C/D routing scenarios for PLARS selection and its tick log.

Every value here is synthetic and chosen for easy arithmetic. None of it is a
measurement; #10 takes operating values from the measured profiles.

One batch is 8,000,000 bytes, i.e. 64 Mbit, so 64 Mbit/s moves it in 1,000 ms.
"""

import itertools
import json
import random
import unittest
from dataclasses import replace

from ratatoss.plars_cooldown import (
    COOLDOWN_BELOW_RELATIVE,
    KEEP,
    NOT_STARTED,
    CooldownConfig,
    CurrentPlan,
    PlanOption,
    decide,
)
from ratatoss.plars_decision_log import SCHEMA, dumps, tick_record
from ratatoss.plars_selection import (
    LEASE_BUDGET,
    LONGEST_ETA_FIRST,
    NO_BANDWIDTH,
    NO_CANDIDATE,
    SHORTEST_ETA_FIRST,
    WAIT_FOR_SLOT,
    Batch,
    Device,
    Route,
    SharedResource,
    Snapshot,
    select_assignments,
)

SIZE = 8_000_000
WAN = 64_000_000
LAN = 512_000_000
POLICIES = [
    {"target_order": order, "seed_first": seed}
    for order, seed in itertools.product((LONGEST_ETA_FIRST, SHORTEST_ETA_FIRST), (False, True))
]


def device(device_id, verified=(), *, rx=(0,), tx=(0,), target=False, transmit=False,
           origin=False, eta=0, verify=0, online=True, reconciled=True, idle_ms=0):
    return Device(
        device_id=device_id, online=online, reconciled=reconciled,
        verified_batches=frozenset(verified), rx_slot_free_in_ms=tuple(rx),
        tx_slot_free_in_ms=tuple(tx), is_target=target, can_transmit=transmit,
        is_origin=origin, eta_ms=eta, verify_ms=verify, idle_ms=idle_ms,
    )


def abcd(*, count=4, uplink=2 * WAN, b=(), c=(), d=(), **policy):
    """A seeds over a shared uplink; B and C share a fast LAN; D is remote.

    B and C reach D over a slower branch WAN, so A->D is the better path to D.
    """
    return Snapshot(
        batches=tuple(Batch(index, SIZE) for index in range(count)),
        devices=(
            device("A", range(count), rx=(), tx=(0, 0), transmit=True, origin=True),
            device("B", b, rx=(0, 0), tx=(0, 0), target=True, transmit=True, eta=8_000),
            device("C", c, rx=(0, 0), tx=(0, 0), target=True, transmit=True, eta=8_000),
            device("D", d, target=True, transmit=True, eta=12_000),
        ),
        routes=(
            Route("A", "B", WAN, 500, wan=True, resources=("a-uplink",)),
            Route("A", "C", WAN, 500, wan=True, resources=("a-uplink",)),
            Route("A", "D", WAN, 500, wan=True, resources=("a-uplink",)),
            Route("B", "C", LAN, 100, resources=("bc-lan",)),
            Route("C", "B", LAN, 100, resources=("bc-lan",)),
            Route("B", "D", WAN // 4, 800, wan=True, resources=("branch-wan",)),
            Route("C", "D", WAN // 4, 800, wan=True, resources=("branch-wan",)),
        ),
        resources=(
            SharedResource("a-uplink", uplink),
            SharedResource("bc-lan", LAN),
            SharedResource("branch-wan", WAN // 4),
        ),
        **policy,
    )


def keys(result):
    return [(item.source_id, item.target_id, item.batch_id) for item in result.selections]


def waiting(result):
    return {item.target_id: item.reason for item in result.waiting}


def rejected(result):
    return {(item.source_id, item.target_id): item.reason for item in result.rejected}


class SharedBudgetTests(unittest.TestCase):
    def test_no_policy_exceeds_a_shared_resource(self):
        for policy, uplink in itertools.product(POLICIES, (WAN, 2 * WAN, 3 * WAN)):
            with self.subTest(policy=policy, uplink=uplink):
                snapshot = abcd(uplink=uplink, b=(0,), **policy)
                result = select_assignments(snapshot)
                routes = {(route.source_id, route.target_id): route for route in snapshot.routes}
                for resource in snapshot.resources:
                    used = sum(
                        item.goodput_bps for item in result.selections
                        if resource.resource_id in routes[(item.source_id, item.target_id)].resources
                    )
                    self.assertLessEqual(used, resource.available_bps)

    def test_exhausted_uplink_is_reported_per_route(self):
        result = select_assignments(abcd(uplink=WAN))
        self.assertEqual(keys(result), [("A", "D", 0)])
        self.assertEqual(rejected(result)[("A", "B")], NO_BANDWIDTH)
        self.assertEqual(waiting(result), {"B": NO_CANDIDATE, "C": NO_CANDIDATE})


class SeedingTests(unittest.TestCase):
    def test_base_plan_can_send_the_same_batch_twice_from_the_origin(self):
        # Documents the behaviour seed_first changes; both targets lack batch 0.
        result = select_assignments(abcd())
        self.assertEqual(keys(result), [("A", "D", 0), ("A", "B", 0)])

    def test_seed_first_spreads_distinct_batches_from_the_origin(self):
        for order in (LONGEST_ETA_FIRST, SHORTEST_ETA_FIRST):
            with self.subTest(order=order):
                result = select_assignments(abcd(seed_first=True, target_order=order))
                seeded = [item.batch_id for item in result.selections if item.source_id == "A"]
                self.assertEqual(len(seeded), 2)
                self.assertEqual(len(set(seeded)), len(seeded))

    def test_seed_first_skips_batches_a_peer_already_holds_or_has_leased(self):
        snapshot = abcd(seed_first=True, b=(0,), leased=frozenset({("C", 1)}))
        result = select_assignments(snapshot)
        from_origin = {item.batch_id for item in result.selections if item.source_id == "A"}
        self.assertEqual(from_origin, {2, 3})

    def test_verified_batch_is_forwarded_over_the_lan(self):
        for policy in POLICIES:
            with self.subTest(policy=policy):
                result = select_assignments(abcd(b=(0,), **policy))
                self.assertIn(("B", "C", 0), keys(result))
                self.assertNotIn(("A", "C", 0), keys(result))

    def test_seed_goes_to_a_forwarder_so_the_origin_sends_once(self):
        # Review of PR #107: B has the shorter ETA but cannot forward; C can
        # reach B. Seeding B first made A send batch 0 again to C next round.
        def snapshot(b=(), c=()):
            return Snapshot(
                batches=(Batch(0, SIZE),),
                devices=(
                    device("A", (0,), rx=(), transmit=True, origin=True),
                    device("B", b, target=True, eta=2_000),
                    device("C", c, target=True, transmit=True, eta=5_000),
                ),
                routes=(
                    Route("A", "B", WAN, 500, wan=True, resources=("a-uplink",)),
                    Route("A", "C", WAN, 500, wan=True, resources=("a-uplink",)),
                    Route("C", "B", LAN, 100, resources=("lan",)),
                ),
                resources=(SharedResource("a-uplink", WAN), SharedResource("lan", LAN)),
                target_order=SHORTEST_ETA_FIRST,
                seed_first=True,
            )

        first = select_assignments(snapshot())
        self.assertEqual(keys(first), [("A", "C", 0)])
        second = select_assignments(snapshot(c=(0,)))
        self.assertEqual(keys(second), [("C", "B", 0)])
        origin_sends = [key for key in keys(first) + keys(second) if key[0] == "A"]
        self.assertEqual(len(origin_sends), 1)

    def test_seed_skips_a_target_that_cannot_forward_within_the_lease_budget(self):
        # Review of PR #107 on f6a8587: B has a route to C, but B->C needs
        # 800 + 4,000 ms against a 2,000 ms budget, so B cannot forward batch
        # 0. C->B needs 100 + 125 ms. Seeding C lets A send batch 0 once.
        def snapshot(b=(), c=()):
            return Snapshot(
                batches=(Batch(0, SIZE),),
                devices=(
                    device("A", (0,), rx=(), transmit=True, origin=True),
                    device("B", b, target=True, transmit=True, eta=2_000),
                    device("C", c, target=True, transmit=True, eta=5_000),
                ),
                routes=(
                    Route("A", "B", WAN, 500, wan=True, resources=("a-uplink",)),
                    Route("A", "C", WAN, 500, wan=True, resources=("a-uplink",)),
                    Route("B", "C", WAN // 4, 800, wan=True),
                    Route("C", "B", LAN, 100, resources=("lan",)),
                ),
                resources=(SharedResource("a-uplink", WAN), SharedResource("lan", LAN)),
                target_order=SHORTEST_ETA_FIRST,
                seed_first=True,
                lease_budget_ms=2_000,
            )

        first = select_assignments(snapshot())
        self.assertEqual(keys(first), [("A", "C", 0)])
        second = select_assignments(snapshot(c=(0,)))
        self.assertEqual(keys(second), [("C", "B", 0)])
        origin_sends = [key for key in keys(first) + keys(second) if key[0] == "A"]
        self.assertEqual(len(origin_sends), 1)

    def test_seed_forwarding_check_uses_the_bottleneck_goodput(self):
        # Review of PR #107 on 65748e7: B->C has a 64 Mbit/s route goodput and
        # 500 ms setup, but passes a fixed 16 Mbit/s bottleneck. At that rate
        # batch 0 needs 500 + 4,000 ms against a 2,000 ms budget, so B cannot
        # forward it. C->B over the LAN fits. Seeding C lets A send once.
        def snapshot(b=(), c=()):
            return Snapshot(
                batches=(Batch(0, SIZE),),
                devices=(
                    device("A", (0,), rx=(), transmit=True, origin=True),
                    device("B", b, target=True, transmit=True, eta=2_000),
                    device("C", c, target=True, transmit=True, eta=5_000),
                ),
                routes=(
                    Route("A", "B", WAN, 500, wan=True, resources=("a-uplink",)),
                    Route("A", "C", WAN, 500, wan=True, resources=("a-uplink",)),
                    Route("B", "C", WAN, 500, wan=True, resources=("b-c-link",)),
                    Route("C", "B", LAN, 100, resources=("lan",)),
                ),
                resources=(
                    SharedResource("a-uplink", WAN),
                    SharedResource("b-c-link", WAN // 4),
                    SharedResource("lan", LAN),
                ),
                target_order=SHORTEST_ETA_FIRST,
                seed_first=True,
                lease_budget_ms=2_000,
            )

        first = select_assignments(snapshot())
        self.assertEqual(keys(first), [("A", "C", 0)])
        second = select_assignments(snapshot(c=(0,)))
        self.assertEqual(keys(second), [("C", "B", 0)])
        origin_sends = [key for key in keys(first) + keys(second) if key[0] == "A"]
        self.assertEqual(len(origin_sends), 1)

    def test_starved_target_gets_a_batch_already_seeded_to_a_peer(self):
        # Review of PR #107 on f6a8587: only batch 0 (1,000,000 bytes) fits the
        # lease on A->D at 16 Mbit/s. B already holds batch 0 but cannot reach
        # D. Filtering seeded batches left D with nothing, and B and C took the
        # single origin slot in both ticks.
        def snapshot(seed, b=(0,), c=()):
            return Snapshot(
                batches=(Batch(0, 1_000_000), Batch(1, SIZE), Batch(2, SIZE)),
                devices=(
                    device("A", (0, 1, 2), rx=(), transmit=True, origin=True),
                    device("B", b, target=True, transmit=True, eta=4_000),
                    device("C", c, target=True, transmit=True, eta=4_000),
                    device("D", target=True, eta=9_000, idle_ms=30_000),
                ),
                routes=(
                    Route("A", "B", WAN, 500, wan=True, resources=("a-uplink",)),
                    Route("A", "C", WAN, 500, wan=True, resources=("a-uplink",)),
                    Route("A", "D", WAN // 4, 500, wan=True, resources=("a-uplink",)),
                    Route("B", "C", LAN, 100, resources=("lan",)),
                    Route("C", "B", LAN, 100, resources=("lan",)),
                ),
                resources=(SharedResource("a-uplink", WAN), SharedResource("lan", LAN)),
                seed_first=seed,
                lease_budget_ms=2_000,
                starvation_ms=1_000,
            )

        for seed in (False, True):
            with self.subTest(seed_first=seed):
                result = select_assignments(snapshot(seed))
                self.assertIn(("A", "D", 0), keys(result))
                self.assertNotIn("D", waiting(result))

    def test_non_forwarding_target_still_takes_the_origin_in_regular_passes(self):
        # Without a forwarder, seeding is skipped and A->B stays available.
        snapshot = Snapshot(
            batches=(Batch(0, SIZE),),
            devices=(
                device("A", (0,), rx=(), transmit=True, origin=True),
                device("B", target=True, eta=2_000),
            ),
            routes=(Route("A", "B", WAN, 500, wan=True),),
            seed_first=True,
        )
        self.assertEqual(keys(select_assignments(snapshot)), [("A", "B", 0)])

    def test_seeding_waits_for_a_free_origin_slot(self):
        snapshot = abcd(seed_first=True)
        busy = replace(snapshot.devices[0], tx_slot_free_in_ms=(3_000, 3_000))
        snapshot = replace(snapshot, devices=(busy, *snapshot.devices[1:]))
        self.assertEqual(keys(select_assignments(snapshot)), [])


class TargetOrderTests(unittest.TestCase):
    def test_contended_uplink_goes_to_the_longest_eta_by_default(self):
        result = select_assignments(abcd(uplink=WAN))
        self.assertEqual([item.target_id for item in result.selections], ["D"])

    def test_shorter_remaining_eta_wins_the_contended_uplink_when_chosen(self):
        result = select_assignments(abcd(uplink=WAN, target_order=SHORTEST_ETA_FIRST))
        self.assertEqual([item.target_id for item in result.selections], ["B"])
        self.assertEqual(waiting(result)["D"], NO_CANDIDATE)

    def test_shorter_eta_targets_can_take_every_origin_slot(self):
        # A has two TX slots; B and C take both, so D waits this round.
        for seed in (False, True):
            with self.subTest(seed_first=seed):
                result = select_assignments(abcd(uplink=3 * WAN, seed_first=seed,
                                                 target_order=SHORTEST_ETA_FIRST))
                self.assertNotIn("D", {item.target_id for item in result.selections})
                self.assertEqual(waiting(result)["D"], WAIT_FOR_SLOT)

    def test_starved_target_goes_first_under_any_order(self):
        snapshot = abcd(uplink=3 * WAN, starvation_ms=30_000)
        idle_d = replace(snapshot.devices[3], idle_ms=30_000)
        snapshot = replace(snapshot, devices=(*snapshot.devices[:3], idle_d))
        for policy in POLICIES:
            with self.subTest(policy=policy):
                result = select_assignments(replace(snapshot, **policy))
                self.assertEqual(result.selections[0].target_id, "D")

    def test_longest_idle_wins_among_starved_targets_over_ticks(self):
        # Review of PR #107: B and D both pass the threshold; B has the shorter
        # ETA. D waited 5,000..8,000 ms yet B took all four batches.
        received = {"B": set(), "D": set()}
        for tick in range(4):
            snapshot = Snapshot(
                batches=tuple(Batch(index, SIZE) for index in range(4)),
                devices=(
                    device("A", range(4), rx=(), transmit=True, origin=True),
                    device("B", received["B"], target=True, eta=2_000, idle_ms=1_000),
                    device("D", received["D"], target=True, eta=9_000,
                           idle_ms=5_000 + 1_000 * tick),
                ),
                routes=(
                    Route("A", "B", WAN, 500, wan=True, resources=("a-uplink",)),
                    Route("A", "D", WAN, 500, wan=True, resources=("a-uplink",)),
                ),
                resources=(SharedResource("a-uplink", WAN),),
                target_order=SHORTEST_ETA_FIRST,
                starvation_ms=1_000,
            )
            result = select_assignments(snapshot)
            self.assertEqual([item.target_id for item in result.selections], ["D"], tick)
            for item in result.selections:
                received[item.target_id].add(item.batch_id)
        self.assertEqual(received["D"], {0, 1, 2, 3})

    def test_starved_order_falls_back_to_eta_on_equal_idle(self):
        snapshot = abcd(uplink=WAN, target_order=SHORTEST_ETA_FIRST, starvation_ms=1_000)
        devices = tuple(replace(item, idle_ms=4_000) if item.is_target else item
                        for item in snapshot.devices)
        result = select_assignments(replace(snapshot, devices=devices))
        self.assertEqual([item.target_id for item in result.selections], ["B"])

    def test_idle_below_the_threshold_keeps_the_order(self):
        snapshot = abcd(uplink=WAN, target_order=SHORTEST_ETA_FIRST, starvation_ms=30_000)
        idle_d = replace(snapshot.devices[3], idle_ms=29_999)
        snapshot = replace(snapshot, devices=(*snapshot.devices[:3], idle_d))
        self.assertEqual([item.target_id for item in select_assignments(snapshot).selections], ["B"])

    def test_remote_target_prefers_the_origin_over_a_slower_peer_path(self):
        for policy in POLICIES:
            with self.subTest(policy=policy):
                result = select_assignments(abcd(b=(0, 1, 2, 3), c=(0, 1, 2, 3), **policy))
                to_d = [item for item in result.selections if item.target_id == "D"]
                self.assertEqual([item.source_id for item in to_d], ["A"])


class LeaseBudgetTests(unittest.TestCase):
    # A->D takes 500 ms setup + 1,000 ms transfer; B->D takes 800 + 4,000 ms.
    def test_route_that_outruns_the_budget_is_rejected_and_logged(self):
        snapshot = abcd(uplink=WAN, b=(0,), lease_budget_ms=2_000)
        result = select_assignments(snapshot)
        self.assertIn(("A", "D", 0), keys(result))
        self.assertEqual(rejected(result)[("B", "D")], LEASE_BUDGET)

    def test_target_waits_when_no_route_fits_the_budget(self):
        result = select_assignments(abcd(lease_budget_ms=1_400))
        self.assertEqual(keys(result), [])
        self.assertEqual(set(waiting(result).values()), {LEASE_BUDGET})

    def test_budget_counts_verification_and_margin(self):
        snapshot = abcd(uplink=WAN, lease_margin_ms=200)
        target_d = replace(snapshot.devices[3], verify_ms=300)
        snapshot = replace(snapshot, devices=(*snapshot.devices[:3], target_d))
        fits = select_assignments(replace(snapshot, lease_budget_ms=2_000))
        self.assertEqual(keys(fits), [("A", "D", 0)])
        short = select_assignments(replace(snapshot, lease_budget_ms=1_999))
        self.assertEqual(waiting(short)["D"], LEASE_BUDGET)

    def test_budget_off_keeps_the_base_result(self):
        self.assertEqual(select_assignments(abcd()), select_assignments(abcd(lease_budget_ms=None)))


class NoRedundantReplicationTests(unittest.TestCase):
    def test_only_targets_missing_a_batch_receive_it(self):
        snapshot = abcd(uplink=3 * WAN, b=(0, 1, 2, 3))
        bystander = device("E", rx=(0, 0), target=False, transmit=True)
        snapshot = replace(snapshot, devices=(*snapshot.devices, bystander))
        for policy in POLICIES:
            with self.subTest(policy=policy):
                result = select_assignments(replace(snapshot, **policy))
                receivers = {item.target_id for item in result.selections}
                self.assertNotIn("E", receivers)
                self.assertNotIn("B", receivers)
                pairs = [(item.target_id, item.batch_id) for item in result.selections]
                self.assertEqual(len(pairs), len(set(pairs)))

    def test_busy_receive_slot_makes_the_target_wait(self):
        snapshot = abcd(uplink=WAN)
        busy = replace(snapshot.devices[3], rx_slot_free_in_ms=(5_000,))
        snapshot = replace(snapshot, devices=(*snapshot.devices[:3], busy))
        self.assertEqual(waiting(select_assignments(snapshot))["D"], WAIT_FOR_SLOT)


class DecisionLogTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = abcd(uplink=WAN, b=(0,), seed_first=True, lease_budget_ms=2_000)
        self.result = select_assignments(self.snapshot)
        config = CooldownConfig(10_000, 2_000, 100)
        # 2,500 ms gain passes the 2,000 ms floor but is only 62 permille of 40 s.
        current = CurrentPlan(PlanOption("A", "D", 1, 40_000), 0, NOT_STARTED)
        self.cooldown = {"D": decide(current, PlanOption("B", "D", 1, 37_500),
                                     now_ms=4_000, config=config)}

    def record(self, snapshot=None):
        snapshot = snapshot or self.snapshot
        return tick_record(job_id="job-1", tick=3, now_ms=4_000, snapshot=snapshot,
                           result=select_assignments(snapshot), cooldown=self.cooldown)

    def test_record_keeps_policy_choice_reasons_and_cooldown(self):
        record = self.record()
        self.assertEqual(record["schema"], SCHEMA)
        self.assertEqual(record["policy"], {
            "target_order": LONGEST_ETA_FIRST, "seed_first": True, "tolerance_ms": 0,
            "lease_budget_ms": 2_000, "lease_margin_ms": 0, "starvation_ms": None,
            "redundant_replication": False,
        })
        self.assertEqual(len(record["selections"]), len(self.result.selections))
        self.assertIn({"source_id": "B", "target_id": "D", "reason": LEASE_BUDGET},
                      record["rejected"])
        self.assertEqual(record["cooldown"], [{
            "target_id": "D", "action": KEEP, "reason": COOLDOWN_BELOW_RELATIVE,
            "gain_ms": 2_500, "gain_permille": 62, "cooldown_left_ms": 6_000,
        }])
        self.assertEqual(record["totals"]["origin_bytes"],
                         sum(item.origin_bytes for item in self.result.selections))

    def test_line_is_identical_for_shuffled_inputs(self):
        expected = dumps(self.record())
        rng = random.Random(101)
        for _ in range(20):
            shuffled = replace(
                self.snapshot,
                batches=tuple(rng.sample(self.snapshot.batches, len(self.snapshot.batches))),
                devices=tuple(rng.sample(self.snapshot.devices, len(self.snapshot.devices))),
                routes=tuple(rng.sample(self.snapshot.routes, len(self.snapshot.routes))),
                resources=tuple(rng.sample(self.snapshot.resources, len(self.snapshot.resources))),
            )
            self.assertEqual(dumps(self.record(shuffled)), expected)

    def test_line_round_trips_and_holds_no_secret_fields(self):
        line = dumps(self.record())
        self.assertNotIn("\n", line)
        decoded = json.loads(line)
        self.assertEqual(decoded, self.record())

        def walk(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    yield key
                    yield from walk(item)
            elif isinstance(value, list):
                for item in value:
                    yield from walk(item)

        forbidden = ("token", "code", "secret", "password", "path", "url")
        for key in walk(decoded):
            self.assertFalse(any(word in key.lower() for word in forbidden), key)

    def test_rejects_malformed_arguments(self):
        cases = (
            {"job_id": ""},
            {"tick": -1},
            {"now_ms": 1.5},
            {"snapshot": object()},
            {"cooldown": {"D": "KEEP"}},
            {"cooldown": {"": self.cooldown["D"]}},
        )
        for override in cases:
            arguments = {"job_id": "job-1", "tick": 0, "now_ms": 0,
                         "snapshot": self.snapshot, "result": self.result, **override}
            with self.subTest(override=override), self.assertRaises(ValueError):
                tick_record(**arguments)


class PolicyValidationTests(unittest.TestCase):
    def test_rejects_invalid_policy_fields(self):
        for override in ({"target_order": "FASTEST"}, {"seed_first": 1},
                         {"lease_budget_ms": 0}, {"lease_budget_ms": 1.0},
                         {"lease_margin_ms": -1}, {"starvation_ms": -1}):
            with self.subTest(override=override), self.assertRaises(ValueError):
                select_assignments(abcd(**override))


if __name__ == "__main__":
    unittest.main()
