"""Issue #179: a durable relay invitation per target, read by status and confirmation alike."""

import unittest
from dataclasses import replace
from hashlib import sha256

from ratatoss.controller import leases, schedule
from ratatoss.manifest import Manifest, Segment
from ratatoss.controller.config import ControllerConfig
from ratatoss.controller.runtime import ControllerRuntime

from test_control_state import ControllerFixture

RETRY_STEPS_MS = (5_000, 15_000, schedule.DIRECT_RETRY_MS, schedule.DIRECT_RETRY_MS)


class RelayInvitationTests(ControllerFixture):
    def setUp(self):
        super().setUp()
        routes = {(self.source, self.target): "direct", (self.peer, self.target): "direct"}
        self.fixed = schedule.FixedSchedule(
            routes, {"direct": 2, "relay": 2}, 4, fallbacks={self.target: (self.peer,)},
            relay_links=frozenset({"relay"}),
            relay_routes={(self.source, self.target): "relay", (self.peer, self.target): "relay"},
        )
        self.profiles = {link: self.profile for link in self.fixed.link_slots}

    def runtime(self):
        return ControllerRuntime(self.path, ControllerConfig(self.fixed, self.profiles), clock=lambda: self.now)

    def refresh(self, registry, job, *, source_tx=0):
        # The origin's only TX slot stays busy, so only the peer can serve the target.
        self.connect(registry, self.source, slots=source_tx)
        self.connect(registry, self.peer)
        self.connect(registry, self.target)
        for device, batches in ((self.source, [0]), (self.peer, [0]), (self.target, [])):
            self.reconcile(registry, device, job, batches)

    def start(self, *, advance=False):
        with self.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
            if advance:
                schedule.decide_offer(registry, self.fixed, self.profiles, self.target,
                                      job["offers"][0]["offer_id"], {
                                          "decision": "ACCEPT", "allow_forward": False,
                                          "manifest_sha256": job["manifest_sha256"], "advance_relay": True,
                                      })
            else:
                self.approve(registry, job, 0)
            self.approve(registry, job, 1, forward=True)
            self.refresh(registry, job)
        return job

    def fail_peer_attempts(self, runtime, job, steps):
        """Let the peer's direct attempts fail across several pause windows."""
        for step in steps:
            issued = runtime.tick()
            with runtime.transaction() as registry:
                for assignment in issued:
                    row = registry.row("SELECT source_device_id FROM assignments WHERE assignment_id = ?",
                                       (assignment,))
                    self.assertEqual(row["source_device_id"], self.peer)
                    leases.fail(registry, self.target, assignment, "DIRECT_PATH_UNAVAILABLE")
            self.now += step
            with runtime.transaction() as registry:
                self.refresh(registry, job)

    def target_view(self, runtime, job):
        with runtime.transaction(write=False) as registry:
            return runtime.job_status(registry, self.target, job["job_id"])["target"]

    def test_busy_origin_does_not_hide_the_invitation_after_thirty_seconds(self):
        job = self.start()
        runtime = self.runtime()
        runtime.startup()
        self.fail_peer_attempts(runtime, job, RETRY_STEPS_MS[:2])
        runtime.tick()
        self.assertIsNone(self.target_view(runtime, job)["relay_proposal"])

        self.now += 10_000
        with runtime.transaction() as registry:
            self.refresh(registry, job)
        runtime.tick()
        target = self.target_view(runtime, job)
        self.assertEqual(target["relay_proposal"],
                         {"relay_profile": "relay", "reason": "NO_PROGRESS", "confirmed": False})
        invitation = target["relay_invitation_id"]
        self.assertIsInstance(invitation, int)

        # Later pause windows keep the same invitation instead of toggling it off and on.
        self.fail_peer_attempts(runtime, job, RETRY_STEPS_MS)
        runtime.tick()
        self.assertEqual(self.target_view(runtime, job)["relay_invitation_id"], invitation)

        with runtime.transaction(write=False) as registry:
            self.assertIsNone(registry.row("SELECT 1 FROM assignments WHERE relay_profile = 'relay'"))

    def test_healthy_running_direct_session_does_not_delay_the_invitation(self):
        job = self.start()
        runtime = self.runtime()
        self.now += 29_999
        with runtime.transaction() as registry:
            self.refresh(registry, job)
        assignment, = runtime.tick()
        with runtime.transaction() as registry:
            leases.ready(registry, self.target, assignment, runtime.codes, self.profiles)
        self.assertIsNone(self.target_view(runtime, job)["relay_invitation_id"])

        self.now += 1
        runtime.tick()
        self.assertEqual(self.target_view(runtime, job)["relay_proposal"]["reason"], "NO_PROGRESS")
        with runtime.transaction() as registry:
            self.assertEqual(registry.row("SELECT state FROM assignments")["state"], "RUNNING")
            leases.ack(registry, self.target, assignment, self.manifest.batches[0].sha256)
        runtime.tick()
        self.assertIsNone(self.target_view(runtime, job)["relay_invitation_id"])

    def test_advance_consent_survives_restart_and_stays_scoped_to_the_offer(self):
        self.fixed = replace(self.fixed, relay_routes={
            **self.fixed.relay_routes, (self.source, self.peer): "relay",
        })
        job = self.start(advance=True)
        with self.transaction() as registry:
            self.reconcile(registry, self.peer, job, [])
        runtime = self.runtime()
        runtime.startup()
        for seconds in (30, 29, 1):
            self.now += seconds * 1000
            with runtime.transaction() as registry:
                self.refresh(registry, job, source_tx=2)
                self.reconcile(registry, self.peer, job, [])
            runtime.tick()
            target = self.target_view(runtime, job)
            self.assertIsNone(target["relay_invitation_id"])
            self.assertEqual(target["relay_confirmations"], ["relay"] if seconds == 1 else [])
        with runtime.transaction(write=False) as registry:
            peer = runtime.job_status(registry, self.peer, job["job_id"])["target"]
            self.assertIsNotNone(peer["relay_invitation_id"])
            self.assertEqual(peer["relay_confirmations"], [])
            self.assertIsNotNone(registry.row(
                "SELECT 1 FROM audit WHERE result_code = 'RELAY_CONSENT_ADVANCE' AND target_device_id = ?",
                (self.target,),
            ))

    def test_choice_without_a_usable_relay_records_no_consent(self):
        self.fixed = replace(self.fixed, relay_routes={}, fallbacks={})
        self.start(advance=True)
        with self.transaction() as registry:
            self.assertEqual(registry.rows("SELECT * FROM advance_relay_consents"), [])
            self.assertEqual(registry.rows("SELECT 1 FROM audit WHERE result_code = 'RELAY_CONSENT_ADVANCE'"), [])

    def test_changed_profile_requires_confirmation_even_after_auto_activation(self):
        job = self.start(advance=True)
        self.now += 60_000
        runtime = self.runtime()
        with runtime.transaction() as registry:
            self.refresh(registry, job)
        runtime.tick()
        self.assertEqual(self.target_view(runtime, job)["relay_confirmations"], ["relay"])

        self.fixed = replace(self.fixed, relay_links=frozenset({"replacement"}),
                             relay_routes={key: "replacement" for key in self.fixed.relay_routes},
                             link_slots={"direct": 2, "replacement": 2})
        self.profiles["replacement"] = self.profile
        runtime = self.runtime()
        runtime.startup()
        with runtime.transaction() as registry:
            self.refresh(registry, job)
        runtime.tick()
        target = self.target_view(runtime, job)
        self.assertEqual(target["relay_confirmations"], [])
        self.assertEqual(target["relay_proposal"]["relay_profile"], "replacement")
        self.assertFalse(target["relay_proposal"]["confirmed"])

    def test_alternate_profile_requires_confirmation_when_bound_holder_goes_offline(self):
        self.fixed = replace(self.fixed, relay_links=frozenset({"relay", "replacement"}),
                             relay_routes={(self.source, self.target): "relay", (self.peer, self.target): "replacement"},
                             link_slots={**self.fixed.link_slots, "replacement": 2})
        self.profiles["replacement"] = self.profile
        job = self.start(advance=True)
        self.now += 30_000
        runtime = self.runtime()
        with runtime.transaction() as registry:
            for device in (self.peer, self.target):
                self.connect(registry, device)
                self.reconcile(registry, device, job, [0] if device == self.peer else [])
        runtime.tick()
        target = self.target_view(runtime, job)
        self.assertEqual(target["relay_proposal"],
                         {"relay_profile": "replacement", "reason": "NO_PROGRESS", "confirmed": False})
        with runtime.transaction() as registry:
            schedule.confirm_relay(registry, self.fixed, self.profiles, self.target,
                                   job["offers"][0]["offer_id"], "replacement")
        self.now += 30_000
        with runtime.transaction() as registry:
            self.connect(registry, self.source)
            self.reconcile(registry, self.source, job, [0])
        runtime.tick()
        self.assertEqual(self.target_view(runtime, job)["relay_confirmations"], ["replacement"])

    def test_advance_consent_restarts_its_clock_and_dispatches_only_missing_batches(self):
        parts = (*self.manifest.batches, Segment(1, 1, 1, sha256(b"b").hexdigest()))
        self.manifest = Manifest("payload.bin", 2, 1, 1, sha256(b"ab").hexdigest(), parts, parts)
        self.fixed = replace(self.fixed, routes={})
        job = self.start(advance=True)
        runtime = self.runtime()
        self.now += 25_000
        with runtime.transaction() as registry:
            self.refresh(registry, job, source_tx=2)
            self.reconcile(registry, self.source, job, [0, 1])
            self.reconcile(registry, self.target, job, [0])
        for step in (35_000, 24_999, 1):
            self.now += step
            with runtime.transaction() as registry:
                for device in self.boots:
                    self.connect(registry, device)
                self.reconcile(registry, self.source, job, [0, 1])
                self.reconcile(registry, self.target, job, [0])
            issued = runtime.tick()
            target = self.target_view(runtime, job)
            self.assertIsNone(target["relay_invitation_id"])
            if step != 1:
                self.assertEqual(target["relay_confirmations"], [])
                self.assertEqual(issued, [])
        assignment, = issued
        with runtime.transaction(write=False) as registry:
            row = registry.row("SELECT batch_id, relay_profile FROM assignments WHERE assignment_id = ?", (assignment,))
            self.assertEqual(tuple(row), (1, "relay"))

    def test_invitation_survives_a_controller_restart_and_can_be_confirmed(self):
        job = self.start()
        runtime = self.runtime()
        runtime.startup()
        self.fail_peer_attempts(runtime, job, RETRY_STEPS_MS)
        runtime.tick()
        invitation = self.target_view(runtime, job)["relay_invitation_id"]

        restarted = self.runtime()
        restarted.startup()
        with restarted.transaction() as registry:
            self.refresh(registry, job)
        self.assertEqual(self.target_view(restarted, job)["relay_invitation_id"], invitation)
        with restarted.transaction() as registry:
            consent = schedule.confirm_relay(registry, self.fixed, self.profiles, self.target,
                                             job["offers"][0]["offer_id"], "relay")
        self.assertEqual(consent["state"], "CONFIRMED")
        target = self.target_view(restarted, job)
        self.assertTrue(target["relay_proposal"]["confirmed"])
        self.assertIsNone(target["relay_invitation_id"])
        with self.transaction() as registry:
            self.assertEqual(registry.row(
                "SELECT close_reason FROM relay_invitations WHERE invitation_id = ?", (invitation,),
            )["close_reason"], "CONFIRMED")

    def test_direct_progress_closes_the_invitation_and_rejects_a_late_confirmation(self):
        parts = (*self.manifest.batches, Segment(1, 1, 1, sha256(b"b").hexdigest()))
        self.manifest = Manifest("payload.bin", 2, 1, 1, sha256(b"ab").hexdigest(), parts, parts)
        job = self.start()
        with self.transaction() as registry:
            for device in (self.source, self.peer):
                self.reconcile(registry, device, job, [0, 1])
        runtime = self.runtime()
        runtime.startup()
        self.now += schedule.RELAY_INVITE_AFTER_MS
        with runtime.transaction() as registry:
            self.refresh(registry, job)
            for device in (self.source, self.peer):
                self.reconcile(registry, device, job, [0, 1])
        runtime.tick()
        offer_id = job["offers"][0]["offer_id"]
        self.assertIsNotNone(self.target_view(runtime, job)["relay_invitation_id"])

        # The direct ACK lands just before the target's confirmation.
        with runtime.transaction() as registry:
            assignment = registry.row(
                "SELECT assignment_id FROM assignments WHERE target_device_id = ? AND state = 'OFFERED' "
                "AND relay_profile = 'direct' LIMIT 1", (self.target,))
            self.assertIsNotNone(assignment)
            leases.ready(registry, self.target, assignment[0], self.codes, self.profiles)
            batch = registry.row("SELECT batch_id FROM assignments WHERE assignment_id = ?", (assignment[0],))
            leases.ack(registry, self.target, assignment[0], self.manifest.batches[batch[0]].sha256)
            self.assert_status(409, schedule.confirm_relay, registry, self.fixed, self.profiles,
                               self.target, offer_id, "relay")
            self.assertIsNone(registry.row("SELECT 1 FROM relay_consents"))
            self.assertEqual(registry.row(
                "SELECT close_reason FROM relay_invitations")["close_reason"], "DIRECT_PROGRESS")

    def test_exhausted_direct_paths_open_an_invitation_on_the_next_tick(self):
        job = self.start()
        runtime = self.runtime()
        runtime.startup()
        with runtime.transaction() as registry:
            self.refresh(registry, job, source_tx=2)
        for _ in range(2):
            issued = runtime.tick()
            with runtime.transaction() as registry:
                for assignment in issued:
                    leases.fail(registry, self.target, assignment, "DIRECT_PATH_UNAVAILABLE")
        runtime.tick()
        target = self.target_view(runtime, job)
        self.assertEqual(target["relay_proposal"]["reason"], "DIRECT_PATH_UNAVAILABLE")
        self.assertIsInstance(target["relay_invitation_id"], int)

    def test_source_view_reports_the_waiting_invitation(self):
        job = self.start()
        runtime = self.runtime()
        runtime.startup()
        self.fail_peer_attempts(runtime, job, RETRY_STEPS_MS)
        runtime.tick()
        with runtime.transaction(write=False) as registry:
            targets = runtime.job_status(registry, self.source, job["job_id"])["targets"]
        relay = {target["device_id"]: target["relay"] for target in targets}
        self.assertEqual(relay[self.target], "WAITING_CONFIRMATION")
        self.assertIsNone(relay[self.peer])


class RelayInvitationMigrationTests(ControllerFixture):
    def test_schema_5_database_gains_the_invitation_table(self):
        from contextlib import closing
        from ratatoss.database import SCHEMA_VERSIONS, open_database

        with closing(open_database(self.path, "controller")) as db, db:
            db.execute("DROP TABLE advance_relay_consents")
            db.execute("DROP INDEX relay_invitations_one_open")
            db.execute("DROP TABLE relay_invitations")
            db.execute("PRAGMA user_version = 5")
        with closing(open_database(self.path, "controller")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSIONS["controller"])
            self.assertEqual(SCHEMA_VERSIONS["controller"], 7)
            names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema")}
            self.assertLessEqual({"relay_invitations", "relay_invitations_one_open", "advance_relay_consents"}, names)


if __name__ == "__main__":
    unittest.main()
