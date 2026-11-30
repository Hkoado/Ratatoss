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
