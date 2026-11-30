"""Regression coverage for reports from the Croc smoke runner."""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from scripts import croc_smoke
except ModuleNotFoundError as error:
    if error.name != "scripts":
        raise
    raise unittest.SkipTest("Smoke scripts are kept outside the installed wheel") from error


class CrocSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_tailcat_summary_keeps_verified_transfer_failed(self):
        payload = b"synthetic smoke fixture"
        sha256 = hashlib.sha256(payload).hexdigest()
        report = {"cases": []}

        async def transfer_without_summary(label, adapter, fixture, destination, cases, rooms, **options):
            destination.write_bytes(fixture.read_bytes())
            case = {"name": label, "status": "fail", "destination_exists": True, "roles": {}}
            for role, started in (("rx", 1), ("tx", 2)):
                case["roles"][role] = {
                    "status": "ok",
                    "process": {
                        "exit_code": 0, "tailcat_summary": None,
                        "started_monotonic": started, "stopped_monotonic": 3,
                    },
                }
            cases.append(case)
            return case, None

        with tempfile.TemporaryDirectory() as temp:
            area = Path(temp)
            fixture = area / "fixture.bin"
            fixture.write_bytes(payload)
            with (
                patch.multiple(croc_smoke, FIXTURE_SIZE=len(payload), FIXTURE_SHA256=sha256),
                patch.object(croc_smoke, "CrocAdapter"),
                patch.object(croc_smoke.ctypes, "windll", create=True),
                patch.object(croc_smoke, "run_case", side_effect=transfer_without_summary),
                self.assertRaisesRegex(croc_smoke.CrocError, "^LAB_TAILCAT_SUMMARY_MISSING$"),
            ):
                await croc_smoke.simulate(
                    fixture, fixture, area, report, tailcat=True, rendezvous="1.getcroc.com:9009",
                )

        self.assertEqual(len(report["cases"]), 1)
        self.assertEqual(report["cases"][0]["received_sha256"], sha256)
        self.assertEqual(report["cases"][0]["status"], "fail")

    def test_direct_only_requires_zero_relay_counters_on_both_peers(self):
        payload = b"synthetic smoke fixture"
        sha256 = hashlib.sha256(payload).hexdigest()
        tx = {"streams": 1, "sent": len(payload), "direct_only": True, "derp_data_bytes": 0}
        for rx_counter, expected_status in ((None, "fail"), (1, "fail"), (0, "pass")):
            with self.subTest(rx_counter=rx_counter), tempfile.TemporaryDirectory() as temp:
                destination = Path(temp) / "fixture.bin"
                destination.write_bytes(payload)
                rx = {"streams": 1, "received": len(payload), "direct_only": True}
                if rx_counter is not None:
                    rx["derp_data_bytes"] = rx_counter
                case = {"status": "fail", "destination_exists": True, "roles": {}}
                for role, started, summary in (("rx", 1, rx), ("tx", 2, tx)):
                    case["roles"][role] = {"status": "ok", "process": {
                        "exit_code": 0, "tailcat_summary": summary,
                        "started_monotonic": started, "stopped_monotonic": 3,
                    }}
                with patch.multiple(croc_smoke, FIXTURE_SIZE=len(payload), FIXTURE_SHA256=sha256):
                    if expected_status == "pass":
                        croc_smoke.check_success(case, destination, "rx", tailcat=True, direct_only=True)
                    else:
                        with self.assertRaisesRegex(croc_smoke.CrocError, "^LAB_DIRECT_ONLY_EVIDENCE_MISSING$"):
                            croc_smoke.check_success(case, destination, "rx", tailcat=True, direct_only=True)
                self.assertEqual(case["status"], expected_status)
