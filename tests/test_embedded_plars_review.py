"""Check the three review findings against embedded PLARS through loopback HTTP."""

import logging
from uuid import uuid4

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
