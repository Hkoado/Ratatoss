"""Issue #179: a durable relay invitation per target, read by status and confirmation alike."""

import unittest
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

    def start(self):
        with self.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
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

    def test_busy_origin_does_not_hide_the_invitation_after_ninety_seconds(self):
        job = self.start()
        runtime = self.runtime()
        runtime.startup()
        self.fail_peer_attempts(runtime, job, RETRY_STEPS_MS[:2])
        runtime.tick()
        self.assertIsNone(self.target_view(runtime, job)["relay_proposal"])

        self.fail_peer_attempts(runtime, job, RETRY_STEPS_MS[2:])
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
            registry.db.execute(
                "UPDATE assignments SET state = 'ACKED', closed_at_ms = ?, ack_processed_at_ms = ? "
                "WHERE assignment_id = ?", (self.now, self.now, assignment[0]))
            batch = registry.row("SELECT batch_id FROM assignments WHERE assignment_id = ?", (assignment[0],))
            registry.db.execute("INSERT INTO inventory VALUES (?, ?, ?, ?)",
                                (job["job_id"], self.target, batch[0], self.now))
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
            db.execute("DROP INDEX relay_invitations_one_open")
            db.execute("DROP TABLE relay_invitations")
            db.execute("PRAGMA user_version = 5")
        with closing(open_database(self.path, "controller")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSIONS["controller"])
            self.assertEqual(SCHEMA_VERSIONS["controller"], 6)
            names = {row[0] for row in db.execute("SELECT name FROM sqlite_schema")}
            self.assertLessEqual({"relay_invitations", "relay_invitations_one_open"}, names)


if __name__ == "__main__":
    unittest.main()
