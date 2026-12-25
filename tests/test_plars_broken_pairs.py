"""Issue #182: direct-pair recovery through PLARS and the SQLite registry."""

from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch

from ratatoss.controller import connections, leases, plars, schedule
from ratatoss.controller.plars import PlarsScheduler
from ratatoss.manifest import build_manifest
from ratatoss.plars_telemetry import RouteEstimate, RouteKey, RouteTelemetry, TelemetryConfig
from test_control_state import ControllerFixture, new_id
from test_plars_turn_limits import LINK, custom_config


PATH_FAILURE = "DIRECT_PATH_UNAVAILABLE"
TIMEOUT = "TRANSPORT_TIMEOUT"
RELAY = "relay"


class BrokenPairTests(ControllerFixture):
    def setUp(self):
        super().setUp()
        payload = self.path.with_name("eight-batches.bin")
        payload.write_bytes(b"abcdefgh")
        self.manifest = build_manifest(payload, piece_size=1, batch_size=1)
        profile = leases.LeaseProfile(8_000_000, 100, 0, 0, 2_000, 2_000)
        config = custom_config(profile, profile.min_goodput_bps, ())
        # The origin wins on setup time when both direct pairs are healthy.
        peer_path = RouteKey(self.peer, self.target, LINK)
        telemetry = RouteTelemetry(TelemetryConfig(
            0.25, RouteEstimate(100, profile.min_goodput_bps),
            {peer_path: RouteEstimate(1_000, profile.min_goodput_bps)},
        ))
        direct = (self.source, self.target)
        fixed = replace(config.schedule, routes={direct: LINK, (self.peer, self.target): LINK},
                        link_slots={**config.schedule.link_slots, RELAY: 4},
                        relay_links=frozenset({RELAY}), relay_routes={direct: RELAY})
        policy = replace(config.plars, telemetry=telemetry, link_estimates={}, path_resolver=lambda *_: (False, ()))
        self.config = replace(config, schedule=fixed, plars=policy, lease_profiles={LINK: profile, RELAY: profile})
        self.assertTrue(policy.adaptive_sessions)

    @contextmanager
    def scenario(self, *, peer_tx=0, peer_batches=(0, 1, 2), forward=True):
        self.engine = PlarsScheduler(self.config)
        self.peer_tx = peer_tx
        with self.transaction() as registry:
            try:
                self.refresh(registry)
                yield registry, self.add_job(registry, peer_batches, forward)
            finally:
                registry.db.rollback()

    def add_job(self, registry, peer_batches=(0, 1, 2), forward=True):
        job = self.create(registry, self.target, self.peer)
        self.approve(registry, job)
        self.approve(registry, job, 1, forward=forward)
        self.reconcile(registry, self.source, job, list(range(len(self.manifest.batches))))
        self.reconcile(registry, self.target, job, [0])
        self.reconcile(registry, self.peer, job, list(peer_batches))
        return job

    def beat(self, registry, device, *, batch_sessions=True):
        tx = self.peer_tx if device == self.peer else 1
        return connections.heartbeat(registry, device, self.boots[device], 1, tx, [],
                                     batch_sessions=batch_sessions)

    def refresh(self, registry):
        for device in self.boots:
            self.beat(registry, device)

    def advance(self, registry, milliseconds):
        while milliseconds:
            step = min(milliseconds, 10_000)
            registry.now_ms += step
            self.refresh(registry)
            milliseconds -= step

    def dispatch(self, registry, engine=None):
        issued, *_ = (engine or self.engine).dispatch(registry, registry.now_ms)
        return issued

    def grant(self, registry, source=None, *, link=LINK, engine=None):
        issued = self.dispatch(registry, engine)
        self.assertEqual(len(issued), 1, "expected one session for the receiver")
        rows = registry.rows(
            "SELECT * FROM assignments WHERE coalesce(session_id, assignment_id) = ? ORDER BY batch_id",
            (issued[0],),
        )
        expected = (source or self.source, self.target, link)
        actual = {(row["source_device_id"], row["target_device_id"], row["relay_profile"]) for row in rows}
        sender = "peer" if source == self.peer else "origin"
        self.assertEqual(actual, {expected}, f"expected the {sender} to serve the receiver over {link}")
        return rows

    def grouped(self, registry):
        session = self.grant(registry)
        self.assertGreater(len(session), 1, "the direct pair should carry multiple missing batches")
        return session

    def legacy_grant(self, registry, *, link=LINK, engine=None):
        self.beat(registry, self.target, batch_sessions=False)
        session = self.grant(registry, link=link, engine=engine)
        self.assertEqual(len(session), 1)
        return session

    def ready(self, registry, session):
        return leases.ready(registry, self.target, session[0]["assignment_id"],
                            self.codes, self.engine.config.lease_profiles)

    def fail_session(self, registry, session, code=PATH_FAILURE):
        leases.fail(registry, self.target, session[0]["assignment_id"], code)

    def ack(self, registry, row):
        digest = self.manifest.batches[row["batch_id"]].sha256
        result = leases.ack(registry, self.target, row["assignment_id"], digest)
        self.assertEqual(result["outcome"], "ACKED")

    def test_path_failure_yields_after_cooldown(self):
        with self.scenario(peer_tx=1) as (registry, _):
            earlier = self.legacy_grant(registry)
            self.ready(registry, earlier)
            self.ack(registry, earlier[0])
            self.advance(registry, 1)
            self.fail_session(registry, self.grouped(registry))
            self.advance(registry, 5_000)
            self.grant(registry, self.peer)

    def test_busy_peer_leaves_single_batch_retries_after_each_cooldown(self):
        with self.scenario() as (registry, _):
            session = self.grouped(registry)
            for delay in (5_000, 15_000, 60_000):
                self.fail_session(registry, session)
                self.advance(registry, delay - 1)
                self.assertEqual(self.dispatch(registry), [], f"cooldown must last {delay} ms")
                self.advance(registry, 1)
                session = self.grant(registry)
                with self.subTest(cooldown_ms=delay):
                    self.assertEqual(len(session), 1, "each retry should probe with one batch")

    def test_peer_needs_permission_and_a_missing_batch_to_take_over(self):
        for batches, forward in (((0,), True), ((0, 1, 2), False)):
            with self.subTest(peer_batches=batches, allow_forward=forward), self.scenario(
                peer_tx=1, peer_batches=batches, forward=forward,
            ) as (registry, _):
                self.fail_session(registry, self.grouped(registry))
                self.advance(registry, 5_000)
                self.assertEqual(len(self.grant(registry)), 1, "the origin still needs to probe")

    def test_probe_ack_restores_grouping(self):
        with self.scenario() as (registry, _):
            self.fail_session(registry, self.grouped(registry))
            self.advance(registry, 5_000)
            # Use a legacy slot report to exercise ACK recovery independently of the retry cap.
            probe = self.legacy_grant(registry)
            self.ready(registry, probe)
            self.ack(registry, probe[0])
            self.advance(registry, 1)
            self.grouped(registry)

    def test_timeout_yields_or_retries_one_batch_immediately(self):
        for peer_tx in (0, 1):
            with self.subTest(peer_tx=peer_tx), self.scenario(peer_tx=peer_tx) as (registry, _):
                session = self.grouped(registry)
                self.ready(registry, session)
                self.fail_session(registry, session, TIMEOUT)
                self.advance(registry, 1)
                session = self.grant(registry, self.peer if peer_tx else self.source)
                if not peer_tx:
                    self.assertEqual(len(session), 1, "one timeout should allow an immediate probe")

    def test_expired_lease_yields_or_retries_one_batch(self):
        for peer_tx in (0, 1):
            with self.subTest(peer_tx=peer_tx), self.scenario(peer_tx=peer_tx) as (registry, _):
                session = self.grouped(registry)
                self.ready(registry, session)
                expires = registry.row("SELECT expires_at_ms FROM assignments WHERE assignment_id = ?",
                                       (session[0]["assignment_id"],))[0]
                self.advance(registry, expires - registry.now_ms)
                leases.maintain_leases(registry)
                self.assertEqual(registry.row("SELECT state FROM assignments WHERE assignment_id = ?",
                                              (session[0]["assignment_id"],))[0], "EXPIRED")
                retry = self.grant(registry, self.peer if peer_tx else self.source)
                if not peer_tx:
                    self.assertEqual(len(retry), 1, "an expired session should be retried as a probe")

    def test_any_ack_in_a_failed_group_keeps_the_direct_pair_healthy(self):
        with self.scenario(peer_tx=1) as (registry, _):
            session = self.grouped(registry)
            self.ready(registry, session)
            self.ack(registry, session[0])
            self.advance(registry, 1)
            self.fail_session(registry, session)
            self.advance(registry, 5_000)
            self.grouped(registry)

    def test_an_early_ack_still_counts_when_the_session_ends_much_later(self):
        with self.scenario(peer_tx=1) as (registry, _):
            session = self.grouped(registry)
            self.ready(registry, session)
            self.ack(registry, session[0])
            self.advance(registry, 20 * 60_000)
            leases.maintain_leases(registry)
            self.grouped(registry)

    def test_a_busy_proven_peer_does_not_take_the_probe_away(self):
        with self.scenario(peer_batches=range(8)) as (registry, _):
            self.fail_session(registry, self.grouped(registry))
            self.advance(registry, 5_000)
            registry.db.execute("INSERT INTO route_measurements VALUES (?, ?, 'wan', ?, 8000000)",
                                (self.peer, self.target, registry.now_ms))
            self.assertEqual(len(self.grant(registry)), 1)

    def test_direct_mode_hands_a_broken_origin_path_to_the_peer(self):
        self.config = replace(self.config, plars=replace(self.config.plars, mode="direct"))
        with self.scenario(peer_tx=1) as (registry, _):
            self.fail_session(registry, self.grouped(registry))
            self.advance(registry, 5_000)
            self.grant(registry, self.peer)

    def test_the_probe_stays_when_the_other_sender_gets_no_grant(self):
        with self.scenario(peer_tx=1) as (registry, _):
            self.fail_session(registry, self.grouped(registry))
            self.advance(registry, 5_000)
            choose = plars.select_assignments

            def refuse_peer(snapshot):
                # The peer looks usable but its lease budget cannot hold a batch.
                return choose(replace(snapshot, routes=tuple(
                    route for route in snapshot.routes if route.source_id != self.peer)))

            with patch.object(plars, "select_assignments", refuse_peer):
                self.assertEqual(len(self.grant(registry)), 1)

    def test_no_space_and_wrong_hash_leave_direct_health_unchanged(self):
        for code in ("NO_SPACE", "CORRUPT"):
            for broken in (False, True):
                with self.subTest(code=code, prior_path_failure=broken), self.scenario() as (registry, _):
                    if broken:
                        self.fail_session(registry, self.grouped(registry))
                        self.advance(registry, 5_000)
                    # Use a single lease to avoid the separate grouped staging-space fallback.
                    session = self.legacy_grant(registry)
                    if code == "CORRUPT":
                        self.ready(registry, session)
                        self.assert_status(409, leases.ack, registry, self.target,
                                           session[0]["assignment_id"], "0" * 64)
                    self.fail_session(registry, session, code)
                    self.peer_tx = 1
                    self.advance(registry, 1)
                    if broken:
                        self.grant(registry, self.peer)
                    else:
                        self.grouped(registry)

    def test_withdrawn_permission_leaves_direct_health_unchanged(self):
        for broken in (False, True):
            with self.subTest(prior_path_failure=broken), self.scenario() as (registry, job):
                if broken:
                    self.fail_session(registry, self.grouped(registry))
                    self.advance(registry, 5_000)
                session = self.grant(registry)
                result = registry.withdraw_offer(self.target, job["offers"][0]["offer_id"])
                self.assertEqual(result["state"], "WITHDRAWN")
                self.assertEqual(registry.row("SELECT state FROM assignments WHERE assignment_id = ?",
                                              (session[0]["assignment_id"],))[0], "CANCELED")
                self.peer_tx = 1
                self.advance(registry, 1)
                self.add_job(registry)
                if broken:
                    self.grant(registry, self.peer)
                else:
                    self.grouped(registry)

    def test_either_new_epoch_restores_normal_priority_and_grouping(self):
        for endpoint in ("source", "target"):
            with self.subTest(restarted=endpoint), self.scenario(peer_tx=1) as (registry, job):
                self.fail_session(registry, self.grouped(registry))
                self.advance(registry, 1)
                device = getattr(self, endpoint)
                self.boots[device] = new_id()
                self.assertTrue(self.beat(registry, device)["reconcile_required"])
                held = list(range(len(self.manifest.batches))) if endpoint == "source" else [0]
                self.reconcile(registry, device, job, held)
                self.grouped(registry)

    def test_relay_failure_does_not_break_direct_and_relay_ack_does_not_repair_it(self):
        for broken in (False, True):
            with self.subTest(prior_path_failure=broken), self.scenario() as (registry, job):
                engine = self.engine
                if broken:
                    self.fail_session(registry, self.grouped(registry))
                else:
                    # Start with only relay configured, then make direct available.
                    relay_only = replace(engine.config.schedule, routes={})
                    engine = PlarsScheduler(replace(engine.config, schedule=relay_only))
                schedule.confirm_relay(registry, engine.config.schedule, engine.config.lease_profiles,
                                       self.target, job["offers"][0]["offer_id"], RELAY)
                session = self.legacy_grant(registry, link=RELAY, engine=engine)
                self.ready(registry, session)
                self.advance(registry, 1)
                if broken:
                    self.ack(registry, session[0])
                else:
                    self.fail_session(registry, session, TIMEOUT)
                self.peer_tx = 1
                self.advance(registry, 5_000)
                if broken:
                    self.grant(registry, self.peer)
                else:
                    self.grouped(registry)
