"""Verify R2.1 reports use paired samples and identify timing substitutes."""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ARTIFACT = Path(__file__).resolve().parents[1] / "bench/artifacts/r21-preflight"


def load_runner(name):
    spec = importlib.util.spec_from_file_location(name, ARTIFACT / "runner" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(ARTIFACT.is_dir(), "preflight artifacts belong to the source checkout")
class R21SummaryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "evidence"
        shutil.copytree(ARTIFACT, self.root)
        self.summary = load_runner("summarize")
        self.summary.ROOT = self.root

    def generate(self):
        self.summary.main()
        readiness = json.loads((self.root / "readiness.json").read_bytes())
        goodput = json.loads((self.root / "goodput-samples.json").read_bytes())
        return readiness["checks"]["goodput-samples"], goodput

    def test_historical_progress_measurements_do_not_pass_payload_timing_gate(self):
        check, goodput = self.generate()
        route = goodput["routes"]["A-D"]
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(route["trusted_samples_used"], 0)
        self.assertIsNone(route["tx_goodput_bps_median"])
        self.assertEqual(route["tx_progress_rate_bps_median"], 6_447_713)

    def test_missing_tx_cannot_pass(self):
        for path in (self.root / "runs").glob("*-send.jsonl"):
            path.unlink()
        check, _ = self.generate()
        self.assertEqual(check["status"], "blocked")
        self.assertEqual(check["routes_missing_payload_markers"], ["A-B", "A-C", "A-D"])

    def test_payload_timing_requires_matching_route_hash_and_locked_build(self):
        for route in ("A-B", "A-C", "A-D"):
            tx_file = self.root / "runs" / f"{route}-send.jsonl"
            tx_rows = [json.loads(line) for line in tx_file.read_bytes().splitlines()]
            rx_files = sorted((self.root / "received").glob(f"{route}-receive*.jsonl"))
            for rx_file in rx_files:
                rx_rows = [json.loads(line) for line in rx_file.read_bytes().splitlines()]
                rx_by_hash = {row["payload_sha256"]: row for row in rx_rows
                              if row["status"] == "ok" and "payload_sha256" in row}
                pair = next(((row, rx_by_hash[row["payload_sha256"]]) for row in tx_rows
                             if row["status"] == "ok" and row.get("label", "") == ""
                             and row.get("payload_sha256") in rx_by_hash), None)
                if pair:
                    for row in pair:
                        row.update(timing_method="payload-byte-markers", session_started_monotonic_ms=1000,
                                   first_payload_byte_monotonic_ms=1200, last_payload_byte_monotonic_ms=2200)
                    rx_file.write_text("".join(json.dumps(row) + "\n" for row in rx_rows), encoding="utf-8")
                    break
            else:
                self.fail(f"Missing matched synthetic source for {route}")
            tx_file.write_text("".join(json.dumps(row) + "\n" for row in tx_rows), encoding="utf-8")

        check, goodput = self.generate()
        self.assertEqual(check["status"], "pass")
        self.assertEqual(goodput["routes"]["A-D"]["tx_goodput_bps_median"], 64_000_000)

        rx_file = self.root / "received/A-D-receive.jsonl"
        rows = [json.loads(line) for line in rx_file.read_bytes().splitlines()]
        row, = [row for row in rows if row.get("timing_method") == "payload-byte-markers"]
        for field, value in (("croc_sha256", "0" * 64), ("route", "A-B"), ("payload_sha256", "0" * 64)):
            with self.subTest(field=field):
                original = row[field]
                row[field] = value
                rx_file.write_text("".join(json.dumps(item) + "\n" for item in rows), encoding="utf-8")
                check, _ = self.generate()
                self.assertEqual(check["status"], "blocked")
                self.assertIn("A-D", check["routes_missing_payload_markers"])
                row[field] = original


@unittest.skipUnless(ARTIFACT.is_dir(), "preflight artifacts belong to the source checkout")
class R21CrocRunnerTests(unittest.TestCase):
    def test_timeout_with_no_output(self):
        runner = load_runner("r21_croc")
        with tempfile.TemporaryDirectory() as folder:
            start = time.monotonic()
            result = runner.run_croc(Path(sys.executable), ["-c", "import time; time.sleep(7)"],
                                     "test-only-code", Path(folder), 1)
        self.assertLess(time.monotonic() - start, 5)
        self.assertIn("error: runner timeout", result["errors"])
        self.assertNotEqual(result["exit_code"], 0)

    def test_only_completion_progress_has_no_timing_estimate(self):
        runner = load_runner("r21_croc")
        with tempfile.TemporaryDirectory() as folder:
            result = runner.run_croc(Path(sys.executable), ["-c", "print('100% |')"],
                                     "test-only-code", Path(folder), 1)
        self.assertEqual(result["last_percent"], 100)
        self.assertIsNone(result["progress_setup_ms"])
        self.assertIsNone(result["progress_transfer_ms"])

    def test_sender_does_not_print_environment_code(self):
        runner = load_runner("r21_croc")
        stdout = io.StringIO()
        with patch.dict(os.environ, CROC_SECRET="test-only-code"), patch.object(
            sys, "argv", ["r21_croc", "send", "--croc", sys.executable, "--route", "A-D", "--mode", "relay"],
        ), patch.object(runner, "croc_version", return_value="fixture"), patch.object(
            runner, "sha256", return_value="0" * 64,
        ), patch.object(runner, "run_batch", return_value={"status": "ok"}) as batch, contextlib.redirect_stdout(stdout):
            self.assertEqual(runner.main(), 0)
        self.assertEqual(batch.call_args.args[4], "test-only-code")
        self.assertNotIn("test-only-code", stdout.getvalue())
