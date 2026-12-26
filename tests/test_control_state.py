"""Controller control-plane transaction tests through real SQLite connections."""

import asyncio
import json
import socket
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier, Event, Thread
from uuid import uuid4

import uvicorn

from ratatoss.controller import connections, leases, schedule
from ratatoss.controller.config import ControllerConfig
from ratatoss.controller.control_api import create_control_app
from ratatoss.controller.registry import (
    OFFER_TTL_MS,
    Registry,
    RegistryError,
)
from ratatoss.controller.runtime import ControllerRuntime
from ratatoss.database import open_database
from ratatoss.manifest import Manifest, Segment


def new_id():
    return str(uuid4())


def active_pair_id(db, first, second):
    low, high = sorted((first, second))
    row = db.execute(
        "SELECT pair_id FROM pairs WHERE device_low = ? AND device_high = ? AND state = 'ACTIVE'",
        (low, high),
    ).fetchone()
    return row[0] if row else None


class ControllerFixture(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = (Path(tmp) / "controller.sqlite3").resolve()
        self.now = 1_800_000_000_000
        self.source, self.target, self.peer = new_id(), new_id(), new_id()
        self.boots = {device: new_id() for device in (self.source, self.target, self.peer)}
        part = Segment(0, 0, 1, sha256(b"a").hexdigest())
        self.manifest = Manifest("payload.bin", 1, 1, 1, part.sha256, (part,), (part,))
        self.codes = leases.SessionCodes()
        self.profile = leases.LeaseProfile(100_000_000, 2200, 200, 200, 75_000, 75_000)
        self.schedule = schedule.FixedSchedule(
            routes={(self.source, self.target): "relay", (self.source, self.peer): "relay",
                    (self.target, self.peer): "relay", (self.peer, self.target): "relay"},
            link_slots={"relay": 4}, max_sessions=4,
        )
        with self.transaction() as registry:
            for device_id in self.boots:
                registry.db.execute(
                    "INSERT INTO devices (device_id, display_name, token_sha256, enrolled_at_ms) "
                    "VALUES (?, 'test-device', ?, ?)",
                    (device_id, sha256(device_id.encode()).digest(), self.now),
                )
            for device_id in (self.target, self.peer):
                registry.db.execute(
                    "INSERT INTO pairs (pair_id, opener_device_id, claimant_device_id, code_sha256, "
                    "comparison_code, opener_confirmed_at_ms, claimant_confirmed_at_ms, created_at_ms, "
                    "expires_at_ms, state) VALUES (?, ?, ?, ?, '000000', ?, ?, ?, ?, 'ACTIVE')",
                    (new_id(), self.source, device_id, sha256(new_id().encode()).digest(),
                     self.now, self.now, self.now, self.now + 1000),
                )

    @contextmanager
    def transaction(self):
        with closing(open_database(self.path, "controller")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield Registry(db, self.now)

    def assert_status(self, status, run, *args):
        with self.assertRaises(RegistryError) as stopped:
            run(*args)
        self.assertEqual(stopped.exception.status, status)

    def create(self, registry, *targets):
        return registry.create_job(self.source, self.manifest, list(targets), active_pair_id)

    def approve(self, registry, job, index=0, *, forward=False):
        offer = job["offers"][index]
        registry.offer_decision(offer["target_device_id"], offer["offer_id"], {
            "decision": "ACCEPT", "manifest_sha256": job["manifest_sha256"], "allow_forward": forward,
        })

    def connect(self, registry, device_id, *, slots=2):
        connections.heartbeat(registry, device_id, self.boots[device_id], slots, slots, [])

    def reconcile(self, registry, device_id, job, batches):
        return connections.reconcile(
            registry, device_id, job["job_id"], self.boots[device_id], batches,
        )

    def prepare(self, registry):
        job = self.create(registry, self.target)
        self.approve(registry, job)
        for device in (self.source, self.target):
            self.connect(registry, device)
            self.reconcile(registry, device, job, [0] if device == self.source else [])
        return job


class ControlStateTests(ControllerFixture):
    def test_target_scope_and_pending_consent(self):
        with self.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
            offer_id = job["offers"][0]["offer_id"]
            self.assertEqual(registry.get_offer(self.target, offer_id)["manifest_sha256"],
                             self.manifest.manifest_sha256())
            self.assert_status(404, registry.get_offer, self.peer, offer_id)
            self.assertEqual([item["offer_id"] for item in registry.list_offers(self.target)["offers"]],
                             [offer_id])
            self.assertEqual(len(registry.job_status(self.source, job["job_id"])["targets"]), 2)
            self.assertNotIn("targets", registry.job_status(self.target, job["job_id"]))
            for device in (self.source, self.target):
                self.connect(registry, device)
            self.reconcile(registry, self.source, job, [0])
            self.assert_status(409, self.reconcile, registry, self.target, job, [])
            self.assertEqual(schedule.issue_assignments(registry, self.schedule, {"relay": self.profile}), [])

    def test_relay_consent_tracks_the_current_senders_of_the_missing_batch(self):
        routes = {(self.source, self.target): "relay", (self.peer, self.target): "direct"}
        fixed = schedule.FixedSchedule(routes, {"direct": 2, "relay": 2}, 4,
                                      fallbacks={self.target: (self.peer,)}, relay_links={"relay"})
        profiles = {link: self.profile for link in fixed.link_slots}
        with self.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
            self.approve(registry, job, 0)
            self.approve(registry, job, 1, forward=True)
            for device in self.boots:
                self.connect(registry, device)
                self.reconcile(registry, device, job, [0] if device == self.source else [])
            args = (registry, fixed, profiles)
            consent = (*args, self.target, job["offers"][0]["offer_id"], "relay")

            def proposal():
                return schedule.relay_proposal(*args, job["job_id"], self.target)

            self.assertEqual(proposal(), {"relay_profile": "relay", "reason": "NO_DIRECT_ROUTE", "confirmed": False})
            self.assertEqual(schedule.issue_assignments(*args), [])
            self.reconcile(registry, self.peer, job, [0])
            self.assertIsNone(proposal())
            self.assert_status(409, schedule.confirm_relay, *consent)
            self.assertIsNone(registry.row("SELECT 1 FROM relay_consents"))

            self.reconcile(registry, self.peer, job, [])
            recorded = schedule.confirm_relay(*consent)
            self.reconcile(registry, self.peer, job, [0])
            self.assertIsNone(proposal())
            self.assertEqual(schedule.confirm_relay(*consent), recorded)
            assignment, = schedule.issue_assignments(*args)
            row = registry.row("SELECT source_device_id, relay_profile FROM assignments WHERE assignment_id = ?",
                               (assignment,))
            self.assertEqual(tuple(row), (self.peer, "direct"))

    def test_first_consent_must_match_the_specific_profile_in_status(self):
        fixed = schedule.FixedSchedule({(self.source, self.target): "relay-a", (self.peer, self.target): "relay-b"},
                                      {"relay-a": 2, "relay-b": 2}, 4, fallbacks={self.target: (self.peer,)},
                                      relay_links={"relay-a", "relay-b"})
        profiles = {link: self.profile for link in fixed.link_slots}
        with self.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
            self.approve(registry, job, 0)
            self.approve(registry, job, 1, forward=True)
            for device in self.boots:
                self.connect(registry, device)
                self.reconcile(registry, device, job, [] if device == self.target else [0])
            args = (registry, fixed, profiles)
            consent = (*args, self.target, job["offers"][0]["offer_id"])
            proposal = schedule.relay_proposal(*args, job["job_id"], self.target)
            self.assertEqual(proposal["relay_profile"], "relay-a")
            self.assert_status(409, schedule.confirm_relay, *consent, "relay-b")
            recorded = schedule.confirm_relay(*consent, "relay-a")
            self.reconcile(registry, self.source, job, [])
            self.assertEqual(schedule.relay_proposal(*args, job["job_id"], self.target)["relay_profile"], "relay-b")
            self.assertEqual(schedule.confirm_relay(*consent, "relay-a"), recorded)

    def prepare_relay_fallback(self, registry):
        job = self.prepare(registry)
        route = (self.source, self.target)
        fixed = schedule.FixedSchedule(
            {route: "direct"}, {"direct": 2, "relay": 2}, 4,
            relay_links=frozenset({"relay"}), relay_routes={route: "relay"},
        )
        return job, (registry, fixed, {link: self.profile for link in fixed.link_slots})

    def test_direct_pause_counts_only_path_failures_on_the_same_route(self):
        routes = {(self.source, self.target): "direct", (self.peer, self.target): "direct"}
        fixed = schedule.FixedSchedule(routes, {"direct": 2, "relay": 2}, 4,
                                      fallbacks={self.target: (self.peer,)}, relay_links={"relay"},
                                      relay_routes={(self.source, self.target): "relay"})
        profiles = {link: self.profile for link in fixed.link_slots}
        with self.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
            self.approve(registry, job, 0)
            self.approve(registry, job, 1, forward=True)
            for device in self.boots:
                self.connect(registry, device)
                self.reconcile(registry, device, job, [0] if device == self.source else [])
            args = (registry, fixed, profiles)

            def proposal():
                return schedule.relay_proposal(*args, job["job_id"], self.target)

            for code in ("NO_SPACE", "NO_SLOT", "CORRUPT", "TRANSPORT_TIMEOUT"):
                for _ in range(schedule.DIRECT_ATTEMPTS):
                    self.assertIsNone(proposal())
                    assignment, = schedule.issue_assignments(*args)
                    leases.fail(registry, self.target, assignment, code)
            self.assertEqual(proposal()["reason"], "TRANSPORT_TIMEOUT")
            self.assertEqual(schedule.issue_assignments(*args), [])
            self.reconcile(registry, self.peer, job, [0])
            self.assertIsNone(proposal())
            assignment, = schedule.issue_assignments(*args)
            self.assertEqual(registry.row("SELECT source_device_id FROM assignments WHERE assignment_id = ?",
                                          (assignment,))[0], self.peer)
            self.reconcile(registry, self.peer, job, [])
            registry.now_ms += schedule.DIRECT_RETRY_MS
            for device in self.boots:
                self.connect(registry, device)
                self.reconcile(registry, device, job, [0] if device == self.source else [])
            self.assertIsNone(proposal())
            schedule.sync_relay_invitations(*args)
            target = schedule.with_relay_state(*args, registry.job_status(self.target, job["job_id"]))["target"]
            self.assertEqual(target["relay_proposal"]["reason"], "NO_PROGRESS")
            self.assertFalse(target["relay_proposal"]["confirmed"])
            self.assertEqual(len(schedule.issue_assignments(*args)), 1)

    def test_one_direct_path_unavailable_failure_offers_relay_and_requires_confirmation(self):
        with self.transaction() as registry:
            job, args = self.prepare_relay_fallback(registry)
            assignment, = schedule.issue_assignments(*args)
            leases.fail(registry, self.target, assignment, "DIRECT_PATH_UNAVAILABLE")
            self.assertEqual(schedule.relay_proposal(*args, job["job_id"], self.target), {
                "relay_profile": "relay", "reason": "DIRECT_PATH_UNAVAILABLE", "confirmed": False,
            })
            self.assertEqual(schedule.issue_assignments(*args), [])

            schedule.confirm_relay(*args, self.target, job["offers"][0]["offer_id"], "relay")
            relay, = schedule.issue_assignments(*args)
            self.assertEqual(registry.row(
                "SELECT relay_profile FROM assignments WHERE assignment_id = ?", (relay,),
            )["relay_profile"], "relay")

    def test_direct_path_unavailable_is_retried_when_cooldown_expires(self):
        with self.transaction() as registry:
            job, args = self.prepare_relay_fallback(registry)
            assignment, = schedule.issue_assignments(*args)
            leases.fail(registry, self.target, assignment, "DIRECT_PATH_UNAVAILABLE")
            self.assertIsNotNone(schedule.relay_proposal(*args, job["job_id"], self.target))

            registry.now_ms += schedule.DIRECT_RETRY_MS
            for device in (self.source, self.target):
                self.connect(registry, device)
                self.reconcile(registry, device, job, [0] if device == self.source else [])

            self.assertIsNone(schedule.relay_proposal(*args, job["job_id"], self.target))
            retry, = schedule.issue_assignments(*args)
            self.assertEqual(registry.row(
                "SELECT relay_profile FROM assignments WHERE assignment_id = ?", (retry,),
            )["relay_profile"], "direct")

    def test_transient_direct_failures_require_three_consecutive_attempts(self):
        with self.transaction() as registry:
            job, args = self.prepare_relay_fallback(registry)
            for _ in range(schedule.DIRECT_ATTEMPTS - 1):
                assignment, = schedule.issue_assignments(*args)
                leases.fail(registry, self.target, assignment, "TRANSPORT_TIMEOUT")
                self.assertIsNone(schedule.relay_proposal(*args, job["job_id"], self.target))

            assignment, = schedule.issue_assignments(*args)
            short = leases.LeaseProfile(100_000_000, 0, 0, 0, 1000, 1000)
            leases.ready(registry, self.target, assignment, self.codes, {"direct": short})
            registry.now_ms += short.lease_ms
            leases.maintain_leases(registry)
            self.assertEqual(schedule.relay_proposal(*args, job["job_id"], self.target)["reason"],
                             "LEASE_EXPIRED")

    def test_direct_path_unavailable_offers_relay_after_an_earlier_timeout(self):
        with self.transaction() as registry:
            job, args = self.prepare_relay_fallback(registry)
            first, = schedule.issue_assignments(*args)
            leases.fail(registry, self.target, first, "TRANSPORT_TIMEOUT")
            self.assertIsNone(schedule.relay_proposal(*args, job["job_id"], self.target))

            registry.now_ms += 1
            second, = schedule.issue_assignments(*args)
            leases.fail(registry, self.target, second, "DIRECT_PATH_UNAVAILABLE")
            self.assertEqual(schedule.relay_proposal(*args, job["job_id"], self.target)["reason"],
                             "DIRECT_PATH_UNAVAILABLE")

    def test_newer_no_space_failure_clears_direct_path_pause(self):
        parts = (*self.manifest.batches, Segment(1, 1, 1, sha256(b"b").hexdigest()))
        self.manifest = Manifest("payload.bin", 2, 1, 1, sha256(b"ab").hexdigest(), parts, parts)
        with self.transaction() as registry:
            job, args = self.prepare_relay_fallback(registry)
            self.reconcile(registry, self.source, job, [0, 1])
            first, second = schedule.issue_assignments(*args)
            leases.fail(registry, self.target, first, "DIRECT_PATH_UNAVAILABLE")
            self.assertIsNotNone(schedule.relay_proposal(*args, job["job_id"], self.target))

            registry.now_ms += 1
            leases.fail(registry, self.target, second, "NO_SPACE")
            self.assertIsNone(schedule.relay_proposal(*args, job["job_id"], self.target))

    def test_wrong_digest_and_expiry_are_distinct(self):
        with self.transaction() as registry:
            job = self.create(registry, self.target)
            offer_id = job["offers"][0]["offer_id"]
            body = {"decision": "ACCEPT", "manifest_sha256": "0" * 64, "allow_forward": False}
            self.assert_status(409, registry.offer_decision, self.target, offer_id, body)
            self.assertEqual(registry.get_offer(self.target, offer_id)["state"], "PENDING")
        self.now += OFFER_TTL_MS
        with self.transaction() as registry:
            self.assert_status(410, registry.offer_decision, self.target, offer_id, body)
        with self.transaction() as registry:
            self.assertEqual(registry.row("SELECT state FROM offers")["state"], "EXPIRED")
            self.assertEqual(registry.job_status(self.source, job["job_id"])["state"], "NO_DELIVERY")

    def test_pair_revocation_preserves_consent_already_granted(self):
        with self.transaction() as registry:
            accepted = self.create(registry, self.target)
            self.approve(registry, accepted)
            pending = self.create(registry, self.target)
            pair_id = active_pair_id(registry.db, self.source, self.target)
            self.assert_status(404, registry.revoke_pair, self.peer, pair_id)
            registry.revoke_pair(self.target, pair_id)
            self.assertEqual(registry.get_offer(self.target, accepted["offers"][0]["offer_id"])["state"],
                             "ACCEPTED")
            self.assertEqual(registry.get_offer(self.target, pending["offers"][0]["offer_id"])["state"],
                             "REVOKED")
            self.assert_status(404, self.create, registry, self.target)

    def test_competing_schedulers_issue_one_live_lease(self):
        with self.transaction() as registry:
            self.prepare(registry)
        barrier = Barrier(2)

        def tick():
            barrier.wait(5)
            with self.transaction() as registry:
                return schedule.issue_assignments(registry, self.schedule, {"relay": self.profile})

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: tick(), range(2)))
        self.assertEqual(sorted(map(len, results)), [0, 1])

    def test_ready_requires_budget_and_replays_without_extending(self):
        with self.transaction() as registry:
            self.prepare(registry)
            assignment, = schedule.issue_assignments(registry, self.schedule, {"relay": self.profile})
            self.assert_status(409, leases.ready, registry, self.target, assignment, self.codes, {})
            self.assertIsNone(self.codes.get(assignment, self.now))
            self.assertEqual(registry.row("SELECT state FROM assignments")["state"], "OFFERED")
            self.assert_status(404, leases.ready, registry, self.source, assignment, self.codes, {"relay": self.profile})
            ready = leases.ready(registry, self.target, assignment, self.codes, {"relay": self.profile})
            code = ready["croc_code"]
        self.now += 1000
        with self.transaction() as registry:
            again = leases.ready(registry, self.target, assignment, self.codes, {"relay": self.profile}, replay=True)
            self.assertEqual((again["croc_code"], again["lease_expires_at"]),
                             (code, ready["lease_expires_at"]))
            self.assertEqual(again["lease_remaining_ms"], ready["lease_remaining_ms"] - 1000)
            self.assertNotIn("croc_code", leases.list_assignments(registry, self.target, self.codes)["assignments"][0])
            self.assertEqual(leases.list_assignments(registry, self.source, self.codes)["assignments"][0]["croc_code"], code)
            self.assertEqual(leases.list_assignments(registry, self.peer, self.codes)["assignments"], [])
        self.assertNotIn(code.encode(), self.path.read_bytes())

    def test_ack_replay_does_not_restore_reconciled_batch(self):
        with self.transaction() as registry:
            job = self.prepare(registry)
            assignment, = schedule.issue_assignments(registry, self.schedule, {"relay": self.profile})
            leases.ready(registry, self.target, assignment, self.codes, {"relay": self.profile})
            self.assert_status(409, leases.ack, registry, self.target, assignment, "0" * 64)
            result = leases.ack(registry, self.target, assignment, self.manifest.batches[0].sha256)
            self.assertEqual(result["outcome"], "ACKED")
            self.reconcile(registry, self.target, job, [])
            self.assertEqual(leases.ack(registry, self.target, assignment, self.manifest.batches[0].sha256), result)
            self.assertEqual(registry.rows("SELECT * FROM inventory WHERE device_id = ?", (self.target,)), [])
            self.assertEqual(len(registry.rows("SELECT * FROM audit")), 1)

    def test_late_ack_changes_inventory_but_not_replacement_lease(self):
        with self.transaction() as registry:
            self.prepare(registry)
            first, = schedule.issue_assignments(registry, self.schedule, {"relay": self.profile})
            short = leases.LeaseProfile(100_000_000, 0, 0, 0, 1000, 1000)
            leases.ready(registry, self.target, first, self.codes, {"relay": short})
        self.now += 1000
        with self.transaction() as registry:
            second, = schedule.issue_assignments(registry, self.schedule, {"relay": self.profile})
            result = leases.ack(registry, self.target, first, self.manifest.batches[0].sha256)
            self.assertEqual(result["outcome"], "LATE_ACKNOWLEDGED")
            self.assertEqual(registry.row("SELECT state FROM assignments WHERE assignment_id = ?", (first,))["state"], "EXPIRED")
            self.assertEqual(registry.row("SELECT state FROM assignments WHERE assignment_id = ?", (second,))["state"], "OFFERED")
            self.assertEqual(schedule.issue_assignments(registry, self.schedule, {"relay": self.profile}), [])
            self.assertEqual(registry.row("SELECT state FROM assignments WHERE assignment_id = ?", (second,))["state"], "CANCELED")

    def test_offline_reconnect_requires_reconcile_and_rejects_old_ack(self):
        with self.transaction() as registry:
            job = self.prepare(registry)
            first, = schedule.issue_assignments(registry, self.schedule, {"relay": self.profile})
            leases.ready(registry, self.target, first, self.codes, {"relay": self.profile})
        self.now += 20_000
        with self.transaction() as registry:
            self.assertEqual(schedule.issue_assignments(registry, self.schedule, {"relay": self.profile}), [])
            self.assertEqual(registry.row("SELECT state FROM assignments")["state"], "CANCELED")
            old_boot = self.boots[self.target]
            self.boots[self.target] = new_id()
            self.connect(registry, self.source)
            self.connect(registry, self.target)
            self.assertEqual(schedule.issue_assignments(registry, self.schedule, {"relay": self.profile}), [])
            self.assert_status(409, connections.reconcile, registry, self.target, job["job_id"], old_boot, [])
            self.reconcile(registry, self.source, job, [0])
            self.reconcile(registry, self.target, job, [])
            self.assert_status(409, leases.ack, registry, self.target, first, self.manifest.batches[0].sha256)
            second, = schedule.issue_assignments(registry, self.schedule, {"relay": self.profile})
            self.assertNotEqual(first, second)

    def test_lan_forward_requires_verified_inventory_and_forward_consent(self):
        fixed = schedule.FixedSchedule(
            self.schedule.routes, self.schedule.link_slots, 4, (self.target, self.peer),
        )
        with self.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
            self.approve(registry, job, 0, forward=True)
            self.approve(registry, job, 1)
            for device in (self.source, self.target, self.peer):
                self.connect(registry, device, slots=1 if device == self.target else 2)
                self.reconcile(registry, device, job, [0] if device == self.source else [])
            first, = schedule.issue_assignments(registry, fixed, {"relay": self.profile})
            self.assertEqual(registry.row("SELECT target_device_id FROM assignments")["target_device_id"],
                             self.target)
            self.assertEqual(schedule.issue_assignments(registry, fixed, {"relay": self.profile}), [])
            leases.ready(registry, self.target, first, self.codes, {"relay": self.profile})
            leases.ack(registry, self.target, first, self.manifest.batches[0].sha256)
            second, = schedule.issue_assignments(registry, fixed, {"relay": self.profile})
            self.assertEqual(registry.row("SELECT source_device_id FROM assignments WHERE assignment_id = ?",
                                          (second,))["source_device_id"], self.target)
            self.reconcile(registry, self.target, job, [])
            self.assertEqual(registry.row("SELECT state FROM assignments WHERE assignment_id = ?",
                                          (second,))["state"], "CANCELED")

    def test_receipt_closes_job_and_replays(self):
        with self.transaction() as registry:
            job = self.prepare(registry)
            body = {"manifest_sha256": job["manifest_sha256"], "file_sha256": self.manifest.sha256, "size": 1}
            self.assert_status(409, registry.receipt, self.target, job["job_id"], body)
            self.reconcile(registry, self.target, job, [0])
            receipt = registry.receipt(self.target, job["job_id"], body)
            self.assertEqual(registry.job_status(self.source, job["job_id"])["state"], "COMPLETE")
            self.assertEqual(registry.receipt(self.target, job["job_id"], body), receipt)

    def test_restart_invalidates_live_code_and_requires_fresh_heartbeats(self):
        with self.transaction() as registry:
            self.prepare(registry)
            assignment, = schedule.issue_assignments(registry, self.schedule, {"relay": self.profile})
            leases.ready(registry, self.target, assignment, self.codes, {"relay": self.profile})
        with self.transaction() as registry:
            leases.reset_connections(registry)
            self.assertEqual(leases.list_assignments(registry, self.source, self.codes)["assignments"], [])
            self.assertEqual(schedule.issue_assignments(registry, self.schedule, {"relay": self.profile}), [])
            self.assertEqual(registry.row("SELECT state FROM assignments")["state"], "CANCELED")

    def test_withdraw_cancels_active_lease_and_blocks_late_ack(self):
        with self.transaction() as registry:
            job = self.prepare(registry)
            assignment, = schedule.issue_assignments(registry, self.schedule, {"relay": self.profile})
            leases.ready(registry, self.target, assignment, self.codes, {"relay": self.profile})
            registry.withdraw_offer(self.target, job["offers"][0]["offer_id"])
            self.assertEqual(registry.row("SELECT state FROM assignments")["state"], "CANCELED")
            self.assert_status(409, leases.ack, registry, self.target, assignment, self.manifest.sha256)
            self.assertEqual(registry.job_status(self.source, job["job_id"])["state"], "NO_DELIVERY")

    def test_simultaneous_croc_codes_use_different_legacy_rooms(self):
        codes = leases.SessionCodes()
        first = codes.issue(new_id(), self.now + 1000)
        second = codes.issue(new_id(), self.now + 1000)
        self.assertNotEqual(first[:4], second[:4])
        self.assertTrue(all(code[4] == "-" and len(code[5:]) == 32 for code in (first, second)))

    def test_runtime_resets_and_commits_scheduler_work(self):
        runtime = ControllerRuntime(
            self.path, ControllerConfig(self.schedule, {"relay": self.profile}),
            clock=lambda: self.now,
        )
        runtime.startup()
        with runtime.transaction() as registry:
            self.prepare(registry)
        assignment, = runtime.tick()
        with self.transaction() as registry:
            state = registry.row("SELECT state FROM assignments WHERE assignment_id = ?", (assignment,))
            self.assertEqual(state["state"], "OFFERED")
        runtime.startup()
        self.assertEqual(runtime.tick(), [])
        with self.transaction() as registry:
            state = registry.row("SELECT state FROM assignments WHERE assignment_id = ?", (assignment,))
            self.assertEqual(state["state"], "CANCELED")

    def test_runtime_rolls_back_unexpected_errors(self):
        runtime = ControllerRuntime(
            self.path, ControllerConfig(self.schedule, {}),
            clock=lambda: self.now,
        )
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with runtime.transaction() as registry:
                self.create(registry, self.target)
                raise RuntimeError("rollback")
        with self.transaction() as registry:
            self.assertFalse(registry.rows("SELECT job_id FROM jobs"))

    def test_app_lifespan_runs_scheduler_without_polling_devices(self):
        runtime = ControllerRuntime(
            self.path, ControllerConfig(self.schedule, {"relay": self.profile}),
            clock=lambda: self.now,
        )
        app = create_control_app(runtime, identify=identify_fixture, active_pair_id=active_pair_id,
                                 tick_seconds=0.01)

        async def exercise():
            async with app.router.lifespan_context(app):
                with runtime.transaction() as registry:
                    self.prepare(registry)
                async with asyncio.timeout(5):
                    while True:
                        with runtime.transaction(write=False) as registry:
                            if registry.row("SELECT assignment_id FROM assignments WHERE state = 'OFFERED'"):
                                return
                        await asyncio.sleep(0.02)

        asyncio.run(exercise())

    def test_config_loads_routes_and_relative_benchmark_reference(self):
        profile_path = self.path.parent / "batch-profiles.json"
        profile_path.write_text(json.dumps({"profiles": {"64": {
            "min_goodput_bps": 100_000_000,
            "setup_budget_ms": 2200,
            "verify_commit_ms": 200,
            "margin_ms": 200,
            "lease_ms": 75_000,
            "adapter_timeout_ms": 75_000,
            "basis": "fixture",
        }}}), encoding="utf-8")
        path = self.path.parent / "controller.toml"
        path.write_text(f"""
max_sessions = 4
lan_peers = ["{self.target}", "{self.peer}"]

[links.lab]
max_sessions = 2
benchmark = {{ path = "batch-profiles.json", profile = "64" }}

[[routes]]
source = "{self.source}"
target = "{self.target}"
link = "lab"
""", encoding="utf-8")
        config = ControllerConfig.load(path)
        self.assertEqual(config.schedule.routes[self.source, self.target], "lab")
        self.assertEqual(config.schedule.link_slots["lab"], 2)
        self.assertTrue(config.lease_profiles["lab"].fits(64 * 1024**2))

    def test_config_rejects_bad_route_and_accepts_link_without_budget(self):
        path = self.path.parent / "controller.toml"
        source = f"""
max_sessions = 1

[links.lab]
max_sessions = 1

[[routes]]
source = "{self.source}"
target = "{self.target}"
link = "testing"
"""
        path.write_text(source, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "unknown link"):
            ControllerConfig.load(path)
        path.write_text(source.replace('"testing"', '"lab"'), encoding="utf-8")
        self.assertFalse(ControllerConfig.load(path).lease_profiles)


def identify_fixture(db, headers):
    # The production device module is supplied when #58 is merged. The
    # fixture preserves the same transaction-scoped authorization contract.
    if len(headers) != 1 or not headers[0].startswith("Bearer "):
        return None
    digest = sha256(headers[0].removeprefix("Bearer ").encode()).digest()
    row = db.execute("SELECT device_id FROM devices WHERE token_sha256 = ? AND revoked_at_ms IS NULL",
                     (digest,)).fetchone()
    return row[0] if row else None


class ControlHttpTests(ControllerFixture):
    def setUp(self):
        super().setUp()
        self.runtime = ControllerRuntime(
            self.path, ControllerConfig(self.schedule, {"relay": self.profile}), clock=lambda: self.now,
        )
        app = create_control_app(self.runtime, identify=identify_fixture, active_pair_id=active_pair_id,
                                 tick_seconds=60)
        listener = self.enterContext(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        self.port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app, log_level="critical", access_log=False, ws="none",
        ))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()

        def stop():
            server.should_exit = True
            thread.join(5)
            self.assertFalse(thread.is_alive(), "HTTP test server did not shut down")

        self.addCleanup(stop)
        deadline = time.monotonic() + 5
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(server.started, "HTTP test server did not start")

    def request(self, method, path, device=None, *, body=None, key=None, want=200):
        headers = {}
        if device is not None:
            headers["Authorization"] = f"Bearer {device}"
        if key is not None:
            headers["Idempotency-Key"] = key
        data = None
        if body is not None:
            data = (body if isinstance(body, str) else json.dumps(body)).encode()
            headers["Content-Type"] = "application/json"
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.request(method, f"/v1{path}", body=data, headers=headers)
            response = client.getresponse()
            payload = json.loads(response.read())
            self.assertEqual(response.status, want, payload)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            return payload

    def job_body(self, *targets):
        return {"manifest": json.loads(self.manifest.to_json()), "target_device_ids": list(targets)}

    def heartbeat_http(self, device, *, body=None):
        return self.request("POST", "/devices/me/heartbeat", device,
                            body=body or {"boot_id": self.boots[device], "free_rx_slots": 2,
                                          "free_tx_slots": 2, "active_assignment_ids": []})

    def reconcile_http(self, job_id, device, batches, *, key=None, want=200):
        return self.request("POST", f"/jobs/{job_id}/reconcile", device, key=key or new_id(),
                            body={"boot_id": self.boots[device], "verified_batch_ids": batches}, want=want)

    def open_job(self, target=None, *, forward=False):
        target = self.target if target is None else target
        job = self.request("POST", "/jobs", self.source, body=self.job_body(target),
                           key=new_id(), want=201)
        offer = job["offers"][0]["offer_id"]
        self.request("POST", f"/offers/{offer}/decision", target, key=new_id(),
                     body={"decision": "ACCEPT", "manifest_sha256": job["manifest_sha256"],
                           "allow_forward": forward})
        for device in (self.source, target):
            self.heartbeat_http(device)
            self.reconcile_http(job["job_id"], device, [0] if device == self.source else [])
        return job

    def test_link_without_budget_does_not_starve_a_later_job(self):
        self.assert_unusable_link_does_not_starve({"relay": self.profile})

    def test_link_with_insufficient_budget_does_not_starve_a_later_job(self):
        short = leases.LeaseProfile(100_000_000, 1000, 1000, 1000, 1000, 1000)
        self.assert_unusable_link_does_not_starve({"bad": short, "relay": self.profile})

    def assert_unusable_link_does_not_starve(self, profiles):
        old_job = self.open_job()
        self.now += 1
        later_job = self.open_job(self.peer)
        fixed = schedule.FixedSchedule(
            {(self.source, self.target): "bad", (self.source, self.peer): "relay"},
            {"bad": 1, "relay": 1}, 1,
        )
        self.runtime.config = ControllerConfig(fixed, profiles)
        self.assert_only_job_issued(later_job)
        with self.transaction() as registry:
            self.assertIsNone(registry.row("SELECT 1 FROM assignments WHERE job_id = ?",
                                          (old_job["job_id"],)))

    def assert_only_job_issued(self, job):
        result = self.runtime.tick()
        self.assertEqual(len(result), 1)
        with self.transaction() as registry:
            row = registry.row("SELECT job_id FROM assignments WHERE assignment_id = ?", (result[0],))
            self.assertEqual(row["job_id"], job["job_id"])

    def test_direct_route_when_forwarder_has_no_receive_slots(self):
        job = self.request("POST", "/jobs", self.source, body=self.job_body(self.target, self.peer),
                           key=new_id(), want=201)
        for offer in job["offers"]:
            self.request("POST", f"/offers/{offer['offer_id']}/decision", offer["target_device_id"],
                         key=new_id(), body={"decision": "ACCEPT", "manifest_sha256": job["manifest_sha256"],
                                             "allow_forward": True})
        for device in self.boots:
            self.heartbeat_http(device, body={
                "boot_id": self.boots[device], "free_rx_slots": 0 if device == self.target else 1,
                "free_tx_slots": 1, "active_assignment_ids": [],
            })
            self.reconcile_http(job["job_id"], device, [0] if device == self.source else [])
        fixed = schedule.FixedSchedule(
            self.schedule.routes, self.schedule.link_slots, 1, (self.target, self.peer),
        )
        self.runtime.config = ControllerConfig(fixed, {"relay": self.profile})
        self.assert_only_job_issued(job)
        result = self.request("GET", "/devices/me/assignments", self.peer)["assignments"]
        self.assertEqual([item["source_device_id"] for item in result], [self.source])
        self.request("POST", f"/assignments/{result[0]['assignment_id']}/ready", self.peer, key=new_id())

    def test_fail_refunds_unreported_slots_and_waits_for_reported_slots(self):
        self.open_job()
        for device in (self.source, self.target):
            self.heartbeat_http(device, body={
                "boot_id": self.boots[device], "free_rx_slots": 1, "free_tx_slots": 1,
                "active_assignment_ids": [],
            })
        first, = self.runtime.tick()
        self.request("POST", f"/assignments/{first}/fail", self.target, key=new_id(),
                     body={"code": "NO_SLOT"})
        candidates = self.runtime.tick()
        self.assertEqual(len(candidates), 1)
        retry = candidates[0]
        self.heartbeat_http(self.target, body={
            "boot_id": self.boots[self.target], "free_rx_slots": 0, "free_tx_slots": 1,
            "active_assignment_ids": [retry],
        })
        self.request("POST", f"/assignments/{retry}/fail", self.source, key=new_id(),
                     body={"code": "TRANSPORT_TIMEOUT"})
        self.assertEqual(self.runtime.tick(), [])
        self.heartbeat_http(self.target, body={
            "boot_id": self.boots[self.target], "free_rx_slots": 1, "free_tx_slots": 1,
            "active_assignment_ids": [],
        })
        last, = self.runtime.tick()
        self.heartbeat_http(self.target, body={
            "boot_id": self.boots[self.target], "free_rx_slots": 0, "free_tx_slots": 1,
            "active_assignment_ids": [],
        })
        self.request("POST", f"/assignments/{last}/fail", self.source, key=new_id(),
                     body={"code": "TRANSPORT_TIMEOUT"})
        self.assertEqual(self.runtime.tick(), [])

    def test_http_rejects_duplicate_json_keys_before_creating_rows(self):
        envelope = json.dumps(self.job_body(self.target))
        for raw in (
            envelope[:-1] + ', "target_device_ids": []}',
            envelope.replace('"index": 0', '"index": 99, "index": 0', 1),
        ):
            self.request("POST", "/jobs", self.source, body=raw, key=new_id(), want=400)
        with self.transaction() as registry:
            for table in ("jobs", "job_batches", "offers", "idempotency"):
                self.assertEqual(registry.row(f"SELECT count(*) AS count FROM {table}")["count"], 0)

    def test_http_scopes_consent_and_replays_durable_mutations(self):
        self.request("GET", "/offers", want=401)
        key = new_id()
        body = self.job_body(self.target)
        created = self.request("POST", "/jobs", self.source, body=body, key=key, want=201)
        self.assertEqual(self.request("POST", "/jobs", self.source, body=body, key=key, want=201), created)
        self.request("POST", "/jobs", self.source, body=self.job_body(self.peer), key=key, want=409)
        offer = created["offers"][0]["offer_id"]
        self.request("GET", f"/offers/{offer}", self.peer, want=404)
        self.assertEqual(self.request("GET", "/offers", self.peer), {"offers": []})
        self.heartbeat_http(self.source)
        self.heartbeat_http(self.target)
        self.reconcile_http(created["job_id"], self.source, [0])
        self.reconcile_http(created["job_id"], self.target, [], want=409)
        self.assertEqual(self.runtime.tick(), [])
        self.now += OFFER_TTL_MS
        declined = self.request("POST", f"/offers/{offer}/decision", self.target, key=new_id(),
                                body={"decision": "DECLINE"}, want=410)
        self.assertEqual(declined["error"]["code"], "EXPIRED")
        with self.transaction() as registry:
            self.assertEqual(registry.row("SELECT state FROM offers")["state"], "EXPIRED")
            self.assertEqual(registry.row("SELECT count(*) AS count FROM jobs")["count"], 1)

    def test_http_ready_ack_reconcile_and_receipt(self):
        job = self.open_job()
        job_id = job["job_id"]
        assignment, = self.runtime.tick()
        route = f"/assignments/{assignment}"
        key = new_id()
        self.request("POST", f"{route}/ready", self.peer, key=key, want=404)
        self.runtime.config = ControllerConfig(self.schedule, {"other-relay": self.profile})
        self.request("POST", f"{route}/ready", self.target, key=key, want=409)
        short = leases.LeaseProfile(100_000_000, 1000, 1000, 1000, 1000, 1000)
        self.runtime.config = ControllerConfig(self.schedule, {"relay": short})
        self.request("POST", f"{route}/ready", self.target, key=key, want=409)
        with self.transaction() as registry:
            self.assertEqual(registry.row("SELECT state FROM assignments")["state"], "OFFERED")
        self.runtime.config = ControllerConfig(self.schedule, {"relay": self.profile})
        ready = self.request("POST", f"{route}/ready", self.target, key=key)
        self.now += 1000
        replay = self.request("POST", f"{route}/ready", self.target, key=key)
        self.assertEqual(replay["lease_expires_at"], ready["lease_expires_at"])
        self.assertEqual(replay["lease_remaining_ms"], ready["lease_remaining_ms"] - 1000)
        self.assertEqual(replay["croc_code"], ready["croc_code"])
        rx = self.request("GET", "/devices/me/assignments", self.target)["assignments"]
        tx = self.request("GET", "/devices/me/assignments", self.source)["assignments"]
        self.assertNotIn("croc_code", rx[0])
        self.assertEqual(tx[0]["croc_code"], ready["croc_code"])
        self.assertEqual(self.request("GET", "/devices/me/assignments", self.peer)["assignments"], [])

        body = {"batch_sha256": self.manifest.batches[0].sha256}
        ack_key = new_id()
        ack = self.request("POST", f"{route}/ack", self.target, body=body, key=ack_key)
        stale_key = new_id()
        self.reconcile_http(job_id, self.target, [0], key=stale_key)
        self.reconcile_http(job_id, self.target, [])
        self.reconcile_http(job_id, self.target, [0], key=stale_key)
        self.assertEqual(self.request("POST", f"{route}/ack", self.target, body=body, key=ack_key), ack)
        self.assertEqual(self.request("POST", f"{route}/ack", self.target, body=body, key=new_id()), ack)
        with self.transaction() as registry:
            self.assertFalse(registry.rows("SELECT * FROM inventory WHERE device_id = ?", (self.target,)))
            self.assertEqual(len(registry.rows("SELECT * FROM audit")), 1)
            self.assertTrue(all(ready["croc_code"] not in row["result_json"]
                                for row in registry.rows("SELECT result_json FROM idempotency")))

        receipt = {"manifest_sha256": job["manifest_sha256"], "file_sha256": self.manifest.sha256,
                   "size": self.manifest.size}
        self.request("POST", f"/jobs/{job_id}/receipt", self.target, body=receipt, key=new_id(), want=409)
        self.reconcile_http(job_id, self.target, [0])
        self.request("POST", f"/jobs/{job_id}/receipt", self.target, body=receipt, key=new_id())
        self.assertEqual(self.request("GET", f"/jobs/{job_id}/status", self.source)["state"], "COMPLETE")

    def test_http_ack_retains_one_setup_sample_for_the_measured_direction(self):
        self.open_job()
        assignment, = self.runtime.tick()
        route = f"/assignments/{assignment}"
        ready = self.request("POST", f"{route}/ready", self.target, key=new_id())
        self.assertTrue(ready["accepts_setup_measurement"])
        stamp = datetime.fromtimestamp(self.now / 1000, timezone.utc).isoformat()
        body = {"batch_sha256": self.manifest.batches[0].sha256, "measurement": {
            "kind": "lan", "elapsed_ns": 1000, "measured_at": stamp, "setup_ms": 2390,
        }}
        self.request("POST", f"{route}/ack", self.target, body=body, key=new_id())
        body["measurement"]["setup_ms"] = 7200
        self.request("POST", f"{route}/ack", self.target, body=body, key=new_id())
        with self.transaction() as registry:
            sample, = registry.rows("SELECT * FROM route_setup_measurements")
            self.assertEqual(tuple(sample), (self.source, self.target, "lan", self.now, 2390))

    def test_http_ready_cancels_replacement_after_late_ack_before_next_tick(self):
        self.open_job()
        short = leases.LeaseProfile(100_000_000, 0, 0, 0, 1000, 1000)
        self.runtime.config = ControllerConfig(self.schedule, {"relay": short})
        first, = self.runtime.tick()
        self.request("POST", f"/assignments/{first}/ready", self.target, key=new_id())
        self.now += short.lease_ms
        replacement, = self.runtime.tick()
        body = {"batch_sha256": self.manifest.batches[0].sha256}
        late = self.request("POST", f"/assignments/{first}/ack", self.target, body=body, key=new_id())
        self.assertEqual(late["outcome"], "LATE_ACKNOWLEDGED")
        with self.transaction() as registry:
            self.assertEqual(registry.row("SELECT state FROM assignments WHERE assignment_id = ?",
                                          (replacement,))["state"], "OFFERED")

        response = self.request("POST", f"/assignments/{replacement}/ready", self.target,
                                key=new_id(), want=409)
        self.assertNotIn("croc_code", response)
        self.assertEqual(self.request("GET", "/devices/me/assignments", self.source)["assignments"], [])
        with self.transaction() as registry:
            self.assertEqual(registry.row("SELECT state FROM assignments WHERE assignment_id = ?",
                                          (replacement,))["state"], "CANCELED")

    def test_http_rechecks_authentication_before_replaying(self):
        key = new_id()
        body = self.job_body(self.target)
        self.request("POST", "/jobs", self.source, body=body, key=key, want=201)
        waiting = Event()
        connect = self.runtime.connect

        def traced_connect():
            connection = connect()
            connection.set_trace_callback(
                lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None,
            )
            return connection

        self.runtime.connect = traced_connect
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.transaction() as registry:
                replay = pool.submit(self.request, "POST", "/jobs", self.source,
                                     body=body, key=key, want=401)
                self.assertTrue(waiting.wait(4), "HTTP request did not reach the write lock")
                registry.db.execute("UPDATE devices SET revoked_at_ms = ? WHERE device_id = ?",
                                    (self.now, self.source))
            replay.result(5)
