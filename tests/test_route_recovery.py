"""Direct route retry, relay consent, and connection epochs in SQLite."""

from ratatoss.controller import connections, leases, schedule
from ratatoss.controller.registry import HEARTBEAT_TIMEOUT_MS
from ratatoss.manifest import build_manifest
from test_control_state import ControllerFixture, new_id


class RouteRecoveryTests(ControllerFixture):
    def prepare_direct_route(self, registry):
        job = self.prepare(registry)
        route = (self.source, self.target)
        fixed = schedule.FixedSchedule(
            {route: "direct"}, {"direct": 2, "relay": 2}, 4,
            relay_links=frozenset({"relay"}), relay_routes={route: "relay"},
        )
        return job, (registry, fixed, {link: self.profile for link in fixed.link_slots})

    def test_first_direct_failure_retries_early_while_retaining_relay_proposal(self):
        with self.transaction() as registry:
            job, args = self.prepare_direct_route(registry)
            first, = schedule.issue_assignments(*args)
            leases.fail(registry, self.target, first, "DIRECT_PATH_UNAVAILABLE")
            self.assertEqual(schedule.issue_assignments(*args), [])

            registry.now_ms += 5_000
            proposal = schedule.relay_proposal(*args, job["job_id"], self.target)
            self.assertEqual(proposal, {"relay_profile": "relay", "reason": "DIRECT_PATH_UNAVAILABLE",
                                        "confirmed": False})
            offer_id = job["offers"][0]["offer_id"]
            self.assert_status(404, schedule.confirm_relay, *args, self.peer, offer_id, "relay")
            self.assertEqual(schedule.confirm_relay(*args, self.target, offer_id, "relay")["state"], "CONFIRMED")
            retry, = schedule.issue_assignments(*args)
            self.assertNotEqual(retry, first)
            ready = leases.ready(registry, self.target, retry, self.codes, args[2])
            self.assertEqual(ready["relay_profile"], "direct")
            leases.ack(registry, self.target, retry, self.manifest.batches[0].sha256)
            self.assertIsNone(schedule.relay_proposal(*args, job["job_id"], self.target))

    def test_repeated_direct_failures_back_off_to_the_existing_cap(self):
        with self.transaction() as registry:
            job, args = self.prepare_direct_route(registry)
            for delay in (5_000, 15_000, 60_000):
                assignment, = schedule.issue_assignments(*args)
                leases.fail(registry, self.target, assignment, "DIRECT_PATH_UNAVAILABLE")
                # Fresh heartbeats keep the same connection epoch during the backoff.
                until = registry.now_ms + delay
                while registry.now_ms + 5_000 < until:
                    registry.now_ms += 5_000
                    self.connect(registry, self.source)
                    self.connect(registry, self.target)
                registry.now_ms = until - 1
                self.assertEqual(schedule.issue_assignments(*args), [])
                registry.now_ms = until
                self.connect(registry, self.source)
                self.connect(registry, self.target)
            self.assertIsNone(schedule.relay_proposal(*args, job["job_id"], self.target))
            self.assertEqual(len(schedule.issue_assignments(*args)), 1)

    def test_grouped_direct_failure_counts_as_one_attempt(self):
        fixture = self.path.with_name("two-batches.bin")
        fixture.write_bytes(b"ab")
        self.manifest = build_manifest(fixture, piece_size=1, batch_size=1)
        with self.transaction() as registry:
            job, args = self.prepare_direct_route(registry)
            self.reconcile(registry, self.source, job, [0, 1])
            epochs = [
                registry.row("SELECT connection_epoch FROM devices WHERE device_id=?", (device_id,))[0]
                for device_id in (self.source, self.target)
            ]
            leader = schedule.reserve_session(registry, job["job_id"], (0, 1),
                                              self.source, self.target, "direct", *epochs)
            leases.ready(registry, self.target, leader, self.codes, args[2])
            leases.fail(registry, self.target, leader, "DIRECT_PATH_UNAVAILABLE")
            registry.now_ms += 4_999
            self.assertEqual(schedule.issue_assignments(*args), [])
            registry.now_ms += 1
            self.assertTrue(schedule.issue_assignments(*args))

    def test_restarted_peer_can_retry_only_after_reconciling(self):
        with self.transaction() as registry:
            job, args = self.prepare_direct_route(registry)
            first, = schedule.issue_assignments(*args)
            leases.fail(registry, self.target, first, "DIRECT_PATH_UNAVAILABLE")
            registry.now_ms += 1
            self.boots[self.target] = new_id()
            self.connect(registry, self.target)
            self.assertEqual(schedule.issue_assignments(*args), [])

            self.reconcile(registry, self.target, job, [])
            self.assertIsNone(schedule.relay_proposal(*args, job["job_id"], self.target))
            self.assertEqual(len(schedule.issue_assignments(*args)), 1)

    def test_heartbeat_expiry_invalidates_lease_and_requires_reconcile(self):
        with self.transaction() as registry:
            job, args = self.prepare_direct_route(registry)
            first, = schedule.issue_assignments(*args)
            leases.fail(registry, self.target, first, "DIRECT_PATH_UNAVAILABLE")

            def connection():
                return registry.job_status(self.source, job["job_id"])["targets"][0]["connection"]

            registry.now_ms += HEARTBEAT_TIMEOUT_MS - 1
            self.connect(registry, self.source)
            self.assertEqual(connection(), "ONLINE")
            retry, = schedule.issue_assignments(*args)
            leases.ready(registry, self.target, retry, self.codes, args[2])

            registry.now_ms += 1
            self.assertEqual(connection(), "OFFLINE")
            self.assertEqual(leases.list_assignments(registry, self.source, self.codes)["assignments"], [])
            self.assertEqual(registry.row("SELECT state FROM assignments WHERE assignment_id = ?", (retry,))[0],
                             "CANCELED")

            response = connections.heartbeat(registry, self.target, self.boots[self.target], 2, 2, [])
            self.assertTrue(response["reconcile_required"])
            self.assertEqual(schedule.issue_assignments(*args), [])
            self.reconcile(registry, self.target, job, [])
            self.assertEqual(len(schedule.issue_assignments(*args)), 1)
