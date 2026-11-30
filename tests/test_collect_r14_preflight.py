import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


INSTALLER_SHA = "a" * 64
CROC_SHA = "b" * 64
PAYLOAD_SHA = "c" * 64


def node_record(installer_sha=INSTALLER_SHA, peers=("B",), evidence=("node-a.log",)):
    return {
        "os": "Windows 11 Pro 23H2 build 22631.6199 x64",
        "installer_sha256": installer_sha,
        "loopback_ui": True,
        "enrolled": True,
        "paired_with": list(peers),
        "evidence": list(evidence),
    }


def session_record():
    return {
        "session": {"id": "r14-preflight-synthetic", "operated_at": "2026-12-01T09:00:00+07:00"},
        "installer": {
            "version": "0.1.0",
            "sha256": INSTALLER_SHA,
            "evidence": ["installer-manifest.json"],
        },
        "nodes": {
            "A": node_record(peers=("B", "C", "D"), evidence=("node-a.log",)),
            "B": node_record(peers=("A", "C"), evidence=("node-b.log",)),
            "C": node_record(peers=("A", "B"), evidence=("node-c.log",)),
            "D": node_record(peers=("A",), evidence=("node-d.log",)),
        },
        "lan_bc": {
            "croc_version": "11.6.5",
            "croc_sha256": CROC_SHA,
            "machine_ids": {"B": "lab-b-windows-11", "C": "lab-c-windows-11"},
            "config": {
                "relay": "private-lan:9010",
                "route": "direct",
                "flags": ["--no-compress", "--disable-clipboard"],
            },
            "directions": {
                "b-to-c": {
                    "from": "B",
                    "to": "C",
                    "route": "direct",
                    "bytes": 33554432,
                    "payload_sha256": PAYLOAD_SHA,
                    "elapsed_ms": 1250.5,
                    "evidence": ["lan-b-to-c.log"],
                },
                "c-to-b": {
                    "from": "C",
                    "to": "B",
                    "route": "direct",
                    "bytes": 33554432,
                    "payload_sha256": PAYLOAD_SHA,
                    "elapsed_ms": 1310.0,
                    "evidence": ["lan-c-to-b.log"],
                },
            },
        },
        "cases": {
            "paired-target": {"status": "pass", "evidence": ["case-paired-target.log"]},
            "consent-before-rx": {
                "status": "blocked",
                "reason": "Chưa chạy ca giữ offer chờ xác nhận.",
            },
        },
    }


class TestCollectR14Preflight(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        roots = [Path(__file__).resolve().parent.parent]
        if "GITHUB_WORKSPACE" in os.environ:
            roots.append(Path(os.environ["GITHUB_WORKSPACE"]))
        for root in roots:
            script = root / "scripts" / "collect_r14_preflight.py"
            if script.is_file():
                cls.script = script
                return
        raise unittest.SkipTest("scripts/collect_r14_preflight.py not found outside repository")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "readiness.json"

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def write_bytes(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def write_session(self, record=None):
        record = session_record() if record is None else record
        for name in ("node-a.log", "node-b.log", "node-c.log", "node-d.log",
                     "case-paired-target.log"):
            self.write(name, "quan sát đã lược bí mật\n")
        self.write("installer-manifest.json",
                   '{"installer": "candidate", "authenticode": "NotSigned"}\n')
        self.write("lan-b-to-c.log", "tiến trình B->C hoàn tất, SHA-256 khớp\n")
        self.write("lan-c-to-b.log", "tiến trình C->B hoàn tất, SHA-256 khớp\n")
        path = self.root / "session.json"
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
        return path

    def collect(self, session):
        completed = subprocess.run(
            [sys.executable, str(self.script), "--session", str(session),
             "--output", str(self.output)],
            capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(self.output.read_text(encoding="utf-8"))

    def check(self):
        return subprocess.run(
            [sys.executable, str(self.script), "--check", str(self.output)],
            capture_output=True, text=True, encoding="utf-8")

    def test_complete_session_passes_both_checks(self):
        report = self.collect(self.write_session())
        checks = report["checks"]
        self.assertEqual(checks["same-installer-abcd"]["status"], "pass")
        self.assertEqual(checks["measured-lan-bc"]["status"], "pass")
        evidence = checks["same-installer-abcd"]["evidence"]
        self.assertIn("installer-manifest.json", evidence)
        self.assertIn("node-d.log", evidence)
        self.assertEqual(
            evidence["node-a.log"],
            hashlib.sha256((self.root / "node-a.log").read_bytes()).hexdigest())
        self.assertIn("lan-c-to-b.log", checks["measured-lan-bc"]["evidence"])
        self.assertEqual(self.check().returncode, 0)

    def test_different_installer_on_one_node_blocks_the_check(self):
        record = session_record()
        record["nodes"]["C"]["installer_sha256"] = "d" * 64
        report = self.collect(self.write_session(record))
        check = report["checks"]["same-installer-abcd"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("node C", check["reason"])
        self.assertNotIn("evidence", check)
        self.assertEqual(report["checks"]["measured-lan-bc"]["status"], "pass")

    def test_missing_loopback_enrollment_or_peer_blocks_the_check(self):
        record = session_record()
        record["nodes"]["D"]["loopback_ui"] = False
        record["nodes"]["D"]["enrolled"] = False
        record["nodes"]["D"]["paired_with"] = []
        check = self.collect(self.write_session(record))["checks"]["same-installer-abcd"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("loopback UI", check["reason"])
        self.assertIn("enroll", check["reason"])
        self.assertIn("no paired peer", check["reason"])

    def test_invalid_peer_is_rejected(self):
        record = session_record()
        record["nodes"]["B"]["paired_with"] = ["B"]
        check = self.collect(self.write_session(record))["checks"]["same-installer-abcd"]
        self.assertIn("invalid paired peer", check["reason"])

    def test_missing_node_blocks_the_check(self):
        record = session_record()
        del record["nodes"]["A"]
        check = self.collect(self.write_session(record))["checks"]["same-installer-abcd"]
        self.assertIn("nodes missing from the session: A", check["reason"])

    def test_lan_needs_both_directions(self):
        record = session_record()
        del record["lan_bc"]["directions"]["c-to-b"]
        check = self.collect(self.write_session(record))["checks"]["measured-lan-bc"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("c-to-b", check["reason"])

    def test_lan_needs_croc_version_and_locked_config(self):
        record = session_record()
        record["lan_bc"]["croc_version"] = " "
        record["lan_bc"]["config"].pop("route")
        check = self.collect(self.write_session(record))["checks"]["measured-lan-bc"]
        self.assertIn("croc_version", check["reason"])
        self.assertIn("route", check["reason"])

    def test_missing_evidence_file_blocks_the_check(self):
        record = session_record()
        record["lan_bc"]["directions"]["b-to-c"]["evidence"] = ["lan-missing.log"]
        check = self.collect(self.write_session(record))["checks"]["measured-lan-bc"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("lan-missing.log", check["reason"])

    def test_unredacted_secret_blocks_the_check(self):
        session = self.write_session()
        self.write("lan-b-to-c.log", "CROC_SECRET=1234-word-word\n")
        check = self.collect(session)["checks"]["measured-lan-bc"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("CROC_SECRET is not redacted", check["reason"])
        self.assertNotIn("1234-word-word", check["reason"])
        self.assertNotIn("(?i)", check["reason"])

    def test_redacted_marker_keeps_the_evidence(self):
        session = self.write_session()
        self.write("node-b.log", "CROC_SECRET=<redacted> relay password=<redacted>\n")
        report = self.collect(session)
        self.assertEqual(report["checks"]["same-installer-abcd"]["status"], "pass")

    def collect_fails(self, session, output=None):
        completed = subprocess.run(
            [sys.executable, str(self.script), "--session", str(session),
             "--output", str(output or self.output)],
            capture_output=True, text=True, encoding="utf-8")
        self.assertNotEqual(completed.returncode, 0)
        return completed

    # Review of #111: a secret next to a masked field on the same line still leaks.
    def test_masked_field_does_not_hide_a_secret_on_the_same_line(self):
        session = self.write_session()
        self.write("node-b.log", "token=<redacted> CROC_SECRET=1234-word-word\n")
        check = self.collect(session)["checks"]["same-installer-abcd"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("CROC_SECRET is not redacted", check["reason"])

    def test_quoted_json_secret_field_is_scanned(self):
        session = self.write_session()
        self.write("node-b.log", '{"token": "abc123", "relay_password": "<redacted>"}\n')
        check = self.collect(session)["checks"]["same-installer-abcd"]
        self.assertIn("token is not redacted", check["reason"])

    def test_croc_code_on_its_own_command_line_is_scanned(self):
        session = self.write_session()
        self.write("lan-b-to-c.log", "On the other computer run:\n    croc 1234-alpha-beta-gamma\n")
        check = self.collect(session)["checks"]["measured-lan-bc"]
        self.assertIn("Croc code is not redacted", check["reason"])

    def test_utf16_log_without_bom_is_scanned(self):
        session = self.write_session()
        self.write_bytes("lan-c-to-b.log", "CROC_SECRET=1234-word-word\r\n".encode("utf-16-le"))
        check = self.collect(session)["checks"]["measured-lan-bc"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("CROC_SECRET is not redacted", check["reason"])

    def test_utf16_log_with_bom_and_masked_fields_is_kept(self):
        session = self.write_session()
        self.write_bytes("lan-c-to-b.log", "CROC_SECRET=<redacted> hoàn tất\r\n".encode("utf-16"))
        self.assertEqual(self.collect(session)["checks"]["measured-lan-bc"]["status"], "pass")
        self.assertEqual(self.check().returncode, 0)

    def test_undecodable_text_evidence_blocks_the_check(self):
        session = self.write_session()
        self.write_bytes("lan-c-to-b.log", b"\xff\x00\xfe\x01\x80")
        check = self.collect(session)["checks"]["measured-lan-bc"]
        self.assertIn("cannot be decoded and scanned", check["reason"])

    # Review of #111: B and C must be two machines and each direction needs its route.
    def test_same_machine_for_b_and_c_blocks_the_lan_check(self):
        record = session_record()
        record["lan_bc"]["machine_ids"] = {"B": "lab-mac", "C": "LAB-MAC"}
        check = self.collect(self.write_session(record))["checks"]["measured-lan-bc"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("two different machines", check["reason"])

    def test_missing_machine_ids_block_the_lan_check(self):
        record = session_record()
        del record["lan_bc"]["machine_ids"]
        check = self.collect(self.write_session(record))["checks"]["measured-lan-bc"]
        self.assertIn("machine_ids", check["reason"])

    def test_unknown_route_blocks_the_lan_check(self):
        record = session_record()
        record["lan_bc"]["config"]["route"] = "unknown"
        record["lan_bc"]["directions"]["b-to-c"]["route"] = "unknown"
        check = self.collect(self.write_session(record))["checks"]["measured-lan-bc"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("unknown path is not a measured LAN transfer", check["reason"])
        self.assertIn("b-to-c needs the observed route", check["reason"])

    def test_direction_route_must_match_the_locked_config(self):
        record = session_record()
        record["lan_bc"]["directions"]["c-to-b"]["route"] = "relay"
        check = self.collect(self.write_session(record))["checks"]["measured-lan-bc"]
        self.assertIn("c-to-b took the relay route but the locked config is direct",
                      check["reason"])

    def test_swapped_direction_endpoints_block_the_lan_check(self):
        record = session_record()
        record["lan_bc"]["directions"]["b-to-c"].update({"from": "C", "to": "B"})
        check = self.collect(self.write_session(record))["checks"]["measured-lan-bc"]
        self.assertIn("b-to-c must travel from B to C", check["reason"])

    # Review of #111: a ring of one-sided pairs is not a confirmed pair.
    def test_one_sided_pair_ring_blocks_the_installer_check(self):
        record = session_record()
        for node, peer in (("A", "B"), ("B", "C"), ("C", "D"), ("D", "A")):
            record["nodes"][node]["paired_with"] = [peer]
        check = self.collect(self.write_session(record))["checks"]["same-installer-abcd"]
        self.assertEqual(check["status"], "blocked")
        for node in "ABCD":
            self.assertIn(f"node {node} has no peer that confirms the pair at both ends",
                          check["reason"])

    def test_one_confirmed_pair_per_node_is_enough(self):
        record = session_record()
        record["nodes"]["A"]["paired_with"] = ["B", "D"]
        record["nodes"]["B"]["paired_with"] = ["A"]
        record["nodes"]["C"]["paired_with"] = ["D", "B"]
        record["nodes"]["D"]["paired_with"] = ["C"]
        check = self.collect(self.write_session(record))["checks"]["same-installer-abcd"]
        self.assertEqual(check["status"], "pass", check.get("reason"))

    # Review of #111: the report must sit next to the session it was built from.
    def test_output_outside_the_session_folder_is_rejected(self):
        session = self.write_session()
        output = self.root / "elsewhere" / "readiness.json"
        completed = self.collect_fails(session, output)
        self.assertIn("--output must be written next to --session", completed.stderr)
        self.assertFalse(output.exists())

    # Review of #111: a symlink that leaves the folder is rejected after resolving.
    def link_outside(self, name):
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        target = Path(outside.name) / name
        link = self.root / name
        target.write_bytes(link.read_bytes())
        link.unlink()
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks are not available here: {exc}")

    def test_symlinked_evidence_outside_the_folder_is_rejected(self):
        session = self.write_session()
        self.link_outside("node-b.log")
        check = self.collect(session)["checks"]["same-installer-abcd"]
        self.assertEqual(check["status"], "blocked")
        self.assertIn("evidence must stay in the session folder: node-b.log", check["reason"])

    def test_check_rejects_symlinked_evidence_outside_the_folder(self):
        self.collect(self.write_session())
        self.link_outside("node-c.log")
        completed = self.check()
        self.assertEqual(completed.returncode, 1)
        self.assertIn("node-c.log must stay in the report folder", completed.stdout)

    # Review of #111: NaN and Infinity are not durations.
    def test_non_finite_elapsed_ms_blocks_the_lan_check(self):
        for value in (float("nan"), float("inf")):
            with self.subTest(value=value):
                record = session_record()
                record["lan_bc"]["directions"]["c-to-b"]["elapsed_ms"] = value
                check = self.collect(self.write_session(record))["checks"]["measured-lan-bc"]
                self.assertEqual(check["status"], "blocked")
                self.assertIn("c-to-b needs a finite positive elapsed_ms", check["reason"])

    def test_handoff_cases_keep_status_and_evidence(self):
        report = self.collect(self.write_session())
        cases = report["handoff-cases"]
        self.assertEqual(cases["paired-target"]["status"], "pass")
        self.assertEqual(
            cases["paired-target"]["evidence"]["case-paired-target.log"],
            hashlib.sha256((self.root / "case-paired-target.log").read_bytes()).hexdigest())
        self.assertEqual(cases["consent-before-rx"]["status"], "blocked")
        self.assertEqual(cases["tab-reopen"]["status"], "not_run")
        self.assertIn("reason", cases["tab-reopen"])

    def test_case_without_reason_is_rejected(self):
        record = session_record()
        record["cases"]["session-limit"] = {"status": "not_run"}
        completed = subprocess.run(
            [sys.executable, str(self.script), "--session", str(self.write_session(record)),
             "--output", str(self.output)],
            capture_output=True, text=True, encoding="utf-8")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("session-limit", completed.stderr)
        self.assertFalse(self.output.exists())

    def test_unknown_case_name_is_rejected(self):
        record = session_record()
        record["cases"]["tab-reload"] = {"status": "not_run", "reason": "typo"}
        completed = subprocess.run(
            [sys.executable, str(self.script), "--session", str(self.write_session(record)),
             "--output", str(self.output)],
            capture_output=True, text=True, encoding="utf-8")
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("tab-reload", completed.stderr)

    def test_check_rejects_tampered_evidence(self):
        self.collect(self.write_session())
        self.write("node-c.log", "quan sát đã thay đổi sau khi ghi readiness\n")
        completed = self.check()
        self.assertEqual(completed.returncode, 1)
        self.assertIn("node-c.log", completed.stdout)

    def test_check_rejects_pass_without_evidence(self):
        self.collect(self.write_session())
        report = json.loads(self.output.read_text(encoding="utf-8"))
        report["checks"]["measured-lan-bc"] = {"status": "pass"}
        self.output.write_text(json.dumps(report), encoding="utf-8")
        completed = self.check()
        self.assertEqual(completed.returncode, 1)
        self.assertIn("pass needs evidence", completed.stdout)


if __name__ == "__main__":
    unittest.main()
