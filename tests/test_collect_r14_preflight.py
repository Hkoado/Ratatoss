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
            "A": node_record(peers=("B", "C"), evidence=("node-a.log",)),
            "B": node_record(peers=("A", "C"), evidence=("node-b.log",)),
            "C": node_record(peers=("B",), evidence=("node-c.log",)),
            "D": node_record(peers=("A",), evidence=("node-d.log",)),
        },
        "lan_bc": {
            "croc_version": "11.6.5",
            "croc_sha256": CROC_SHA,
            "config": {
                "relay": "private-lan:9010",
                "route": "direct",
                "flags": ["--no-compress", "--disable-clipboard"],
            },
            "directions": {
                "b-to-c": {
                    "bytes": 33554432,
                    "payload_sha256": PAYLOAD_SHA,
                    "elapsed_ms": 1250.5,
                    "evidence": ["lan-b-to-c.log"],
                },
                "c-to-b": {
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
        self.assertIn("still contains", check["reason"])

    def test_redacted_marker_keeps_the_evidence(self):
        session = self.write_session()
        self.write("node-b.log", "CROC_SECRET=<redacted> relay password=<redacted>\n")
        report = self.collect(session)
        self.assertEqual(report["checks"]["same-installer-abcd"]["status"], "pass")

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
