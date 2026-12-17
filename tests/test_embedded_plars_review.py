"""Check the three review findings against embedded PLARS through loopback HTTP."""

import logging
import os
import unittest
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from ratatoss.controller.config import load_embedded_plars
from ratatoss.controller_client import ControllerError
from ratatoss.embedded_controller import EmbeddedRuntime, profiles_for
from ratatoss.plars_telemetry import TransferSample
from test_embedded_plars import PROFILE, RELAY_PROFILE, EmbeddedPlarsTests
from test_node_agent import BUDGET
from test_pairing import Fixture, wait_for


class EmbeddedPlarsReviewTests(Fixture):
    write_profile = EmbeddedPlarsTests.write_profile
    trace = EmbeddedPlarsTests.trace
    pair_managers = EmbeddedPlarsTests.pair_managers
    loopback = EmbeddedPlarsTests.loopback
    make_job = EmbeddedPlarsTests.make_job
    accept = EmbeddedPlarsTests.accept
    touch = EmbeddedPlarsTests.touch
    assignments = staticmethod(EmbeddedPlarsTests.assignments)

    def runtime(self, *, relay=False):
        profiles = profiles_for({"direct": BUDGET, **({"relay": BUDGET} if relay else {})})
        return EmbeddedRuntime(self.a.data_dir, self.a, lambda: "Source", profiles)

    def test_learned_route_samples_are_not_overwritten_by_profile(self):
        # Blocker 1: the profile budget is a fallback for routes without samples.
        self.write_profile(PROFILE.replace("alpha = 0.25", "alpha = 1.0"))
        self.pair_managers(self.b)
        runtime, source = self.loopback()
        a, b = self.a.identity.device_id, self.b.identity.device_id
        # Synthetic sample: 250 000 bytes in 1000 ms = 2 000 000 bit/s, setup 100 ms.
        runtime._plars.telemetry = runtime._plars.telemetry.observe(TransferSample(
            a, b, "direct", True, payload_bytes=250_000, start_ms=0, first_byte_ms=100, last_byte_ms=1100,
        ))
        job, _ = self.make_job(source, [self.b])
        job_id = job["job_id"]
        target, _ = self.accept(source, job, self.b, forward=False)
        self.touch(source, job_id, [0, 1], scoped=False)
        self.touch(target, job_id, [1])
        wait_for(lambda: self.assignments(target, job_id))
        record = next(item for item in self.trace() if item["job_id"] == job_id and item["selections"])
        grant, = record["selections"]
        self.assertEqual(grant["goodput_bps"], 2_000_000)
        samples, = record["inputs"]["route_samples"]
        self.assertEqual((samples["setup_samples"], samples["goodput_samples"]), (1, 1))

    def test_profile_estimate_is_used_only_without_samples(self):
        self.write_profile(PROFILE)
        self.pair_managers(self.b)
        _, source = self.loopback()
        job, _ = self.make_job(source, [self.b])
        job_id = job["job_id"]
        target, _ = self.accept(source, job, self.b, forward=False)
        self.touch(source, job_id, [0, 1], scoped=False)
        self.touch(target, job_id, [1])
        wait_for(lambda: self.assignments(target, job_id))
        record = next(item for item in self.trace() if item["job_id"] == job_id and item["selections"])
        samples, = record["inputs"]["route_samples"]
        # The decision log shows the estimate came from configuration, not measurement.
        self.assertEqual((samples["setup_samples"], samples["goodput_samples"]), (0, 0))
        self.assertIsNone(record["inputs"]["sample_digest"])
        grant, = record["selections"]
        self.assertEqual(grant["goodput_bps"], 8_000_000)

    def test_auto_mode_without_sample_source_falls_back_to_fixed(self):
        # Blocker 2: no runtime route samples exist, so auto would never leave swarm.
        self.write_profile(PROFILE.replace('mode = "swarm"', 'mode = "auto"\nmin_samples = 1'))
        with self.assertLogs("ratatoss.embedded_controller", logging.WARNING) as logs:
            runtime = self.runtime()
        self.assertIsNone(runtime.config.plars)
        self.assertIn("auto", "\n".join(logs.output))

    def test_invalid_profile_falls_back_to_fixed_with_warning(self):
        for profile, error in (
                (PROFILE.replace('["uplink"]', '["typo"]'), "resource metadata"),
                (PROFILE.replace("max_sessions = 4", "max_sessions = 0", 1), "positive integer"),
                (PROFILE + RELAY_PROFILE, "configured Node transport profiles"),
                ("max_sessions = [", "TOMLDecodeError"),
        ):
            with self.subTest(error=error):
                self.write_profile(profile)
                with self.assertLogs("ratatoss.embedded_controller", logging.WARNING) as logs:
                    runtime = self.runtime()
                self.assertIsNone(runtime.config.plars)
                self.assertEqual(runtime.config.schedule.max_sessions, 4)
                output = "\n".join(logs.output)
                self.assertIn(error, output)
                self.assertNotIn(str(self.a.data_dir), output)

    def test_fallback_runtime_reports_fixed_over_http(self):
        self.write_profile(PROFILE.replace('["uplink"]', '["typo"]'))
        self.pair_managers(self.b)
        with self.assertLogs("ratatoss.embedded_controller", logging.WARNING):
            runtime, source = self.loopback()
        self.assertIsNone(runtime.config.plars)
        job, _ = self.make_job(source, [self.b])
        self.assertEqual(source.request("GET", f"/v1/jobs/{job['job_id']}/status").body["scheduler"], "fixed")

    def test_only_this_device_can_open_jobs_so_origin_is_the_host(self):
        # Blocker 3: the origin_/peer_ templates key on the host because only the
        # local bearer may create a job on this embedded controller.
        self.write_profile(PROFILE)
        self.pair_managers(self.b)
        _, source = self.loopback()
        pair = source.with_token(self.b.credentials.bearer(self.a.identity.device_id))
        with self.assertRaises(ControllerError) as denied:
            pair.post("/v1/jobs", key=str(uuid4()), body={"manifest": {}, "target_device_ids": []})
        self.assertEqual(denied.exception.status, 404)

    def test_restarted_runtime_keeps_plars_and_dispatches_open_job(self):
        self.write_profile(PROFILE)
        self.pair_managers(self.b)
        _, source = self.loopback()
        job, _ = self.make_job(source, [self.b])
        job_id = job["job_id"]
        target, _ = self.accept(source, job, self.b, forward=False)
        runtime, source = self.loopback()
        self.assertIsNotNone(runtime.config.plars)
        target = source.with_token(target.token)
        self.touch(source, job_id, [0, 1], scoped=False)
        self.touch(target, job_id, [1])
        lease, = wait_for(lambda: self.assignments(target, job_id))
        self.assertEqual((lease["source_device_id"], lease["batch_id"]),
                         (self.a.identity.device_id, 0))
        self.assertEqual(source.request("GET", f"/v1/jobs/{job_id}/status").body["scheduler"], "PLARS")


class EmbeddedPlarsRoundTwoTests(Fixture):
    """Review round 2: decision log path, log directory, relay coverage, example file."""

    write_profile = EmbeddedPlarsTests.write_profile
    pair_managers = EmbeddedPlarsTests.pair_managers
    loopback = EmbeddedPlarsTests.loopback
    make_job = EmbeddedPlarsTests.make_job
    accept = EmbeddedPlarsTests.accept
    touch = EmbeddedPlarsTests.touch
    assignments = staticmethod(EmbeddedPlarsTests.assignments)
    runtime = EmbeddedPlarsReviewTests.runtime

    def test_decision_log_must_stay_inside_the_data_directory(self):
        # F1/F2: NUL, absolute and escaping paths are configuration errors.
        profiles = profiles_for({"direct": BUDGET})
        for path in ('a\\u0000b.jsonl', "C:/Windows/plars.jsonl", "/tmp/plars.jsonl",
                     "../outside.jsonl", "logs/../../outside.jsonl"):
            with self.subTest(path=path):
                self.write_profile(PROFILE.replace('"plars.jsonl"', f'"{path}"'))
                with self.assertRaisesRegex(ValueError, "decision_log"):
                    load_embedded_plars(self.a.data_dir / "embedded-plars.toml", profiles,
                                        self.a.identity.device_id)
                with self.assertLogs("ratatoss.embedded_controller", logging.WARNING):
                    self.assertIsNone(self.runtime().config.plars)

    def test_decision_log_cannot_target_node_state_files(self):
        # Review Astra: appending decisions to an internal JSON/TOML/DB file would corrupt it.
        profiles = profiles_for({"direct": BUDGET})
        for path in ("pair-credentials.json", "embedded-plars.toml", "node.db", "logs/plars.json",
                     "embedded-controller.sqlite3/plars.jsonl", "jobs/plars.jsonl"):
            with self.subTest(path=path):
                self.write_profile(PROFILE.replace('"plars.jsonl"', f'"{path}"'))
                with self.assertRaisesRegex(ValueError, "decision_log"):
                    load_embedded_plars(self.a.data_dir / "embedded-plars.toml", profiles,
                                        self.a.identity.device_id)

    def test_decision_log_cannot_be_a_link_to_another_file(self):
        # Review Astra: a hard link named plars.jsonl would append into the linked Node file.
        profiles = profiles_for({"direct": BUDGET})
        victim = self.a.data_dir / "victim.json"
        victim.write_text("{}", encoding="utf-8")
        os.link(victim, self.a.data_dir / "plars.jsonl")
        self.write_profile(PROFILE)
        with self.assertRaisesRegex(ValueError, "decision_log"):
            load_embedded_plars(self.a.data_dir / "embedded-plars.toml", profiles, self.a.identity.device_id)

    def test_unwritable_decision_log_warns_once_and_scheduling_continues(self):
        # F1: a log write failure must not stop the control app's tick loop.
        self.write_profile(PROFILE)
        self.pair_managers(self.b)
        runtime, source = self.loopback()
        broken = replace(runtime.config.plars, decision_log=Path("a\0b.jsonl"))
        runtime.config = replace(runtime.config, plars=broken)
        job, _ = self.make_job(source, [self.b])
        job_id = job["job_id"]
        with self.assertLogs("ratatoss.controller.runtime", logging.WARNING) as logs:
            target, _ = self.accept(source, job, self.b, forward=False)
            self.touch(source, job_id, [0, 1], scoped=False)
            self.touch(target, job_id, [1])
            first, = wait_for(lambda: self.assignments(target, job_id))
            for _ in range(3):
                runtime.tick()
            target.request("POST", f"/v1/assignments/{first['assignment_id']}/fail", key=str(uuid4()),
                           body={"code": "NO_SLOT"}, job_scope=job_id)
            # Only the background tick loop can issue this second lease.
            second, = wait_for(lambda: self.assignments(target, job_id))
        self.assertNotEqual(second["assignment_id"], first["assignment_id"])
        warnings = [line for line in logs.output if "decision log" in line]
        self.assertEqual(len(warnings), 1, warnings)
        self.assertNotIn(str(self.a.data_dir), "\n".join(logs.output))

    def test_missing_decision_log_directory_is_created(self):
        # F3: a nested log path inside the data directory works on first use.
        self.write_profile(PROFILE.replace('"plars.jsonl"', '"logs/plars.jsonl"'))
        self.pair_managers(self.b)
        _, source = self.loopback()
        job, _ = self.make_job(source, [self.b])
        job_id = job["job_id"]
        target, _ = self.accept(source, job, self.b, forward=False)
        self.touch(source, job_id, [0, 1], scoped=False)
        self.touch(target, job_id, [1])
        wait_for(lambda: self.assignments(target, job_id))
        log = self.a.data_dir / "logs" / "plars.jsonl"
        self.assertTrue(wait_for(lambda: log.is_file() and log.read_text(encoding="utf-8")))

    def test_profile_must_declare_every_node_link(self):
        # F4: PLARS must not silently drop the Node's relay link.
        self.write_profile(PROFILE)
        with self.assertLogs("ratatoss.embedded_controller", logging.WARNING) as logs:
            runtime = self.runtime(relay=True)
        self.assertIsNone(runtime.config.plars)
        self.assertIn("relay", runtime.config.schedule.relay_links)
        self.assertIn("every Node transport link", "\n".join(logs.output))
        self.write_profile(PROFILE + RELAY_PROFILE)
        self.assertIn("relay", self.runtime(relay=True).config.schedule.relay_links)

    def test_swarm_profile_keeps_grouped_sessions_over_http(self):
        # A profile copied before #154 must not drop back to one batch per Croc session.
        self.write_profile(PROFILE)
        self.pair_managers(self.b)
        _, source = self.loopback()
        job, _ = self.make_job(source, [self.b])
        job_id = job["job_id"]
        target, _ = self.accept(source, job, self.b, forward=True)
        self.touch(source, job_id, [0, 1], scoped=False)
        self.touch(target, job_id, [])
        offered, = wait_for(lambda: self.assignments(target, job_id))
        self.assertEqual([item["batch_id"] for item in offered["batch_assignments"]], [0, 1])

    def test_adaptive_sessions_default_follows_mode(self):
        profiles = profiles_for({"direct": BUDGET})
        path = self.a.data_dir / "embedded-plars.toml"
        for mode, expected in (("swarm", True), ("direct", False), ("gateway", False)):
            with self.subTest(mode=mode):
                self.write_profile(PROFILE.replace('mode = "swarm"', f'mode = "{mode}"'))
                policy = load_embedded_plars(path, profiles, self.a.identity.device_id)[2]
                self.assertIs(policy.adaptive_sessions, expected)
        self.write_profile(PROFILE.replace('mode = "swarm"', 'mode = "swarm"\nadaptive_sessions = false'))
        policy = load_embedded_plars(path, profiles, self.a.identity.device_id)[2]
        self.assertIs(policy.adaptive_sessions, False)

    def test_adaptive_sessions_outside_swarm_or_not_boolean_falls_back(self):
        # Measured forwarding would move work off the origin in a fixed direct or
        # gateway baseline, so only swarm may enable it.
        for setting, error in (
                ('mode = "direct"\nadaptive_sessions = true', "swarm"),
                ('mode = "gateway"\nadaptive_sessions = true', "swarm"),
                ('mode = "swarm"\nadaptive_sessions = "yes"', "true or false"),
        ):
            with self.subTest(setting=setting):
                self.write_profile(PROFILE.replace('mode = "swarm"', setting))
                with self.assertLogs("ratatoss.embedded_controller", logging.WARNING) as logs:
                    runtime = self.runtime()
                self.assertIsNone(runtime.config.plars)
                self.assertIn(error, "\n".join(logs.output))

    # The wheel smoke runs a copy of tests/ outside the checkout; GITHUB_WORKSPACE names it.
    EXAMPLE = (Path(os.environ.get("GITHUB_WORKSPACE") or Path(__file__).resolve().parents[1])
               / "spec" / "operations" / "embedded-plars.example.toml")

    @unittest.skipUnless(EXAMPLE.is_file(), "spec/ is only in a checkout")
    def test_example_profile_in_spec_loads(self):
        # F6: the annotated example must stay a valid embedded profile.
        example = self.EXAMPLE
        self.write_profile(example.read_text(encoding="utf-8"))
        runtime = self.runtime(relay=True)
        self.assertIsNotNone(runtime.config.plars)
        self.assertEqual(runtime.config.plars.decision_log.parent, self.a.data_dir.resolve())
        self.assertIs(runtime.config.plars.adaptive_sessions, True)
