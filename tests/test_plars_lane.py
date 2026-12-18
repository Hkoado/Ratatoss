"""U03 lane: fallback reason (F5), embedded cooldown and cross-platform decision_log checks."""

import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from uuid import uuid4

from ratatoss.controller.config import load_embedded_plars
from ratatoss.embedded_controller import EmbeddedRuntime, profiles_for
from test_embedded_plars import PROFILE, EmbeddedPlarsTests
from test_node_agent import BUDGET
from test_pairing import Fixture, wait_for
from test_ui_extras import Stub, fixture_state

CODE_INVALID = "PLARS_CONFIG_INVALID"


class SchedulerNoteTests(Fixture):
    """F5: a profile that exists but is wrong must say why the schedule is fixed."""

    write_profile = EmbeddedPlarsTests.write_profile
    pair_managers = EmbeddedPlarsTests.pair_managers
    loopback = EmbeddedPlarsTests.loopback
    make_job = EmbeddedPlarsTests.make_job

    def status(self, source, job):
        return source.request("GET", f"/v1/jobs/{job['job_id']}/status").body

    def test_invalid_profile_reports_a_reason_code_over_http(self):
        self.pair_managers(self.b)
        for profile in (PROFILE.replace('["uplink"]', '["typo"]'), "max_sessions = [",
                        PROFILE.replace('mode = "swarm"', 'mode = "auto"\nmin_samples = 1')):
            with self.subTest(profile=profile[:24]):
                self.write_profile(profile)
                with self.assertLogs("ratatoss.embedded_controller", logging.WARNING):
                    runtime, source = self.loopback()
                job, _ = self.make_job(source, [self.b])
                body = self.status(source, job)
                self.assertEqual(body["scheduler"], "fixed")
                self.assertEqual(body["scheduler_note"], CODE_INVALID)
                # The code never carries the data directory or a configured value.
                self.assertNotIn(str(self.a.data_dir), json.dumps(body))

    def test_unreadable_profile_reports_its_own_code(self):
        self.pair_managers(self.b)
        self.write_profile(PROFILE)
        with mock.patch("ratatoss.embedded_controller.load_embedded_plars", side_effect=PermissionError("no")):
            with self.assertLogs("ratatoss.embedded_controller", logging.WARNING):
                _, source = self.loopback()
        job, _ = self.make_job(source, [self.b])
        body = self.status(source, job)
        self.assertEqual((body["scheduler"], body["scheduler_note"]), ("fixed", "PLARS_CONFIG_UNREADABLE"))

    def test_absent_and_valid_profiles_have_no_note(self):
        self.pair_managers(self.b)
        _, source = self.loopback()
        job, _ = self.make_job(source, [self.b])
        body = self.status(source, job)
        self.assertEqual(body["scheduler"], "PLARS")
        self.assertNotIn("scheduler_note", body)
        self.write_profile(PROFILE)
        _, source = self.loopback()
        body = self.status(source, job)
        self.assertEqual(body["scheduler"], "PLARS")
        self.assertNotIn("scheduler_note", body)


class EmbeddedCooldownTests(Fixture):
    """Cooldown is part of the embedded controller's decisions, not only of the standalone one."""

    write_profile = EmbeddedPlarsTests.write_profile
    trace = EmbeddedPlarsTests.trace
    pair_managers = EmbeddedPlarsTests.pair_managers
    loopback = EmbeddedPlarsTests.loopback
    make_job = EmbeddedPlarsTests.make_job
    accept = EmbeddedPlarsTests.accept
    touch = EmbeddedPlarsTests.touch
    assignments = staticmethod(EmbeddedPlarsTests.assignments)

    def test_running_lease_is_kept_and_cooldown_is_logged_with_configured_values(self):
        self.write_profile(PROFILE)
        self.pair_managers(self.b)
        runtime, source = self.loopback()
        self.assertEqual(runtime.config.plars.cooldown.cooldown_ms, 10000)
        job, _ = self.make_job(source, [self.b])
        job_id = job["job_id"]
        target, _ = self.accept(source, job, self.b, forward=False)
        self.touch(source, job_id, [0, 1], scoped=False)
        self.touch(target, job_id, [])
        lease, = wait_for(lambda: self.assignments(target, job_id))
        target.request("POST", f"/v1/assignments/{lease['assignment_id']}/ready", key=str(uuid4()), job_scope=job_id)
        b = self.b.identity.device_id

        def kept():
            return [item for record in self.trace() if record["job_id"] == job_id
                    for item in record["cooldown"] if item.get("reason") == "KEEP_RUNNING"]

        wait_for(kept)
        kept_item = kept()[0]
        self.assertEqual(kept_item["action"], "KEEP")
        self.assertGreater(kept_item["cooldown_left_ms"], 0)
        record = next(r for r in self.trace() if r["job_id"] == job_id and r["cooldown"])
        self.assertEqual(record["policy"]["cooldown"],
                         {"cooldown_ms": 10000, "min_gain_ms": 2000, "min_gain_permille": 100})
        self.assertIn(b, json.dumps(record["cooldown"]))
        # No second lease while the first one runs.
        self.assertEqual([item["batch_id"] for item in self.assignments(target, job_id)], [lease["batch_id"]])


def can_symlink() -> bool:
    with tempfile.TemporaryDirectory() as directory:
        try:
            os.symlink(Path(directory) / "x", Path(directory) / "y")
        except (OSError, NotImplementedError):
            return False
        return True


class DecisionLogPathTests(Fixture):
    """_embedded_log: every unsafe path is a ValueError that names decision_log."""

    write_profile = EmbeddedPlarsTests.write_profile

    def load(self, path):
        self.write_profile(PROFILE.replace('"plars.jsonl"', json.dumps(path)))
        return load_embedded_plars(self.a.data_dir / "embedded-plars.toml",
                                   profiles_for({"direct": BUDGET}), self.a.identity.device_id)

    def assertRejected(self, path):
        with self.assertRaisesRegex(ValueError, "decision_log"):
            self.load(path)
        profiles = profiles_for({"direct": BUDGET})
        with self.assertLogs("ratatoss.embedded_controller", logging.WARNING):
            self.assertIsNone(EmbeddedRuntime(self.a.data_dir, self.a, lambda: "S", profiles).config.plars)

    def test_dot_dot_absolute_and_mixed_separators(self):
        for path in ("..", "../x.jsonl", "logs/../../x.jsonl", "logs\\..\\..\\x.jsonl", "..\\x.jsonl",
                     "/etc/x.jsonl", "\\x.jsonl", "C:/x.jsonl", "C:x.jsonl", "\\\\host\\share\\x.jsonl",
                     "//host/share/x.jsonl", "\\\\?\\C:\\x.jsonl", ""):
            with self.subTest(path=path):
                self.assertRejected(path)

    def test_characters_windows_forbids_are_rejected_on_every_platform(self):
        # The same profile must mean the same thing on every Node, and Windows cannot
        # create these names (":" would even open an alternate data stream).
        for path in ("a<b.jsonl", "a>b.jsonl", "a?b.jsonl", "a*b.jsonl", 'a"b.jsonl', "a|b.jsonl",
                     "a:b.jsonl", "plars.jsonl:stream", "a\x01b.jsonl", "a\nb.jsonl",
                     "logs/a|b.jsonl", "plars.jsonl.", "plars.jsonl ", "logs /x.jsonl"):
            with self.subTest(path=path):
                self.assertRejected(path)

    def test_windows_device_names_are_rejected_on_every_platform(self):
        for path in ("CON", "con.jsonl", "NUL.jsonl", "nul.JSONL", "PRN.jsonl", "AUX.jsonl", "COM1.jsonl",
                     "lpt9.jsonl", "logs/CON.jsonl", "logs/NUL.jsonl", "COM\u00b9.jsonl", "CON.txt.jsonl"):
            with self.subTest(path=path):
                self.assertRejected(path)

    def test_ordinary_names_still_load(self):
        for path in ("plars.jsonl", "logs/plars.jsonl", "console.jsonl", "nulls.jsonl", "com10.jsonl",
                     "logs/decisions-2026.jsonl"):
            with self.subTest(path=path):
                loaded = self.load(path)
                self.assertEqual(loaded[2].decision_log.name, Path(path).name)
                self.assertTrue(loaded[2].decision_log.is_relative_to(self.a.data_dir.resolve()))

    @unittest.skipUnless(can_symlink(), "creating symlinks needs a privilege this account lacks")
    def test_symlinks_are_rejected(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        (outside / "target.jsonl").write_text("", encoding="utf-8")
        inside = self.a.data_dir / "inside.jsonl"
        inside.write_text("", encoding="utf-8")
        os.symlink(outside / "target.jsonl", self.a.data_dir / "linked-out.jsonl")
        os.symlink(inside, self.a.data_dir / "linked-in.jsonl")
        os.symlink(outside, self.a.data_dir / "logs", target_is_directory=True)
        for path in ("linked-out.jsonl", "linked-in.jsonl", "logs/plars.jsonl"):
            with self.subTest(path=path):
                self.assertRejected(path)
        self.assertFalse((outside / "plars.jsonl").exists())

    @unittest.skipUnless(sys.platform == "win32", "directory junctions exist only on Windows")
    def test_junction_under_logs_is_rejected(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        junction = self.a.data_dir / "logs"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
                              capture_output=True, text=True)
        if made.returncode != 0:
            self.skipTest("could not create a junction")
        self.addCleanup(lambda: os.rmdir(junction))
        self.assertRejected("logs/plars.jsonl")
        self.assertFalse((outside / "plars.jsonl").exists())

    @unittest.skipUnless(sys.platform != "win32", "POSIX path semantics")
    def test_posix_backslash_is_a_separator_not_a_filename_character(self):
        self.assertRejected("..\\x.jsonl")


@unittest.skipUnless(os.environ.get("RATATOSS_TEST_CHROMIUM"), "RATATOSS_TEST_CHROMIUM not set")
class SchedulerNoteUiTests(unittest.TestCase):
    """UI: the job card says why the schedule is fixed (real Chrome against the loopback stub)."""

    def setUp(self):
        from playwright.sync_api import sync_playwright
        import test_ui_extras
        state = fixture_state()
        base = state["jobs"][1]
        state["jobs"] = [
            {**base, "job_id": "j-bad", "scheduler": "fixed", "scheduler_note": CODE_INVALID},
            {**base, "job_id": "j-unreadable", "scheduler": "fixed", "scheduler_note": "PLARS_CONFIG_UNREADABLE"},
            {**base, "job_id": "j-plain", "scheduler": "fixed"},
            {**base, "job_id": "j-weird", "scheduler": "fixed", "scheduler_note": "<img src=x onerror=alert(1)>"},
            {**base, "job_id": "j-plars", "scheduler": "PLARS", "scheduler_note": CODE_INVALID},
        ]
        patcher = mock.patch.object(test_ui_extras, "fixture_state", lambda: state)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stub = Stub()
        self.addCleanup(self.stub.server.shutdown)
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(executable_path=os.environ["RATATOSS_TEST_CHROMIUM"])
        self.addCleanup(browser.close)
        self.page = browser.new_page()
        self.page.goto(self.stub.url)

    def test_scheduler_note_is_shown_next_to_the_fixed_label(self):
        from playwright.sync_api import expect
        card = lambda name: self.page.locator(f'[data-job-id="{name}"] .job-scheduler')
        expect(card("j-bad")).to_have_text("Lập lịch: cố định (cấu hình PLARS không hợp lệ)")
        expect(card("j-unreadable")).to_have_text("Lập lịch: cố định (không đọc được cấu hình PLARS)")
        expect(card("j-plain")).to_have_text("Lập lịch: cố định")
        # An unknown code is never echoed: it adds nothing to the label.
        expect(card("j-weird")).to_have_text("Lập lịch: cố định")
        self.assertEqual(self.page.locator("img[src=\"x\"]").count(), 0)
        # A note only explains a fixed schedule.
        expect(card("j-plars")).to_have_text("Lập lịch: PLARS")


if __name__ == "__main__":
    unittest.main()
