"""#181: each Tailcat session leaves one record with its milestones in node.log."""

import asyncio
import hashlib
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from ratatoss.agent import failure_code
from ratatoss._croc_process import JobCleanup
from ratatoss.transport import (
    SESSION_MILESTONES, Batch, CrocAdapter, CrocError, RelayProfile, _PayloadProgress,
)

PREFIX = b"[debug]\t2026-12-24 22:17:46 croc.go:2926: "
RENDEZVOUS = PREFIX + b"startup milestone relay-control-ready elapsed=120ms"
PAIRED = PREFIX + b"startup milestone peer-pake-complete elapsed=900ms"
PROBE = PREFIX + b"Tailcat bootstrap region prepared"
DIRECT = PREFIX + b"Tailcat transport: path=direct"
STREAM = PREFIX + b"startup milestone transport-ready elapsed=1.4s"
FIRST_BYTE = PREFIX + b"startup milestone first-decrypted-data-byte elapsed=1.5s"
FIRST_ACK = b"Ratatoss RX batch: name=batch-" + b"0" * 32 + b".bin kind=wan elapsed_ns=1 direct_only=true derp_data_bytes=0"
SUMMARY = (PREFIX + b"Tailcat transport summary: path=direct streams=8 setup=2s sent=0 received=20 "
           b"derp_data_bytes=0 relay_blocked_packets=14 direct_only=true")


def trace_of(frames, start=100.0):
    """Feed (offset_seconds, frame) pairs and return the parser's trace."""
    output = _PayloadProgress(observe_progress=False, observe_tailcat=True, started=start)
    for offset, frame in frames:
        output.feed(frame, start + offset)
    return output.trace


def fields(record):
    return dict(re.findall(r"(\w+)=(\S+)", record.split(": ", 1)[1]))


class SessionTraceTests(unittest.TestCase):
    def test_each_failed_step_is_named(self):
        cases = (
            ([], "unknown"),
            ([(0.1, RENDEZVOUS)], "paired"),
            ([(0.1, RENDEZVOUS), (0.9, PAIRED)], "probe"),
            ([(0.1, RENDEZVOUS), (0.9, PAIRED), (1.0, PREFIX + b"Tailcat preparation failed: no DERP region")],
             "probe"),
            ([(0.1, RENDEZVOUS), (0.9, PAIRED), (1.0, PROBE),
              (11.0, PREFIX + b"Tailcat peer connection failed: dial Tailcat streams: context deadline exceeded")],
             "direct"),
            ([(0.1, RENDEZVOUS), (0.9, PAIRED), (1.0, PROBE), (2.0, DIRECT),
              (3.0, PREFIX + b"Tailcat transport selection failed: context canceled")], "stream"),
            ([(0.1, RENDEZVOUS), (0.9, PAIRED), (1.0, PROBE), (2.0, DIRECT), (2.5, STREAM)], "first_byte"),
            ([(0.1, RENDEZVOUS), (0.9, PAIRED), (1.0, PROBE), (2.0, DIRECT), (2.5, STREAM), (2.6, FIRST_BYTE)],
             "first_ack"),
        )
        for frames, stage in cases:
            with self.subTest(stage=stage, steps=len(frames)):
                trace = trace_of(frames)
                record = fields(trace.record("RX", "05ce29da", "DIRECT_PATH_UNAVAILABLE", 15_000))
                self.assertEqual(record["stage"], stage)

    def test_record_lists_every_milestone_with_its_offset(self):
        trace = trace_of([(0.12, RENDEZVOUS), (0.9, PAIRED), (1.0, PROBE), (11.0,
                          PREFIX + b"Tailcat peer connection failed: dial Tailcat streams: context deadline exceeded")])
        record = trace.record("TX", "05ce29da", "DIRECT_PATH_UNAVAILABLE", 15_020)
        self.assertTrue(record.startswith("direct session 05ce29da TX: outcome=DIRECT_PATH_UNAVAILABLE"))
        values = fields(record)
        self.assertEqual([name for name in values if name in SESSION_MILESTONES], list(SESSION_MILESTONES))
        self.assertEqual((values["rendezvous"], values["paired"], values["probe"], values["direct"]),
                         ("+120", "+900", "+1000", "failed+11000"))
        self.assertEqual((values["stream"], values["first_byte"], values["first_ack"], values["end"]),
                         ("unknown", "unknown", "unknown", "+15020"))
        self.assertEqual((values["family"], values["probe_ms"], values["lost_after_ms"]),
                         ("unknown", "10000", "unknown"))

    def test_probe_time_is_kept_apart_from_the_loss_grace(self):
        trace = trace_of([(1.0, PROBE), (3.0, DIRECT), (2.5, STREAM),
                          (20.0, PREFIX + b"Tailcat transport: direct path lost")])
        values = fields(trace.record("RX", "05ce29da", "DIRECT_PATH_LOST", 21_000))
        self.assertEqual((values["probe_ms"], values["lost_after_ms"]), ("2000", "17000"))
        self.assertEqual(values["loss_source"], "croc")

    def test_family_and_relay_counters_when_croc_reports_them(self):
        output = _PayloadProgress(observe_progress=False, observe_tailcat=True, started=0)
        output.feed(PREFIX + b"Tailcat transport: path=direct family=v6", 1)
        output.feed(SUMMARY, 2)
        output.trace.counters(output.tailcat)
        values = fields(output.trace.record("RX", "05ce29da", "OK", 3000))
        self.assertEqual((values["family"], values["relay_blocked_packets"], values["derp_data_bytes"],
                          values["stage"]), ("v6", "14", "0", "end"))

    def test_path_setup_counts_keep_the_last_report(self):
        counts = (b"meow_tx=%d meow_rx=0 meowed_rx=1 adv_tx=3 adv_rx=0 ep_lan4=1 ep_wan4=1 ep_v6=0 "
                  b"ping_tx=0 ping_rx=0 pong_tx=0 pong_rx=0 map_tx=2 map_ok=1")
        trace = trace_of([(6.0, PREFIX + b"Tailcat path setup: " + counts % 1),
                          (11.0, PREFIX + b"Tailcat path setup: " + counts % 4)])
        values = fields(trace.record("RX", "05ce29da", "DIRECT_PATH_UNAVAILABLE", 11_000))
        self.assertEqual((values["meow_tx"], values["meowed_rx"], values["adv_rx"], values["ep_lan4"], values["map_ok"]),
                         ("4", "1", "0", "1", "1"))
        self.assertNotIn("path_setup", values)

    def test_missing_or_malformed_path_setup_stays_unknown(self):
        trace = trace_of([(6.0, PREFIX + b"Tailcat path setup: meow_tx=192.0.2.1:41641")])
        record = trace.record("RX", "05ce29da", "DIRECT_PATH_UNAVAILABLE", 11_000)
        self.assertEqual(fields(record)["path_setup"], "unknown")
        self.assertNotIn("192.0.2.1", record)

    def test_old_peer_and_unknown_lines_stay_unknown(self):
        trace = trace_of([(0.5, b"Sending 'batch.bin' (20 B)"), (1.0, b"Tailcat transport: path=sideways"),
                          (2.0, b"startup milestone some-future-step elapsed=1s")])
        values = fields(trace.record("TX", "05ce29da", "TRANSPORT_TIMEOUT", 30_000))
        self.assertEqual(values["stage"], "unknown")
        self.assertEqual(values["family"], "unknown")
        self.assertTrue(all(values[name] == "unknown" for name in SESSION_MILESTONES[:-1]))

    def test_record_never_contains_addresses_codes_tokens_or_file_names(self):
        secrets = (b"7341-extra-public-secret", b"203.0.113.7:9009", b"[2001:db8::7]:41641", b"tok_abc123",
                   b"holiday-photos.mp4")
        noisy = [
            (0.1, RENDEZVOUS + b" relay=203.0.113.7:9009 code=7341-extra-public-secret"),
            (0.9, PAIRED + b" token=tok_abc123"),
            (1.0, PROBE + b" endpoint=[2001:db8::7]:41641"),
            (2.0, DIRECT + b" peer=[2001:db8::7]:41641 file=holiday-photos.mp4"),
            (11.0, PREFIX + b"Tailcat peer connection failed: dial 203.0.113.7:41641 code 7341-extra-public-secret"),
        ]
        record = trace_of(noisy).record("RX", "05ce29da", "DIRECT_PATH_UNAVAILABLE", 12_000).encode()
        for secret in secrets:
            self.assertNotIn(secret, record)
        self.assertIsNone(re.search(rb"\d+\.\d+\.\d+\.\d+|[0-9a-f]{1,4}::", record))


class FakeChild:
    pid = 123

    def __init__(self, exit_code):
        self.exit_code = exit_code

    def poll(self):
        return self.exit_code

    def stop(self):
        return JobCleanup(int(self.exit_code is None), 0, 1, self.exit_code or 0)


class SessionLogTests(unittest.IsolatedAsyncioTestCase):
    payload = b"synthetic test batch"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.attempts = self.root / "attempts"
        self.attempts.mkdir()
        self.destination = self.root / "verified.bin"
        self.batch = Batch(uuid4(), len(self.payload), hashlib.sha256(self.payload).hexdigest())

    async def run_direct(self, output, exit_code, *, deliver):
        profile = RelayProfile("1.getcroc.com:9009", None, 1_000_000, 0, 0, 0, transport="derp", direct_only=True)

        def child(argv, *, cwd, env, stdout, stderr):
            if deliver:
                (cwd / self.batch.filename).write_bytes(self.payload)
            stdout.write(output)
            return FakeChild(exit_code)

        with patch.object(CrocAdapter, "_verify_binary", autospec=True):
            adapter = CrocAdapter(self.root / "croc", self.attempts, profile)
        with patch("ratatoss.transport.start_croc_child", side_effect=child):
            return await adapter.receive(self.destination, "test-session-code", batch=self.batch,
                                         timeout=2, lease_deadline=time.monotonic() + 2)

    async def test_failed_session_logs_its_record_and_keeps_the_controller_code(self):
        output = b"\n".join((RENDEZVOUS, PAIRED, PROBE, PREFIX + b"Tailcat peer connection failed: "
                             b"dial Tailcat streams: context deadline exceeded")) + b"\n"
        with self.assertLogs("ratatoss.transport", "WARNING") as logged, \
                self.assertRaisesRegex(CrocError, "^DIRECT_PATH_UNAVAILABLE$") as caught:
            await self.run_direct(output, 1, deliver=False)
        self.assertEqual(failure_code(caught.exception), "DIRECT_PATH_UNAVAILABLE")
        record, = logged.output
        self.assertIn(f"direct session {self.batch.attempt_id.hex[:8]} RX: outcome=DIRECT_PATH_UNAVAILABLE "
                      f"stage=direct family=unknown", record)
        self.assertNotIn("test-session-code", record)
        self.assertNotIn(self.batch.filename, record)

    async def test_a_withdrawn_session_still_logs_its_record(self):
        with self.assertLogs("ratatoss.transport", "WARNING") as logged:
            running = asyncio.create_task(self.run_direct(RENDEZVOUS + b"\n" + PAIRED + b"\n", None, deliver=False))
            await asyncio.sleep(0.2)
            running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await running
        record, = logged.output
        self.assertIn("RX: outcome=CANCELLED stage=probe", record)
        self.assertNotIn("test-session-code", record)

    async def test_lost_path_keeps_the_controller_code(self):
        output = b"\n".join((PROBE, DIRECT, STREAM, PREFIX + b"Tailcat transport: direct path lost")) + b"\n"
        with self.assertLogs("ratatoss.transport", "WARNING") as logged, \
                self.assertRaisesRegex(CrocError, "^DIRECT_PATH_LOST$") as caught:
            await self.run_direct(output, 1, deliver=False)
        self.assertEqual(failure_code(caught.exception), "DIRECT_PATH_UNAVAILABLE")
        self.assertIn("outcome=DIRECT_PATH_LOST", logged.output[0])

    async def test_rendezvous_failure_names_the_first_step(self):
        output = PREFIX + b"could not connect to 1.getcroc.com:9009: dial tcp 203.0.113.7:9009: i/o timeout\n"
        with self.assertLogs("ratatoss.transport", "WARNING") as logged, \
                self.assertRaisesRegex(CrocError, "^CROC_RENDEZVOUS_UNREACHABLE$") as caught:
            await self.run_direct(output, 1, deliver=False)
        self.assertEqual(failure_code(caught.exception), "TRANSPORT_TIMEOUT")
        values = fields(logged.output[0].split(":", 2)[2])
        self.assertEqual((values["stage"], values["rendezvous"][:7]), ("rendezvous", "failed+"))

    async def test_successful_session_logs_an_info_record(self):
        output = b"\n".join((RENDEZVOUS, PAIRED, PROBE, DIRECT, STREAM, FIRST_BYTE, SUMMARY)) + b"\n"
        with self.assertLogs("ratatoss.transport", "INFO") as logged:
            await self.run_direct(output, 0, deliver=True)
        record, = logged.output
        self.assertTrue(record.startswith("INFO:ratatoss.transport:direct session"))
        values = fields(record.split(":", 2)[2])
        self.assertEqual((values["outcome"], values["stage"], values["relay_blocked_packets"]), ("OK", "end", "14"))

    async def test_a_failing_record_does_not_change_the_transfer_outcome(self):
        output = b"\n".join((RENDEZVOUS, PAIRED, PROBE, DIRECT, STREAM, FIRST_BYTE, SUMMARY)) + b"\n"
        with patch.object(CrocAdapter, "_log_session", side_effect=ValueError("boom")), \
                self.assertLogs("ratatoss.transport", "WARNING") as logged:
            await self.run_direct(output, 0, deliver=True)
        self.assertEqual(self.destination.read_bytes(), self.payload)
        self.assertEqual(logged.output, ["WARNING:ratatoss.transport:direct session record skipped"])

    async def test_relay_transport_sessions_are_not_logged(self):
        profile = RelayProfile("127.0.0.1:19009", "relay-test-password", 1_000_000, 0, 0, 0)

        def child(argv, *, cwd, env, stdout, stderr):
            (cwd / self.batch.filename).write_bytes(self.payload)
            return FakeChild(0)

        with patch.object(CrocAdapter, "_verify_binary", autospec=True):
            adapter = CrocAdapter(self.root / "croc", self.attempts, profile)
        with patch("ratatoss.transport.start_croc_child", side_effect=child), \
                self.assertNoLogs("ratatoss.transport"):
            await adapter.receive(self.destination, "test-session-code", batch=self.batch,
                                  timeout=2, lease_deadline=time.monotonic() + 2)


if __name__ == "__main__":
    unittest.main()
