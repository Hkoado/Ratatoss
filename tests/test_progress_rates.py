"""U04: observed speed and ETA per recipient, with a controlled clock."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ratatoss.agent import NodeAgent
from ratatoss.progress_rates import RateTracker
from ratatoss.store import NodeStore

TOTAL = 1000


class TrackerTests(unittest.TestCase):
    def test_rate_eta_and_unknown_cases(self):
        t = RateTracker()
        k = ("j", "d")
        self.assertEqual(t.observe(k, 0, TOTAL, 0.0), {"speed_bps": None, "eta_seconds": None})
        self.assertEqual(t.observe(k, 100, TOTAL, 2.0), {"speed_bps": 50.0, "eta_seconds": 18.0})
        self.assertEqual(t.observe(k, 100, TOTAL, 2.0)["speed_bps"], 50.0)  # same tick
        self.assertEqual(t.observe(k, 500, TOTAL, 10.0)["speed_bps"], 50.0)

    def test_offline_resets_history(self):
        t = RateTracker()
        k = ("j", "d")
        t.observe(k, 0, TOTAL, 0.0)
        t.observe(k, 100, TOTAL, 1.0)
        self.assertIsNone(t.observe(k, 100, TOTAL, 2.0, live=False)["speed_bps"])
        self.assertIsNone(t.observe(k, 100, TOTAL, 100.0)["speed_bps"])  # no gap average
        self.assertEqual(t.observe(k, 200, TOTAL, 101.0)["speed_bps"], 100.0)

    def test_stale_decrease_complete_restart(self):
        t = RateTracker()
        k = ("j", "d")
        t.observe(k, 0, TOTAL, 0.0)
        t.observe(k, 100, TOTAL, 1.0)
        self.assertIsNone(t.observe(k, 100, TOTAL, 40.0)["eta_seconds"])  # stalled
        t.observe(k, 400, TOTAL, 41.0)
        self.assertIsNone(t.observe(k, 50, TOTAL, 42.0)["speed_bps"])  # decrease
        self.assertEqual(t.observe(k, TOTAL, TOTAL, 43.0), {"speed_bps": None, "eta_seconds": 0.0})
        t.observe(k, 10, TOTAL, 50.0)
        self.assertIsNone(t.observe(k, 20, TOTAL, 1.0)["speed_bps"])  # clock restart

    def test_keys_are_independent(self):
        t = RateTracker()
        t.observe(("j", "a"), 0, TOTAL, 0.0)
        t.observe(("j", "b"), 0, TOTAL, 0.0)
        self.assertEqual(t.observe(("j", "a"), 100, TOTAL, 1.0)["speed_bps"], 100.0)
        self.assertEqual(t.observe(("j", "b"), 10, TOTAL, 1.0)["speed_bps"], 10.0)

    def test_explicit_completion_controls_eta_after_all_bytes_arrive(self):
        tracker = RateTracker()
        key = ("j", "d")
        self.assertEqual(tracker.observe(key, TOTAL, TOTAL, 1.0, complete=False),
                         {"speed_bps": None, "eta_seconds": None})
        self.assertEqual(tracker.observe(key, TOTAL, TOTAL, 2.0, complete=True),
                         {"speed_bps": None, "eta_seconds": 0.0})
        self.assertEqual(tracker.observe(key, TOTAL, TOTAL, 3.0),
                         {"speed_bps": None, "eta_seconds": 0.0})


MIB = 1024 ** 2
BATCH = 64 * MIB


class StepRateTests(unittest.TestCase):
    """verified_bytes grows one whole batch at a time (round 2, reviewer MAJOR)."""

    def run_steps(self, step_s, seconds, total=20 * BATCH, poll=1.0, tracker=None, t0=0.0, key=("j", "d")):
        t = tracker or RateTracker()
        out = []
        n = 0
        while n * poll <= seconds:
            now = t0 + n * poll
            verified = int((n * poll) // step_s) * BATCH  # change at multiples of step_s
            out.append((now, verified, t.observe(key, verified, total, now)))
            n += 1
        return t, out

    def test_slow_steps_report_true_rate_and_eta_between_steps(self):
        total = 20 * BATCH
        _, out = self.run_steps(32.0, 200)  # 2 MiB/s, step longer than the 10 s window
        for now, verified, res in out:
            if now < 64:  # needs two change points (baseline + 1 step is allowed from t=32)
                continue
            self.assertIsNotNone(res["speed_bps"], now)
            self.assertAlmostEqual(res["speed_bps"], 2 * MIB, delta=0.1 * 2 * MIB, msg=now)
            last_change = (now // 32) * 32
            expected = (total - verified) / (2 * MIB) - (now - last_change)
            self.assertAlmostEqual(res["eta_seconds"], expected, delta=0.1 * expected + 1, msg=now)
        known = sum(1 for n, _, r in out if n >= 32 and r["speed_bps"] is not None)
        self.assertEqual(known, sum(1 for n, _, _ in out if n >= 32))

    def test_steps_faster_than_window_still_correct(self):
        _, out = self.run_steps(2.0, 60, total=200 * BATCH)  # 32 MiB/s
        for now, _, res in out:
            if now >= 4:
                self.assertAlmostEqual(res["speed_bps"], 32 * MIB, delta=0.1 * 32 * MIB, msg=now)

    def test_eta_never_reaches_zero_before_full_verification(self):
        tracker = RateTracker()
        key = ("j", "d")
        total = 300 * MIB
        tracker.observe(key, 0, total, 0.0)
        tracker.observe(key, BATCH, total, 10.0)
        self.assertGreater(tracker.observe(key, 2 * BATCH, total, 12.0)["eta_seconds"], 0.0)
        for now in range(13, 41):
            with self.subTest(now=now):
                self.assertNotEqual(tracker.observe(key, 2 * BATCH, total, now)["eta_seconds"], 0.0)
        self.assertEqual(tracker.observe(key, total, total, 41.0)["eta_seconds"], 0.0)

    def test_expired_countdown_drops_speed_and_eta_for_incomplete_transfer(self):
        tracker = RateTracker()
        key = ("j", "d")
        tracker.observe(key, 0, 150, 0.0)
        self.assertEqual(tracker.observe(key, 100, 150, 2.0),
                         {"speed_bps": 50.0, "eta_seconds": 1.0})
        self.assertEqual(tracker.observe(key, 100, 150, 3.0),
                         {"speed_bps": None, "eta_seconds": None})

    def test_short_batch_cadence_invalidates_stale_estimate_before_a_long_eta(self):
        tracker, out = self.run_steps(2.0, 4)
        self.assertEqual(out[-1][2]["speed_bps"], BATCH / 2)
        key = ("j", "d")
        self.assertEqual(tracker.observe(key, 2 * BATCH, 20 * BATCH, 9.0)["speed_bps"], BATCH / 2)
        self.assertEqual(tracker.observe(key, 2 * BATCH, 20 * BATCH, 15.0),
                         {"speed_bps": None, "eta_seconds": None})

    def test_rate_smooths_alternating_batch_intervals_without_poll_jitter(self):
        tracker = RateTracker()
        key = ("j", "d")
        total = 20 * BATCH
        tracker.observe(key, 0, total, 0.0)
        tracker.observe(key, BATCH, total, 10.0)
        expected = 2 * BATCH / 12.0
        for now, verified in ((12.0, 2 * BATCH), (17.0, 2 * BATCH), (22.0, 3 * BATCH), (24.0, 4 * BATCH)):
            with self.subTest(now=now):
                self.assertEqual(tracker.observe(key, verified, total, now)["speed_bps"], expected)

    def test_long_stall_becomes_unknown_then_recovers(self):
        t, out = self.run_steps(32.0, 70)
        self.assertIsNotNone(out[-1][2]["speed_bps"])
        last_change, verified = 64.0, 2 * BATCH
        self.assertIsNone(t.observe(("j", "d"), verified, 20 * BATCH, last_change + 100.0)["speed_bps"])
        self.assertIsNone(t.observe(("j", "d"), verified, 20 * BATCH, last_change + 100.0)["eta_seconds"])
        resumed = t.observe(("j", "d"), verified + BATCH, 20 * BATCH, last_change + 132.0)
        self.assertIsNotNone(resumed["speed_bps"])

    def test_reconnect_and_restart_reset_then_measure_again(self):
        t, _ = self.run_steps(32.0, 100)
        key = ("j", "d")
        self.assertIsNone(t.observe(key, 3 * BATCH, 20 * BATCH, 101.0, live=False)["speed_bps"])
        self.assertIsNone(t.observe(key, 3 * BATCH, 20 * BATCH, 102.0)["speed_bps"])  # fresh baseline only
        self.assertIsNone(t.observe(key, 3 * BATCH, 20 * BATCH, 120.0)["speed_bps"])
        res = t.observe(key, 4 * BATCH, 20 * BATCH, 134.0)
        self.assertAlmostEqual(res["speed_bps"], BATCH / 32.0, delta=0.2 * MIB)
        self.assertIsNone(t.observe(key, 5 * BATCH, 20 * BATCH, 5.0)["speed_bps"])  # clock went back

    def test_holds_last_measured_rate_between_steps_not_poll_deltas(self):
        t = RateTracker()
        key = ("j", "d")
        t.observe(key, 0, 1000, 0.0)
        t.observe(key, 100, 1000, 20.0)
        res = t.observe(key, 100, 1000, 35.0)  # 15 s without change, window is 10 s
        self.assertEqual(res["speed_bps"], 5.0)
        self.assertEqual(res["eta_seconds"], 900 / 5.0 - 15.0)


class LiveViewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = [0.0]
        store = NodeStore(Path(tmp.name).resolve())
        self.addCleanup(store.close)
        self.agent = NodeAgent(store, None, adapters=lambda _l: None, budgets={}, max_source_bytes=10**9,
                               clock=lambda: self.now[0], load_saved_credentials=False)
        self.agent.online = True
        self.manifest = SimpleNamespace(size=TOTAL, name="f.bin", batches=[1])

    def job(self, role, **extra):
        return {"job_id": "J", "role": role, "manifest": self.manifest, "closed": False, "inventory": (),
                "delivery_state": "PLANNED", "delivery_path": None, "consent": "ACCEPT",
                "allow_forward": False, "verified_bytes": 0, "offer_id": "O", **extra}

    def source_view(self, a, b, **kw):
        base = {"state": "ACCEPTED", "connection": "ONLINE"}
        targets = [dict(base, device_id="A", display_name="A", verified_bytes=a),
                   dict(base, device_id="B", display_name="B", verified_bytes=b, **kw)]
        self.agent.statuses["J"] = {"state": "OPEN", "scheduler": "plars", "targets": targets}
        return self.agent._job_view(self.job("SOURCE"))

    def test_source_per_target_rates_without_leak(self):
        self.source_view(0, 0)
        self.now[0] = 2.0
        view = self.source_view(100, 400)
        by = {t["device_id"]: t["progress"] for t in view["targets"]}
        self.assertEqual((by["A"]["speed_bps"], by["A"]["eta_seconds"]), (50.0, 18.0))
        self.assertEqual((by["B"]["speed_bps"], by["B"]["eta_seconds"]), (200.0, 3.0))
        self.assertEqual(view["scheduler"], "plars")
        self.assertEqual(view["progress"]["verified_bytes"], 100)
        self.assertEqual(view["progress"]["speed_bps"], 50.0)

    def test_offline_peer_and_controller(self):
        self.source_view(0, 0)
        self.now[0] = 1.0
        view = self.source_view(100, 100, connection="OFFLINE")
        b = next(t for t in view["targets"] if t["device_id"] == "B")["progress"]
        self.assertIsNone(b["speed_bps"])
        self.assertIsNone(b["eta_seconds"])
        self.agent.online = False
        self.now[0] = 2.0
        view = self.source_view(200, 200)
        self.assertTrue(all(t["progress"]["speed_bps"] is None for t in view["targets"]))
        self.assertIsNone(view["progress"]["speed_bps"])

    def test_scheduler_unknown_and_receiver_solo(self):
        self.agent.statuses["J"] = {"state": "OPEN", "target": {}}
        job = self.job("TARGET")
        view = self.agent._job_view(job)
        self.assertIsNone(view["scheduler"])
        self.assertIsNone(view["progress"]["speed_bps"])
        self.now[0] = 4.0
        job["verified_bytes"] = 200
        view = self.agent._job_view(job)
        self.assertEqual(view["progress"]["speed_bps"], 50.0)
        self.assertEqual(view["progress"]["eta_seconds"], 16.0)

    def test_complete_target(self):
        self.source_view(0, 0)
        self.now[0] = 1.0
        view = self.source_view(100, TOTAL, receipt={"x": 1})
        b = next(t for t in view["targets"] if t["device_id"] == "B")["progress"]
        self.assertEqual((b["speed_bps"], b["eta_seconds"]), (None, 0.0))

    def test_source_waits_for_receipt_after_all_batches_are_verified(self):
        view = self.source_view(TOTAL, TOTAL, receipt={"x": 1})
        by_id = {target["device_id"]: target["progress"] for target in view["targets"]}
        self.assertEqual(by_id["A"]["receipt"], "pending")
        self.assertEqual(by_id["B"]["eta_seconds"], 0.0)
        self.assertIsNone(by_id["A"]["eta_seconds"])
        self.assertIsNone(view["progress"]["eta_seconds"])

    def test_receiver_waits_for_publication_after_all_batches_are_verified(self):
        self.agent.job_errors["J"] = "NO_SPACE"
        job = self.job("TARGET", inventory=(0,), verified_bytes=TOTAL)
        view = self.agent._job_view(job)
        self.assertTrue(view["can_retry_delivery"])
        self.assertEqual(view["progress"]["receipt"], "pending")
        self.assertFalse(view["progress"]["file_verified"])
        self.assertIsNone(view["progress"]["eta_seconds"])

        job["delivery_state"] = "PUBLISHED"
        published = self.agent._job_view(job)["progress"]
        self.assertTrue(published["file_verified"])
        self.assertEqual(published["receipt"], "pending")
        self.assertEqual(published["eta_seconds"], 0.0)

    def test_status_data_not_mutated(self):
        self.source_view(0, 0)
        self.now[0] = 1.0
        self.source_view(100, 100)
        for target in self.agent.statuses["J"]["targets"]:
            self.assertNotIn("speed_bps", target)


if __name__ == "__main__":
    unittest.main()
