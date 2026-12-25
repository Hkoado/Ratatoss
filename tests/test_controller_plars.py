"""Exercise PLARS through the controller's SQLite transaction and lease lifecycle."""

import json
from hashlib import sha256
from unittest.mock import patch

from test_control_state import ControllerFixture, active_pair_id, new_id
from ratatoss.controller import leases, schedule
from ratatoss.controller.config import ControllerConfig
from ratatoss.controller.runtime import ControllerRuntime
from ratatoss.manifest import Manifest, Segment

# Synthetic, explicitly locked fixture values. They are not lab measurements.
UPLINK_BPS = 8_000_000


class ControllerPlarsTests(ControllerFixture):
    def runtime_with_routes(self, routes, *, mode="swarm", samples=(), max_sessions=4):
        route_text = ",\n".join(
            "{ source = " + json.dumps(source)
            + ", target = " + json.dumps(target)
            + ", link = " + json.dumps(link)
            + ", resources = " + json.dumps(resources)
            + ", wan = " + ("true" if resources or link == "relay" else "false")
            + " }"
            for source, target, link, resources in routes
        )
        config_path = self.path.with_suffix(".toml")
        self.log_path = self.path.with_name("plars.jsonl")
        import_config = ""
        if samples:
            payload = json.dumps({"schema": "ratatoss.plars.byte-markers/v1", "samples": samples}).encode()
            config_path.with_name("route-samples.json").write_bytes(payload)
            import_config = (
                f'samples = {{ path = "route-samples.json", sha256 = "{sha256(payload).hexdigest()}" }}'
            )
        evidence_threshold = "min_samples = 1" if mode == "auto" else ""
        config_path.write_text(f"""
max_sessions = {max_sessions}
routes = [
{route_text}
]

[plars]
alpha = 0.25
tolerance_ms = 0
starvation_ms = 10000
cooldown_ms = 10000
min_gain_ms = 2000
min_gain_permille = 100
decision_log = "plars.jsonl"
mode = "{mode}"
{evidence_threshold}
{import_config}

[plars.bottlenecks]
uplink = {UPLINK_BPS}

[links.wan]
max_sessions = 4
direct_only = true
budget = {{ min_goodput_bps = {UPLINK_BPS}, setup_budget_ms = 400, verify_commit_ms = 10, margin_ms = 20, lease_ms = 1000, adapter_timeout_ms = 1000 }}

[links.fast-short]
max_sessions = 4
direct_only = true
budget = {{ min_goodput_bps = 20000000, setup_budget_ms = 0, verify_commit_ms = 10, margin_ms = 20, lease_ms = 15, adapter_timeout_ms = 15 }}

[links.lan]
max_sessions = 4
direct_only = true
budget = {{ min_goodput_bps = 20000000, setup_budget_ms = 0, verify_commit_ms = 1, margin_ms = 20, lease_ms = 1000, adapter_timeout_ms = 1000 }}

[links.relay]
max_sessions = 4
budget = {{ min_goodput_bps = 4000000, setup_budget_ms = 50, verify_commit_ms = 10, margin_ms = 20, lease_ms = 1000, adapter_timeout_ms = 1000 }}
""", encoding="utf-8")
        return ControllerRuntime(self.path, ControllerConfig.load(config_path),
                                 clock=lambda: self.now, monotonic_clock=lambda: self.now)

    def trace(self):
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines()]

    def add_job(self, registry, targets, *, forwarding=(), have_batch=()):
        job = self.create(registry, *targets)
        for index, target in enumerate(targets):
            self.approve(registry, job, index, forward=target in forwarding)
        for device in (self.source, *targets):
            self.connect(registry, device)
            self.reconcile(registry, device, job, [0] if device == self.source or device in have_batch else [])
        return job

    def test_shared_wan_reserves_bandwidth_across_jobs_and_running_ticks(self):
        runtime = self.runtime_with_routes([
            (self.source, self.target, "wan", ["uplink"]),
            (self.source, self.peer, "wan", ["uplink"]),
        ])
        with runtime.transaction() as registry:
            first_job = self.add_job(registry, (self.target,))
            self.now += 1
            second_job = self.add_job(registry, (self.peer,))

        first, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT job_id FROM assignments WHERE assignment_id = ?", (first,))
            self.assertEqual(row["job_id"], first_job["job_id"])
            ready = leases.ready(registry, self.target, first, runtime.codes, runtime.config.lease_profiles)

        self.assertEqual(runtime.tick(), [])
        waiting = [line for line in self.trace() if line["job_id"] == second_job["job_id"]][-1]
        self.assertEqual(waiting["inputs"]["resources"][0]["available_bps"], 0)
        devices = {item["device_id"]: item for item in waiting["inputs"]["devices"]}
        self.assertGreater(devices[self.peer]["eta_ms"], 1000)
        self.assertFalse(waiting["policy"]["redundant_replication"])
        self.assertNotIn(ready["croc_code"], self.log_path.read_text(encoding="utf-8"))
        with runtime.transaction() as registry:
            row = registry.row("SELECT state FROM assignments WHERE assignment_id = ?", (first,))
            self.assertEqual(row["state"], "RUNNING")
            outcome = leases.ack(registry, self.target, first, self.manifest.batches[0].sha256)
            self.assertEqual(outcome["outcome"], "ACKED")

        second, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT job_id FROM assignments WHERE assignment_id = ?", (second,))
            self.assertEqual(row["job_id"], second_job["job_id"])

    def test_route_with_short_lease_is_rejected_even_when_raw_eta_is_better(self):
        runtime = self.runtime_with_routes([
            (self.source, self.target, "wan", ["uplink"]),
            (self.peer, self.target, "fast-short", []),
        ])
        with runtime.transaction() as registry:
            job = self.add_job(registry, (self.target, self.peer), forwarding=(self.peer,), have_batch=(self.peer,))

        assignment, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT source_device_id FROM assignments WHERE assignment_id = ?", (assignment,))
            self.assertEqual(row["source_device_id"], self.source)

        decision = next(line for line in self.trace() if line["job_id"] == job["job_id"])
        self.assertIn({"source_id": self.peer, "target_id": self.target, "reason": "LEASE_BUDGET"},
                      decision["rejected"])
        self.assertFalse(decision["policy"]["redundant_replication"])

    def test_relay_is_granted_only_after_the_target_confirms(self):
        runtime = self.runtime_with_routes([(self.source, self.target, "relay", ["uplink"])])
        with runtime.transaction() as registry:
            job = self.add_job(registry, (self.target,))
        self.assertEqual(runtime.tick(), [])
        offer_id = job["offers"][0]["offer_id"]
        with runtime.transaction() as registry:
            args = registry, runtime.config.schedule, runtime.config.lease_profiles
            self.assert_status(404, schedule.confirm_relay, *args, self.peer, offer_id, "relay")
            schedule.confirm_relay(*args, self.target, offer_id, "relay")
        assignment, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT * FROM assignments WHERE assignment_id = ?", (assignment,))
            self.assertEqual(row["target_device_id"], self.target)
            self.assertEqual(row["relay_profile"], "relay")
            self.assertTrue(runtime.relay_authorized(registry, row))

    def add_device(self, registry):
        """A fourth enrolled device, paired with the source like the fixture's devices."""
        device = new_id()
        self.boots[device] = new_id()
        registry.db.execute(
            "INSERT INTO devices (device_id, display_name, token_sha256, enrolled_at_ms) VALUES (?, 'test-device', ?, ?)",
            (device, sha256(device.encode()).digest(), self.now),
        )
        registry.db.execute(
            "INSERT INTO pairs (pair_id, opener_device_id, claimant_device_id, code_sha256, comparison_code, "
            "opener_confirmed_at_ms, claimant_confirmed_at_ms, created_at_ms, expires_at_ms, state) "
            "VALUES (?, ?, ?, ?, '000000', ?, ?, ?, ?, 'ACTIVE')",
            (new_id(), self.source, device, sha256(new_id().encode()).digest(), self.now, self.now, self.now,
             self.now + 1000),
        )
        return device

    def gateway_job(self, holder_is_gateway):
        """A sources, B and C may forward, D receives. The gateway is the forwarder with the
        smaller device ID; the batch holder's relay to D is D's only route."""
        with self.transaction() as registry:
            destination = self.add_device(registry)
        gateway, other = sorted((self.target, self.peer))
        holder = gateway if holder_is_gateway else other
        runtime = self.runtime_with_routes([(holder, destination, "relay", [])], mode="gateway")
        with self.transaction() as registry:
            job = self.create(registry, self.target, self.peer, destination)
            for index, target in enumerate((self.target, self.peer, destination)):
                self.approve(registry, job, index, forward=target != destination)
            for device in (self.source, self.target, self.peer, destination):
                self.connect(registry, device)
                self.reconcile(registry, device, job, [0] if device in (self.source, holder) else [])
            self.assertEqual(schedule.plars_gateway(registry, job["job_id"], self.source), gateway)
        offer_id = job["offers"][2]["offer_id"]
        return runtime, job, destination, offer_id, gateway

    def test_fixed_gateway_never_proposes_a_relay_it_cannot_grant(self):
        runtime, job, destination, offer_id, gateway = self.gateway_job(holder_is_gateway=False)
        with runtime.transaction() as registry:
            args = registry, runtime.config.schedule, runtime.config.lease_profiles
            self.assertIsNone(schedule.relay_proposal(*args, job["job_id"], destination))
            self.assert_status(409, schedule.confirm_relay, *args, destination, offer_id, "relay")
        self.assertEqual(runtime.tick(), [])
        record = self.trace()[-1]
        self.assertEqual((record["policy"]["mode"], record["policy"]["gateway"]), ("gateway", gateway))
        with runtime.transaction() as registry:
            self.assertIsNone(registry.row("SELECT 1 FROM relay_consents WHERE offer_id = ?", (offer_id,)))

    def test_fixed_gateway_relay_needs_the_targets_own_confirmation(self):
        runtime, job, destination, offer_id, gateway = self.gateway_job(holder_is_gateway=True)
        self.assertEqual(runtime.tick(), [])
        with runtime.transaction() as registry:
            args = registry, runtime.config.schedule, runtime.config.lease_profiles
            self.assertEqual(schedule.relay_proposal(*args, job["job_id"], destination)["relay_profile"], "relay")
            self.assert_status(404, schedule.confirm_relay, *args, gateway, offer_id, "relay")
            schedule.confirm_relay(*args, destination, offer_id, "relay")
        assignment, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT * FROM assignments WHERE assignment_id = ?", (assignment,))
            self.assertEqual((row["source_device_id"], row["target_device_id"], row["relay_profile"]),
                             (gateway, destination, "relay"))
            self.assertTrue(runtime.relay_authorized(registry, row))

    def test_auto_defers_without_measured_routes(self):
        runtime = self.runtime_with_routes([(self.source, self.target, "wan", ["uplink"])], mode="auto")
        with runtime.transaction() as registry:
            self.add_job(registry, (self.target,))
        self.assertEqual(len(runtime.tick()), 1)
        self.assertEqual(self.trace()[-1]["mode_decision"]["reason"], "INSUFFICIENT_SAMPLES")

    def test_auto_scores_modes_from_locked_samples_and_seeds_forwarder(self):
        paths = [
            (self.source, self.target, "wan", ["uplink"]),
            (self.source, self.peer, "lan", ["uplink"]),
            (self.peer, self.target, "lan", []),
        ]
        samples = [
            {"source_id": source, "target_id": target, "path_kind": "direct", "verified": True,
             "payload_bytes": 1000, "start_ms": 0, "first_byte_ms": 10, "last_byte_ms": 11}
            for source, target, _, _ in paths
        ]
        runtime = self.runtime_with_routes(paths, mode="auto", samples=samples)
        with runtime.transaction() as registry:
            job = self.add_job(registry, (self.target, self.peer), forwarding=(self.peer,))

        first, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT target_device_id FROM assignments WHERE assignment_id = ?", (first,))
            self.assertEqual(row["target_device_id"], self.peer)
            leases.ready(registry, self.peer, first, runtime.codes, runtime.config.lease_profiles)
            leases.ack(registry, self.peer, first, self.manifest.batches[0].sha256)
        second, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT source_device_id FROM assignments WHERE assignment_id = ?", (second,))
            self.assertEqual(row["source_device_id"], self.peer)
        record = next(line for line in self.trace() if line["job_id"] == job["job_id"])
        choice = record["mode_decision"]
        self.assertEqual(record["policy"]["mode"], "gateway")
        self.assertLess(choice["makespan_ms"]["gateway"], choice["makespan_ms"]["direct"])
        self.assertTrue(all(item["goodput_samples"] == 1 for item in record["inputs"]["route_samples"]))

    def test_faster_direct_route_wins_and_peer_takes_over_after_failures(self):
        paths = [
            (self.source, self.target, "lan", []),
            (self.peer, self.target, "wan", ["uplink"]),
        ]
        runtime = self.runtime_with_routes(paths)
        with runtime.transaction() as registry:
            self.add_job(registry, (self.target, self.peer), forwarding=(self.peer,), have_batch=(self.peer,))
        for _ in range(schedule.DIRECT_ATTEMPTS):
            assignment, = runtime.tick()
            with runtime.transaction() as registry:
                row = registry.row("SELECT source_device_id FROM assignments WHERE assignment_id = ?", (assignment,))
                self.assertEqual(row["source_device_id"], self.source)
                leases.fail(registry, self.target, assignment, "TRANSPORT_TIMEOUT")
            self.now += 1
        replacement, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT source_device_id FROM assignments WHERE assignment_id = ?", (replacement,))
            self.assertEqual(row["source_device_id"], self.peer)
        trace = self.trace()[-1]
        self.assertTrue(any(item["reason"] == "DIRECT_RETRY_COOLDOWN" for item in trace["rejected"]))
        self.assertEqual(trace["cooldown"][0]["reason"], "SESSION_FAILED")

    def test_peer_takes_over_after_one_direct_path_unavailable_failure(self):
        runtime = self.runtime_with_routes([
            (self.source, self.target, "lan", []),
            (self.peer, self.target, "wan", ["uplink"]),
        ])
        with runtime.transaction() as registry:
            self.add_job(registry, (self.target, self.peer), forwarding=(self.peer,), have_batch=(self.peer,))

        assignment, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT source_device_id FROM assignments WHERE assignment_id = ?", (assignment,))
            self.assertEqual(row["source_device_id"], self.source)
            leases.fail(registry, self.target, assignment, "DIRECT_PATH_UNAVAILABLE")

        self.now += 1
        replacement, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT source_device_id FROM assignments WHERE assignment_id = ?", (replacement,))
            self.assertEqual(row["source_device_id"], self.peer)
        self.assertTrue(any(item["reason"] == "DIRECT_RETRY_COOLDOWN" for item in self.trace()[-1]["rejected"]))

    def waited_after_failures(self, routes, failures):
        """Fail each dispatch to the target, then return seconds until the next one."""
        runtime = self.runtime_with_routes(routes)
        with runtime.transaction() as registry:
            self.add_job(registry, (self.target,))
        waits = []
        for _ in range(failures + 1):
            started = self.now
            while not (assignments := runtime.tick()):
                self.now += 5_000
                self.assertLess(self.now - started, 120_000)
                with runtime.transaction() as registry:
                    self.connect(registry, self.source)
                    self.connect(registry, self.target)
            waits.append((self.now - started) // 1_000)
            with runtime.transaction() as registry:
                leases.fail(registry, self.target, assignments[0], "DIRECT_PATH_UNAVAILABLE")
        return waits[1:]

    def test_a_target_without_any_other_source_waits_at_most_fifteen_seconds(self):
        waits = self.waited_after_failures([(self.source, self.target, "lan", [])], 5)
        self.assertEqual(waits, [5, 15, 15, 15, 15])

    def test_independent_links_dispatch_while_shared_wan_is_saturated(self):
        runtime = self.runtime_with_routes([
            (self.source, self.target, "wan", ["uplink"]),
            (self.source, self.peer, "lan", []),
        ])
        with runtime.transaction() as registry:
            self.add_job(registry, (self.target, self.peer))
        self.assertEqual(len(runtime.tick()), 2)

    def test_contested_uplink_prefers_shorter_eta_but_serves_an_idle_slow_target(self):
        runtime = self.runtime_with_routes([
            (self.source, self.target, "lan", ["uplink"]),
            (self.source, self.peer, "wan", ["uplink"]),
        ])
        with runtime.transaction() as registry:
            self.add_job(registry, (self.target, self.peer))
        self.now += 1
        first, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT target_device_id FROM assignments WHERE assignment_id = ?", (first,))
            self.assertEqual(row["target_device_id"], self.target)
            leases.fail(registry, self.source, first, "NO_SLOT")

        self.now += 10_000
        second, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT target_device_id FROM assignments WHERE assignment_id = ?", (second,))
            self.assertEqual(row["target_device_id"], self.peer)

    def test_auto_retains_mode_in_cooldown_and_reconsiders_after_it_expires(self):
        paths = [
            (self.source, self.target, "wan", ["uplink"]),
            (self.source, self.peer, "lan", ["uplink"]),
            (self.peer, self.target, "lan", []),
        ]
        samples = [
            {"source_id": source, "target_id": target, "path_kind": "direct", "verified": True,
             "payload_bytes": 1000, "start_ms": 0, "first_byte_ms": 10, "last_byte_ms": 11}
            for source, target, _, _ in paths
        ]
        runtime = self.runtime_with_routes(paths, mode="auto", samples=samples)
        with runtime.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
            self.approve(registry, job)
            for device in (self.source, self.target, self.peer):
                self.connect(registry, device)
            self.reconcile(registry, self.source, job, [0])
            self.reconcile(registry, self.target, job, [])
        first, = runtime.tick()
        self.assertEqual(self.trace()[-1]["policy"]["mode"], "direct")
        with runtime.transaction() as registry:
            leases.fail(registry, self.target, first, "NO_SLOT")
            self.approve(registry, job, 1, forward=True)
            self.reconcile(registry, self.peer, job, [])

        second, = runtime.tick()
        record = self.trace()[-1]
        self.assertEqual(record["policy"]["mode"], "direct")
        self.assertEqual(record["mode_decision"]["reason"], "COOLDOWN_BELOW_ABSOLUTE")
        with runtime.transaction() as registry:
            leases.fail(registry, self.source, second, "NO_SLOT")

        self.now += 10_001
        runtime.tick()
        record = self.trace()[-1]
        self.assertEqual(record["policy"]["mode"], "gateway")
        self.assertEqual(record["mode_decision"]["reason"], "COOLDOWN_EXPIRED")

    def test_distinct_seeds_resume_as_verified_peer_batches_after_restart(self):
        parts = tuple(Segment(index, index, 1, sha256(payload).hexdigest())
                      for index, payload in enumerate((b"a", b"b")))
        self.manifest = Manifest("payload.bin", 2, 1, 1, sha256(b"ab").hexdigest(), parts, parts)
        runtime = self.runtime_with_routes([
            (self.source, self.target, "wan", []),
            (self.source, self.peer, "wan", []),
            (self.target, self.peer, "lan", []),
            (self.peer, self.target, "lan", []),
        ])
        with runtime.transaction() as registry:
            job = self.add_job(registry, (self.target, self.peer), forwarding=(self.target, self.peer))
            self.reconcile(registry, self.source, job, [0, 1])

        seeds = runtime.tick()
        self.assertEqual(len(seeds), 2)
        holdings = {}
        with runtime.transaction() as registry:
            for assignment in seeds:
                row = registry.row("SELECT * FROM assignments WHERE assignment_id = ?", (assignment,))
                self.assertEqual(row["source_device_id"], self.source)
                target, batch_id = row["target_device_id"], row["batch_id"]
                leases.ready(registry, target, assignment, runtime.codes, runtime.config.lease_profiles)
                leases.ack(registry, target, assignment, parts[batch_id].sha256)
                holdings[target] = batch_id
        self.assertEqual(set(holdings.values()), {0, 1})

        restart = ControllerRuntime(self.path, runtime.config, clock=lambda: self.now)
        restart.startup()
        with restart.transaction() as registry:
            for device in (self.source, self.target, self.peer):
                self.connect(registry, device)
        self.assertEqual(restart.tick(), [])
        with restart.transaction() as registry:
            self.reconcile(registry, self.source, job, [0, 1])
            for target, batch_id in holdings.items():
                self.reconcile(registry, target, job, [batch_id])

        forwards = restart.tick()
        self.assertEqual(len(forwards), 2)
        with restart.transaction() as registry:
            for assignment in forwards:
                row = registry.row("SELECT * FROM assignments WHERE assignment_id = ?", (assignment,))
                target, batch_id = row["target_device_id"], row["batch_id"]
                self.assertEqual(holdings[row["source_device_id"]], batch_id)
                self.assertNotEqual(holdings[target], batch_id)
                leases.ready(registry, target, assignment, restart.codes, restart.config.lease_profiles)
                leases.ack(registry, target, assignment, parts[batch_id].sha256)
                registry.receipt(target, job["job_id"], {
                    "manifest_sha256": job["manifest_sha256"], "file_sha256": self.manifest.sha256,
                    "size": 2,
                })
        self.assertEqual(restart.tick(), [])
        self.assertEqual(self.trace()[-1]["job_state"], "COMPLETE")
        self.assertEqual(len(self.trace()[-1]["receipts"]), 2)

    def test_auto_direct_uses_verified_peer_direct_before_confirmed_origin_relay(self):
        paths = [
            (self.source, self.target, "relay", ["uplink"]),
            (self.peer, self.target, "lan", []),
        ]
        samples = [
            {"source_id": self.source, "target_id": self.target, "path_kind": "relay", "verified": True,
             "payload_bytes": 1000, "start_ms": 0, "first_byte_ms": 50, "last_byte_ms": 52}
        ]
        runtime = self.runtime_with_routes(paths, mode="auto", samples=samples)
        with runtime.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
            self.approve(registry, job)
            for device in (self.source, self.target, self.peer):
                self.connect(registry, device)
            self.reconcile(registry, self.source, job, [0])
            self.reconcile(registry, self.target, job, [])
            schedule.confirm_relay(registry, runtime.config.schedule, runtime.config.lease_profiles,
                                   self.target, job["offers"][0]["offer_id"], "relay")
        first, = runtime.tick()
        self.assertEqual(self.trace()[-1]["policy"]["mode"], "direct")
        with runtime.transaction() as registry:
            leases.fail(registry, self.target, first, "NO_SLOT")
            self.approve(registry, job, 1, forward=True)
            self.reconcile(registry, self.peer, job, [0])
            self.assertIsNone(schedule.relay_proposal(
                registry, runtime.config.schedule, runtime.config.lease_profiles, job["job_id"], self.target,
            ))
        second, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT * FROM assignments WHERE assignment_id = ?", (second,))
            self.assertEqual(row["relay_profile"], "lan")
            self.assertEqual(row["source_device_id"], self.peer)
        self.assertEqual(self.trace()[-1]["mode_decision"]["direct_path_overrides"], [
            {"source_id": self.peer, "target_id": self.target, "link": "lan", "batch_id": 0},
        ])
        self.assertEqual(self.trace()[-1]["mode_decision"]["relay_path_fallbacks"], [])

    def only_peer_can_relay(self, *, measured_relay):
        paths = [(self.source, self.target, "lan", []), (self.peer, self.target, "relay", ["uplink"])]
        samples = [
            {"source_id": source, "target_id": target, "path_kind": kind,
             "verified": True, "payload_bytes": 1000,
             "start_ms": 0, "first_byte_ms": 10, "last_byte_ms": 11}
            for source, target, kind in (
                (self.source, self.target, "direct"),
                (self.peer, self.target, "relay"),
            ) if kind == "direct" or measured_relay
        ]
        runtime = self.runtime_with_routes(paths, mode="auto", samples=samples)
        with runtime.transaction() as registry:
            job = self.create(registry, self.target, self.peer)
            self.approve(registry, job)
            for device in (self.source, self.target, self.peer):
                self.connect(registry, device)
            self.reconcile(registry, self.source, job, [0])
            self.reconcile(registry, self.target, job, [])
        first, = runtime.tick()
        self.assertEqual(self.trace()[-1]["policy"]["mode"], "direct")
        with runtime.transaction() as registry:
            leases.ready(registry, self.target, first, runtime.codes, runtime.config.lease_profiles)
            leases.fail(registry, self.source, first, "DIRECT_PATH_UNAVAILABLE")
            self.reconcile(registry, self.source, job, [])
            self.approve(registry, job, 1, forward=True)
            self.reconcile(registry, self.peer, job, [0])
        self.assertEqual(runtime.tick(), [])
        with runtime.transaction() as registry:
            args = registry, runtime.config.schedule, runtime.config.lease_profiles
            self.assertEqual(schedule.relay_proposal(*args, job["job_id"], self.target), {
                "relay_profile": "relay", "reason": "NO_DIRECT_ROUTE", "confirmed": False,
            })
            offer_id = job["offers"][0]["offer_id"]
            self.assert_status(404, schedule.confirm_relay, *args, self.peer, offer_id, "relay")
            schedule.confirm_relay(*args, self.target, offer_id, "relay")
        return runtime

    def test_auto_direct_uses_only_peer_relay_after_confirmation_without_changing_mode(self):
        runtime = self.only_peer_can_relay(measured_relay=False)
        second, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT * FROM assignments WHERE assignment_id = ?", (second,))
            self.assertEqual(row["source_device_id"], self.peer)
            self.assertEqual(row["relay_profile"], "relay")
            self.assertTrue(runtime.relay_authorized(registry, row))
        record = self.trace()[-1]
        self.assertEqual(record["policy"]["mode"], "direct")
        self.assertEqual(record["mode_decision"]["reason"], "INSUFFICIENT_SAMPLES")
        self.assertEqual(record["mode_decision"]["relay_path_fallbacks"], [
            {"source_id": self.peer, "target_id": self.target, "link": "relay", "batch_id": 0},
        ])

    def test_auto_forecast_includes_permitted_relay_fallback_in_current_mode(self):
        runtime = self.only_peer_can_relay(measured_relay=True)
        self.assertEqual(len(runtime.tick()), 1)
        record = self.trace()[-1]
        self.assertEqual(record["policy"]["mode"], "direct")
        decision = record["mode_decision"]
        self.assertEqual(decision["reason"], "SAME_PLAN")
        self.assertIsNotNone(decision["makespan_ms"]["direct"])
        self.assertEqual(decision["makespan_ms"]["direct"], decision["makespan_ms"]["swarm"])

    def test_auto_compares_an_independent_job_while_another_job_is_running(self):
        paths = [
            (self.source, self.target, "wan", ["uplink"]),
            (self.peer, self.source, "lan", []),
        ]
        samples = [
            {"source_id": source, "target_id": target, "path_kind": "direct", "verified": True,
             "payload_bytes": 1000, "start_ms": 0, "first_byte_ms": 10, "last_byte_ms": 11}
            for source, target, _, _ in paths
        ]
        runtime = self.runtime_with_routes(paths, mode="auto", samples=samples)
        with runtime.transaction() as registry:
            self.add_job(registry, (self.target,))
        first, = runtime.tick()
        with runtime.transaction() as registry:
            leases.ready(registry, self.target, first, runtime.codes, runtime.config.lease_profiles)
            second_job = registry.create_job(self.peer, self.manifest, [self.source], active_pair_id)
            self.approve(registry, second_job)
            self.connect(registry, self.peer)
            self.reconcile(registry, self.peer, second_job, [0])
            self.reconcile(registry, self.source, second_job, [])
        self.assertEqual(len(runtime.tick()), 1)
        decision = next(line for line in reversed(self.trace()) if line["job_id"] == second_job["job_id"])
        self.assertEqual(decision["mode_decision"]["reason"], "INITIAL_FORECAST")
        self.assertIsNotNone(decision["mode_decision"]["makespan_ms"]["direct"])

    def test_target_eta_accounts_for_each_active_lease_before_preferring_shorter_target(self):
        parts = tuple(Segment(index, index, 1, sha256(payload).hexdigest())
                      for index, payload in enumerate((b"a", b"b", b"c")))
        self.manifest = Manifest("payload.bin", 3, 1, 1, sha256(b"abc").hexdigest(), parts, parts)
        runtime = self.runtime_with_routes([
            (self.source, self.target, "lan", []),
            (self.source, self.peer, "wan", []),
        ], max_sessions=3)
        with runtime.transaction() as registry:
            job = self.add_job(registry, (self.target, self.peer))
            for device in (self.source, self.target):
                self.connect(registry, device, slots=3)
            self.reconcile(registry, self.source, job, [0, 1, 2])
            self.reconcile(registry, self.peer, job, [0, 1])
        for batch_id, delay in ((0, 0), (1, 800)):
            self.now += delay
            with runtime.transaction() as registry:
                assignment = schedule.reserve_assignment(
                    registry, job["job_id"], batch_id, self.source, self.target, "lan", 1, 1,
                )
                leases.ready(registry, self.target, assignment, runtime.codes, runtime.config.lease_profiles)
        self.now += 100

        third, = runtime.tick()
        with runtime.transaction() as registry:
            row = registry.row("SELECT target_device_id FROM assignments WHERE assignment_id = ?", (third,))
            self.assertEqual(row["target_device_id"], self.peer)
        etas = {device["device_id"]: device["eta_ms"] for device in self.trace()[-1]["inputs"]["devices"]}
        self.assertGreaterEqual(etas[self.target], 900)
        self.assertLess(etas[self.peer], etas[self.target])

    def test_snapshot_caps_reported_free_slots_and_defers_expensive_forecast(self):
        runtime = self.runtime_with_routes(
            [(self.source, self.target, "lan", [])], mode="auto", samples=[
                {"source_id": self.source, "target_id": self.target, "path_kind": "direct",
                 "verified": True, "payload_bytes": 1000, "start_ms": 0, "first_byte_ms": 10,
                 "last_byte_ms": 11}
            ],
        )
        with runtime.transaction() as registry:
            self.add_job(registry, (self.target,))
            self.connect(registry, self.source, slots=2_147_483_647)
        with patch("ratatoss.controller.plars.MAX_FORECAST_WORK", 1):
            self.assertEqual(len(runtime.tick()), 1)
        record = self.trace()[-1]
        source = next(item for item in record["inputs"]["devices"] if item["device_id"] == self.source)
        self.assertEqual(len(source["tx_slot_free_in_ms"]), runtime.config.schedule.max_sessions)
        self.assertEqual(record["mode_decision"]["reason"], "FORECAST_LIMIT")
