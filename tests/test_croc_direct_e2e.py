"""Expectations of the direct-only Croc end-to-end runner (#89)."""

import importlib.util
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "packaging" / "croc-direct" / "e2e.py"
if not SCRIPT.is_file():
    raise unittest.SkipTest("Packaging scripts are kept outside the installed wheel")
spec = importlib.util.spec_from_file_location("croc_direct_e2e", SCRIPT)
e2e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e2e)

DIGEST = "a" * 64


def side(exit_code=0, *, path="direct", derp=0, blocked=0, enabled=True, markers=(), counters=True,
         families=("v6",)):
    summary = None if path is None else {
        "path": path, "streams": 8, "sent": 0, "received": 0, "derp_data_bytes": derp,
        "relay_blocked_packets": blocked, "direct_only": enabled,
    }
    reported = {"derp_data_bytes": derp, "relay_blocked_packets": blocked, "direct_only": enabled}
    return {"exit_code": exit_code, "summary": summary, "counters": reported if counters else None,
            "markers": list(markers), "families": list(families)}


class ExpectationTests(unittest.TestCase):
    def test_summary_pattern_reads_the_direct_only_counters(self):
        line = ("Tailcat transport summary: path=direct streams=8 setup=1.2s sent=16777216 received=40 "
                "derp_data_bytes=0 relay_blocked_packets=12 direct_only=true")
        self.assertEqual(e2e.SUMMARY.search(line).groups(),
                         ("direct", "8", "16777216", "40", "0", "12", "true"))

    def test_direct_case_requires_zero_relay_bytes_on_both_peers(self):
        good = {"tx": side(), "rx": side(), "received_sha256": DIGEST}
        self.assertTrue(all(e2e.expectations("direct", good, DIGEST).values()))
        leaked = dict(good, rx=side(derp=148))
        self.assertFalse(e2e.expectations("direct", leaked, DIGEST)["zero_relay_bytes"])
        relayed = dict(good, tx=side(path="derp"))
        self.assertFalse(e2e.expectations("direct", relayed, DIGEST)["path_direct"])
        unnamed = dict(good, rx=side(families=()))
        self.assertFalse(e2e.expectations("direct", unnamed, DIGEST)["family_reported"])

    def test_blocked_direct_path_must_fail_without_relay_bytes(self):
        failed = {"tx": side(1, path=None, blocked=3), "rx": side(1, path=None, blocked=5),
                  "received_sha256": None}
        self.assertTrue(all(e2e.expectations("no-direct-path", failed, DIGEST).values()))
        delivered = {"tx": side(), "rx": side(derp=10), "received_sha256": DIGEST}
        checks = e2e.expectations("no-direct-path", delivered, DIGEST)
        self.assertFalse(checks["transfer_failed"] or checks["zero_relay_bytes"])
        # Missing counters are not evidence of zero relay bytes.
        silent = {"tx": side(1, path=None, counters=False), "rx": side(1, path=None, blocked=5),
                  "received_sha256": None}
        checks = e2e.expectations("no-direct-path", silent, DIGEST)
        self.assertFalse(checks["counters_reported"] or checks["zero_relay_bytes"])

    def test_failure_counters_line_is_parsed(self):
        line = "Tailcat relay counters: derp_data_bytes=0 relay_blocked_packets=31 direct_only=true"
        self.assertEqual(e2e.COUNTERS.search(line).groups(), ("0", "31", "true"))

    def test_baseline_and_unsupported_peer(self):
        baseline = {"tx": side(path="derp", derp=4096, enabled=False), "rx": side(path="derp", enabled=False),
                    "received_sha256": DIGEST}
        self.assertTrue(all(e2e.expectations("relay-baseline", baseline, DIGEST).values()))
        refused = {"tx": side(1, path=None, markers=["unsupported_peer"]), "rx": side(1, path=None),
                   "received_sha256": None}
        self.assertTrue(all(e2e.expectations("unsupported-peer", refused, DIGEST).values()))

    def test_session_codes_follow_the_controller_format(self):
        code = e2e.session_code()
        self.assertRegex(code, r"\A[A-Za-z0-9]{4}-[0-9a-f]{32}\Z")
        self.assertNotEqual(code, e2e.session_code())


if __name__ == "__main__":
    unittest.main()
