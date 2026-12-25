import asyncio
import hashlib
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from ratatoss._croc_process import JobCleanup, PosixChild, WindowsChild
from ratatoss.transport import (
    DARWIN_ARM64_SHA256, DIRECT_ONLY_DARWIN_ARM64_SHA256, WINDOWS_X64_SHA256,
    Batch, CrocAdapter, CrocError, RelayProfile, _PayloadProgress,
)


class CrocStartupTests(unittest.TestCase):
    def test_first_complete_transport_ready_milestone_records_setup_duration(self):
        output = _PayloadProgress(observe_tailcat=True)
        output.feed(b"startup milestone recipient-ready elapsed=1ms", 0)
        output.feed(b"startup milestone transport-ready elapsed=1.2ms", 0, complete=False)
        output.feed(b"startup milestone transport-ready elapsed=8.5bogus", 0)
        self.assertIsNone(output.setup_ms)
        output.feed(b"startup milestone transport-ready elapsed=1m8.521ms", 0)
        output.feed(b"startup milestone transport-ready elapsed=12s", 0)
        self.assertEqual(output.setup_ms, 60_009)


class FakeChild:
    pid = 123

    def __init__(self, exit_code):
        self.exit_code = exit_code
        self.stopped = False

    def poll(self):
        return self.exit_code

    def stop(self):
        self.stopped = True
        return JobCleanup(int(self.exit_code is None), 0, 1, self.exit_code or 0)


class CrocAdapterTests(unittest.IsolatedAsyncioTestCase):
    payload = b"synthetic test batch"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.binary = self.root / "croc.exe"
        self.profile = RelayProfile("127.0.0.1:19009", "relay-test-password", 1_000_000, 0, 0, 0)
        self.attempts = self.root / "attempts"
        self.attempts.mkdir()
        self.destination = self.root / "verified.bin"
        self.batch = self.new_batch()

    def new_batch(self):
        return Batch(uuid4(), len(self.payload), hashlib.sha256(self.payload).hexdigest())

    def adapter(self):
        with patch.object(CrocAdapter, "_verify_binary", autospec=True):
            return CrocAdapter(self.binary, self.attempts, self.profile)

    async def receive(self, adapter, batch=None, timeout=2, lease=None):
        return await adapter.receive(
            self.destination, "test-session-code", batch=batch or self.batch,
            timeout=timeout, lease_deadline=time.monotonic() + 2 if lease is None else lease,
        )

    def test_tailcat_profile_selects_transport_for_small_batches(self):
        legacy = self.adapter()
        self.assertEqual(
            legacy.argv("tx", self.batch)[-5:],
            ["send", "--no-local", "--transport", "relay", self.batch.filename],
        )
        self.profile = replace(
            self.profile, endpoint="1.getcroc.com:9009", password=None,
            transport="derp", no_compress=True,
        )
        adapter = self.adapter()
        tx = adapter.argv("tx", self.batch)
        self.assertEqual(tx[-5:], ["send", "--no-local", "--transport", "derp", self.batch.filename])
        self.assertIn("--no-compress", tx)
        self.assertNotIn("--throttleUpload", tx)
        rx = adapter.argv("rx", self.batch)
        self.assertEqual(rx[-3:], ["--relay", self.profile.endpoint, "--yes"])
        self.assertNotIn("--transport", rx)
        self.profile = replace(self.profile, transport="auto")
        self.assertEqual(self.adapter().argv("tx", self.batch)[-2], "auto")

    def test_tailcat_profile_validates_operator_endpoint_and_transport(self):
        for endpoint in ("http://host:9009", "host:65536", "-bad.test:9009", "999.0.0.1:9009"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                replace(self.profile, transport="derp", endpoint=endpoint)
        with self.assertRaises(ValueError):
            replace(self.profile, transport="unknown")
        with self.assertRaises(ValueError):
            replace(self.profile, password=None)

    async def test_tailcat_summary_from_stdout_preserves_only_structured_fields(self):
        self.profile = replace(self.profile, endpoint="1.getcroc.com:9009", password=None, transport="derp")

        def receive_with_output(argv, *, cwd, env, stdout, stderr):
            self.assertIs(stdout, stderr)
            self.assertNotIn("CROC_PASS", env)
            self.assertEqual(env["CROC_SECRET"], "test-session-code")
            (cwd / self.batch.filename).write_bytes(self.payload)
            stdout.write(
                b"connect to [2001:db8::1]:9009 for test-session-code\r\n"
                b"Tailcat transport summary: path=direct streams=8 setup=5ms sent=0 received=1234\n"
                b"Ratatoss RX measurement: kind=lan elapsed_ns=2000000000\n"
            )
            return FakeChild(0)

        with patch("ratatoss.transport.start_croc_child", side_effect=receive_with_output):
            adapter = self.adapter()
            adapter.measure_route = True
            result = await self.receive(adapter)
        summary = result.tailcat_summary
        self.assertEqual((result.route_sample.kind, result.route_sample.elapsed_ns), ("lan", 2_000_000_000))
        self.assertEqual((summary.path, summary.streams, summary.sent, summary.received), ("direct", 8, 0, 1234))
        self.assertNotIn("test-session-code", repr(result))
        self.assertNotIn("2001:db8", repr(result))
        self.assertEqual(self.destination.read_bytes(), self.payload)

    def test_paired_public_relay_accepts_a_hostname_and_default_password(self):
        profile = replace(self.profile, endpoint="1.getcroc.com:9009", password=None, public_relay=True)
        self.assertEqual(profile.transport, "relay")
        with self.assertRaises(ValueError):
            replace(profile, endpoint="https://1.getcroc.com:9009")

    async def test_rendezvous_diagnosis_requires_network_failure_at_the_configured_endpoint(self):
        for endpoint, detail, expected in (
            ("127.0.0.1:9009", "dial tcp 127.0.0.1:9009: connection refused",
             "CROC_RENDEZVOUS_UNREACHABLE"),
            ("127.0.0.1:9009", "relay authentication failed", "CROC_EXIT_NONZERO"),
            ("127.0.0.1:9008", "dial tcp 127.0.0.1:9008: connection refused", "CROC_EXIT_NONZERO"),
        ):
            with self.subTest(endpoint=endpoint, detail=detail):
                def rejected(argv, *, cwd, env, stdout, stderr):
                    stderr.write(f"could not connect to {endpoint}: {detail}\n".encode("ascii"))
                    return FakeChild(1)

                self.profile = replace(self.profile, endpoint="127.0.0.1:9009")
                with patch("ratatoss.transport.start_croc_child", side_effect=rejected):
                    with self.assertRaisesRegex(CrocError, f"^{expected}$"):
                        await self.receive(self.adapter(), self.new_batch())

    def direct_profile(self):
        return replace(self.profile, endpoint="1.getcroc.com:9009", password=None, transport="derp",
                       direct_only=True)

    def test_direct_only_profile_needs_tailcat_and_passes_the_flag_to_both_peers(self):
        with self.assertRaises(ValueError):
            replace(self.profile, direct_only=True)
        with self.assertRaises(ValueError):
            replace(self.profile, transport="auto", direct_only=True)
        self.profile = self.direct_profile()
        adapter = self.adapter()
        tx, rx = adapter.argv("tx", self.batch), adapter.argv("rx", self.batch)
        for argv in (tx, rx):
            self.assertLess(argv.index("--direct-only"), argv.index("--relay"))
        self.assertEqual(tx[-5:], ["send", "--no-local", "--transport", "derp", self.batch.filename])
        self.assertEqual(rx[-1], "--yes")

    @patch("ratatoss.transport.sys.platform", "win32")
    def test_direct_only_profile_pins_the_patched_windows_build(self):
        self.profile = self.direct_profile()
        adapter = self.adapter()
        with patch("ratatoss.transport.DIRECT_ONLY_WINDOWS_X64_SHA256", ""):
            with self.assertRaisesRegex(CrocError, "^CROC_DIRECT_ONLY_NOT_PINNED$"):
                adapter._expected_binary()
        with patch("ratatoss.transport.DIRECT_ONLY_WINDOWS_X64_SHA256", "a" * 64):
            self.assertEqual(adapter._expected_binary(),
                             ("a" * 64, "11.6.5-ratatoss.direct.5", ("--direct-only",)))
        self.profile = replace(self.profile, direct_only=False)
        self.assertEqual(self.adapter()._expected_binary(), (WINDOWS_X64_SHA256, "11.6.5", ()))

    @patch("ratatoss.transport.sys.platform", "darwin")
    @patch("ratatoss.transport.platform.machine", return_value="arm64")
    def test_macos_pins_both_croc_builds(self, _machine):
        self.profile = self.direct_profile()
        self.assertEqual(self.adapter()._expected_binary(),
                         (DIRECT_ONLY_DARWIN_ARM64_SHA256, "11.6.5-ratatoss.direct.5", ("--direct-only",)))
        self.profile = replace(self.profile, direct_only=False)
        self.assertEqual(self.adapter()._expected_binary(), (DARWIN_ARM64_SHA256, "11.6.5", ()))

    @unittest.skipUnless(os.name == "posix", "POSIX Croc supervisor")
    def test_posix_supervisor_stops_and_reaps_the_process(self):
        child = PosixChild([sys.executable, "-c", "import time; time.sleep(60)"],
                          cwd=self.root, env={})
        cleanup = child.stop()
        self.assertEqual((cleanup.active_before_stop, cleanup.active_after_stop), (1, 0))
        self.assertEqual(child.poll(), cleanup.exit_code)

    async def run_direct(self, output, exit_code=0, *, deliver=True):
        self.profile = self.direct_profile()

        def child(argv, *, cwd, env, stdout, stderr):
            if deliver:
                (cwd / self.batch.filename).write_bytes(self.payload)
            stdout.write(output)
            return FakeChild(exit_code)

        with patch("ratatoss.transport.start_croc_child", side_effect=child):
            return await self.receive(self.adapter())

    async def test_direct_only_run_reports_zero_relay_bytes(self):
        result = await self.run_direct(
            b"Tailcat transport: path=direct\n"
            b"Tailcat transport summary: path=direct streams=8 setup=2s sent=0 received=20 "
            b"derp_data_bytes=0 relay_blocked_packets=14 direct_only=true\n"
        )
        summary = result.tailcat_summary
        self.assertEqual((summary.path, summary.derp_data_bytes, summary.relay_blocked_packets,
                          summary.direct_only), ("direct", 0, 14, True))
        self.assertEqual(self.destination.read_bytes(), self.payload)

    async def test_direct_only_rejects_relay_bytes_and_keeps_the_file_unpublished(self):
        for output in (
            b"Tailcat transport summary: path=direct streams=8 setup=2s sent=0 received=20 "
            b"derp_data_bytes=148 relay_blocked_packets=0 direct_only=true\n",
            # A build without the counters cannot prove that no payload used a relay.
            b"Tailcat transport summary: path=direct streams=8 setup=2s sent=0 received=20\n",
            b"Tailcat transport summary: path=direct streams=8 setup=2s sent=0 received=20 "
            b"derp_data_bytes=0 relay_blocked_packets=3 direct_only=false\n",
        ):
            with self.subTest(output=output[-40:]):
                with self.assertRaises(CrocError) as caught:
                    await self.run_direct(output)
                self.assertIn(caught.exception.code, ("RELAY_PAYLOAD_DETECTED", "DIRECT_PATH_UNAVAILABLE"))
                self.assertFalse(self.destination.exists())
                self.batch = self.new_batch()

    async def test_group_receive_reports_rendezvous_failure_after_first_idle_interval(self):
        now = 0
        process = FakeChild(None)
        received = AsyncMock()
        items = ((self.batch, self.destination), (self.new_batch(), self.root / "second.bin"))

        async def advance_clock(_delay):
            nonlocal now
            now += 1

        def child(argv, *, cwd, env, stdout, stderr):
            diagnostics = self.enterContext(os.fdopen(os.dup(stderr.fileno()), "wb", buffering=0))

            def poll():
                if now == 6:
                    endpoint = self.profile.endpoint
                    diagnostics.write(
                        f"could not connect to {endpoint}: dial tcp {endpoint}: connection refused\n".encode("ascii")
                    )
                    process.exit_code = 1
                return process.exit_code

            def stop():
                diagnostics.close()
                return FakeChild.stop(process)

            process.poll = poll
            process.stop = stop
            return process

        with patch("ratatoss.transport.time", SimpleNamespace(monotonic=lambda: now, sleep=time.sleep)), \
             patch("ratatoss.transport.asyncio.sleep", advance_clock), \
             patch("ratatoss.transport.start_croc_child", side_effect=child):
            with self.assertRaises(CrocError) as failure:
                await self.adapter().receive_batches(
                    items, "test-session-code", timeout=10, lease_deadline=12, on_received=received,
                )

        self.assertEqual(failure.exception.code, "CROC_RENDEZVOUS_UNREACHABLE")
        self.assertEqual(failure.exception.process.stopped_monotonic, 6)
        self.assertTrue(process.stopped)
        received.assert_not_called()
        self.assertTrue(all(not path.exists() for _, path in items))
        self.assertEqual(list((self.attempts / self.batch.attempt_id.hex / "rx").iterdir()), [])

    async def test_group_receive_timeout_before_and_after_checkpoint(self):
        for batch_count, timeout, lease, checkpoint_at, stopped_at in (
            (2, 10, 8, None, 8),
            (2, 10, 12, None, 10),
            (2, 10, 12, 2, 7),
            (3, 15, 20, None, 10),
        ):
            with self.subTest(batch_count=batch_count, timeout=timeout, lease=lease, checkpoint_at=checkpoint_at):
                now = 0
                assignments = [self.new_batch() for _ in range(batch_count)]
                items = tuple((batch, self.root / batch.filename) for batch in assignments)
                first, destination = items[0]
                received = AsyncMock()
                process = FakeChild(None)
                output = _PayloadProgress(observe_batches=True)

                async def advance_clock(_delay):
                    nonlocal now
                    now += 1

                def child(argv, *, cwd, env, stdout, stderr):
                    def poll():
                        if now == checkpoint_at:
                            batches = cwd / "batches"
                            batches.mkdir()
                            (batches / first.filename).write_bytes(self.payload)
                            output.feed(
                                (f"Ratatoss RX batch: name={first.filename} kind=lan elapsed_ns=100 "
                                 "direct_only=false derp_data_bytes=0").encode("ascii"), now,
                            )
                        return None

                    process.poll = poll
                    return process

                with patch("ratatoss.transport.time", SimpleNamespace(monotonic=lambda: now, sleep=time.sleep)), \
                     patch("ratatoss.transport.asyncio.sleep", advance_clock), \
                     patch("ratatoss.transport._PayloadProgress", return_value=output), \
                     patch("ratatoss.transport.start_croc_child", side_effect=child):
                    with self.assertRaisesRegex(CrocError, "^TRANSPORT_TIMEOUT$") as failure:
                        await self.adapter().receive_batches(
                            items, "test-session-code", timeout=timeout,
                            lease_deadline=lease, on_received=received,
                        )

                self.assertEqual(failure.exception.process.stopped_monotonic, stopped_at)
                self.assertTrue(process.stopped)
                self.assertEqual(list((self.attempts / first.attempt_id.hex / "rx").iterdir()), [])
                for _, missing in items[1:]:
                    self.assertFalse(missing.exists())
                if checkpoint_at is None:
                    received.assert_not_called()
                    self.assertFalse(destination.exists())
                else:
                    received.assert_awaited_once()
                    self.assertEqual(received.await_args.args[0], first)
                    self.assertEqual(destination.read_bytes(), self.payload)

    @contextmanager
    def timed_session(self, events, *, exit_at=None):
        now = 0
        output = _PayloadProgress(observe_tailcat=self.profile.transport != "relay",
                                  observe_batches=True, started=now)
        process = FakeChild(None)

        async def advance_clock(_delay):
            nonlocal now
            now += 1

        def child(argv, *, cwd, env, stdout, stderr):
            def poll():
                if event := events.get(now):
                    event(cwd, output, now)
                if now == exit_at:
                    process.exit_code = 0
                return process.exit_code

            process.poll = poll
            return process

        with patch("ratatoss.transport.time", SimpleNamespace(monotonic=lambda: now, sleep=time.sleep)), \
             patch("ratatoss.transport.asyncio.sleep", advance_clock), \
             patch("ratatoss.transport._PayloadProgress", return_value=output), \
             patch("ratatoss.transport.start_croc_child", side_effect=child), \
             patch("ratatoss.transport.DIRECT_FIRST_BYTE_TIMEOUT", 3):
            yield process

    async def test_group_direct_receive_cuts_after_direct_without_first_byte(self):
        self.profile = self.direct_profile()
        items = ((self.batch, self.destination), (self.new_batch(), self.root / "second.bin"))
        received = AsyncMock()

        def direct(cwd, output, now):
            batches = cwd / "batches"
            batches.mkdir()
            (batches / self.batch.filename).write_bytes(bytes(self.batch.size))
            output.feed(b"Tailcat transport: path=direct family=v4", now)
            output.feed(b"startup milestone transport-ready elapsed=5s", now)

        def family_change(_cwd, output, now):
            output.feed(b"Tailcat transport: path=direct family=v6", now)

        with self.timed_session({5: direct, 7: family_change}) as process, \
             self.assertLogs("ratatoss.transport", "WARNING") as logged, \
             self.assertRaisesRegex(CrocError, "^DIRECT_PATH_LOST$") as failure:
            await self.adapter().receive_batches(
                items, "test-session-code", timeout=30, lease_deadline=40, on_received=received,
            )

        self.assertTrue(process.stopped)
        self.assertEqual(failure.exception.process.stopped_monotonic, 8)
        self.assertIn("stage=first_byte family=v6", logged.output[0])
        self.assertIn("lost_after_ms=3000 loss_source=first_byte_timeout", logged.output[0])
        received.assert_not_awaited()
        self.assertTrue(all(not path.exists() for _, path in items))

    async def test_first_byte_timeout_skips_tx_relay_non_policy_and_unopened_paths(self):
        relay = self.profile
        direct = self.direct_profile()
        source = self.root / "source.bin"
        source.write_bytes(self.payload)

        for profile, role, path in (
            (direct, "tx", b"direct"),
            (relay, "rx", b"relay"),
            (replace(direct, direct_only=False), "rx", b"direct"),
            (direct, "rx", b"connecting"),
        ):
            with self.subTest(role=role, transport=profile.transport, direct_only=profile.direct_only, path=path):
                self.profile = profile
                batch = self.new_batch()

                def report_path(_cwd, output, now):
                    output.feed(b"Tailcat transport: path=" + path, now)

                def finish(cwd, output, now):
                    if role == "rx":
                        (cwd / batch.filename).write_bytes(self.payload)
                    output.feed(
                        b"Tailcat transport summary: path=direct streams=8 setup=1s sent=20 received=20 "
                        b"derp_data_bytes=0 relay_blocked_packets=0 direct_only=true", now,
                    )

                with self.timed_session({1: report_path, 9: finish}, exit_at=9):
                    if role == "tx":
                        result = await self.adapter().send(
                            source, "test-session-code", batch=batch, timeout=20, lease_deadline=20,
                        )
                    else:
                        result = await self.receive(self.adapter(), batch, timeout=20, lease=20)
                        self.assertEqual(self.destination.read_bytes(), self.payload)
                        self.destination.unlink()
                self.assertEqual(result.stopped_monotonic, 9)

    async def test_first_byte_disarms_clock_and_later_idle_timeout_preserves_checkpoint(self):
        self.profile = self.direct_profile()
        items = ((self.batch, self.destination), (self.new_batch(), self.root / "second.bin"))
        received = AsyncMock()

        def direct(_cwd, output, now):
            output.feed(b"Tailcat transport: path=direct", now)

        def first_byte(_cwd, output, now):
            output.feed(b"startup milestone first-decrypted-data-byte elapsed=4s", now)

        def complete(cwd, output, now):
            batches = cwd / "batches"
            batches.mkdir()
            (batches / self.batch.filename).write_bytes(self.payload)
            output.feed(
                (f"Ratatoss RX batch: name={self.batch.filename} kind=lan elapsed_ns=100 "
                 "direct_only=true derp_data_bytes=0").encode("ascii"), now,
            )

        with self.timed_session({2: direct, 4: first_byte, 9: complete}), \
             self.assertRaisesRegex(CrocError, "^TRANSPORT_TIMEOUT$") as failure:
            await self.adapter().receive_batches(
                items, "test-session-code", timeout=20, lease_deadline=20, on_received=received,
            )

        self.assertEqual(failure.exception.process.stopped_monotonic, 19)
        received.assert_awaited_once()
        self.assertEqual(received.await_args.args[0], self.batch)
        self.assertEqual(self.destination.read_bytes(), self.payload)
        self.assertFalse(items[1][1].exists())

    async def test_group_direct_checkpoint_requires_policy_proof_before_terminal_failure(self):
        self.profile = self.direct_profile()
        first, last = self.batch, self.new_batch()
        unfinished = self.root / "unfinished.bin"
        items = ((first, self.destination), (last, unfinished))
        process = FakeChild(None)
        completed = []
        terminal = None

        def child(argv, *, cwd, env, stdout, stderr):
            nonlocal terminal
            batches = cwd / "batches"
            batches.mkdir()
            for batch, verified in ((first, "true"), (last, "false")):
                (batches / batch.filename).write_bytes(self.payload)
                stdout.write(
                    (f"Ratatoss RX batch: name={batch.filename} kind=lan elapsed_ns=100 "
                     f"direct_only={verified} derp_data_bytes=0\n").encode("ascii")
                )
            terminal = os.fdopen(os.dup(stdout.fileno()), "wb", buffering=0)
            self.addCleanup(terminal.close)
            return process

        async def received(batch, sample, _stopped_at, *, policy_verified):
            self.assertTrue(policy_verified)
            self.assertEqual(sample.kind, "lan")
            completed.append(batch)
            terminal.write(b"Tailcat relay counters: derp_data_bytes=80 relay_blocked_packets=0 direct_only=true\n")
            terminal.close()
            process.exit_code = 1

        with patch("ratatoss.transport.start_croc_child", side_effect=child):
            with self.assertRaisesRegex(CrocError, "^RELAY_PAYLOAD_DETECTED$"):
                await self.adapter().receive_batches(
                    items, "test-session-code", timeout=2, lease_deadline=time.monotonic() + 2,
                    on_received=received,
                )
        self.assertEqual(completed, [first])
        self.assertEqual(self.destination.read_bytes(), self.payload)
        self.assertFalse(unfinished.exists())

    async def test_final_path_sample_does_not_discard_a_verified_direct_only_batch(self):
        result = await self.run_direct(
            b"Tailcat transport summary: path=derp streams=8 setup=2s sent=0 received=20 "
            b"derp_data_bytes=0 relay_blocked_packets=3 direct_only=true\n"
        )
        self.assertEqual(result.tailcat_summary.path, "derp")
        self.assertEqual(self.destination.read_bytes(), self.payload)

    async def test_terminal_diagnostics_survive_later_output_and_exit_zero(self):
        clean = (b"Tailcat transport summary: path=direct streams=8 setup=1s sent=0 received=20 "
                 b"derp_data_bytes=0 relay_blocked_packets=3 direct_only=true\n")
        leak = b"Tailcat relay counters: derp_data_bytes=80 relay_blocked_packets=0 direct_only=true\n"
        lost = b"Tailcat transport: direct path lost\n"
        for output, code, exit_code in (
            (leak + lost, "RELAY_PAYLOAD_DETECTED", 1),
            (leak + clean, "RELAY_PAYLOAD_DETECTED", 0),
            (clean.replace(b"derp_data_bytes=0", b"derp_data_bytes=80") + clean, "RELAY_PAYLOAD_DETECTED", 0),
            (lost + clean, "DIRECT_PATH_LOST", 0),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(CrocError, f"^{code}$"):
                await self.run_direct(output, exit_code)
            self.assertFalse(self.destination.exists())
            self.batch = self.new_batch()

    async def test_direct_only_failures_name_the_observed_reason(self):
        cases = (
            (b"croc: pake handshake: direct-only unsupported by peer\n", "DIRECT_ONLY_UNSUPPORTED"),
            (b"Tailcat transport: path=direct\nTailcat transport: direct path lost\n"
             b"Tailcat peer connection failed: read: connection reset\n", "DIRECT_PATH_LOST"),
            (b"Tailcat peer connection failed: dial Tailcat streams: context deadline exceeded\n",
             "DIRECT_PATH_UNAVAILABLE"),
            (b"room not ready\n", "CROC_EXIT_NONZERO"),
        )
        for output, code in cases:
            with self.subTest(code=code):
                with self.assertRaisesRegex(CrocError, f"^{code}$") as caught:
                    await self.run_direct(output, exit_code=1, deliver=False)
                self.assertNotIn("connection reset", repr(caught.exception.process))
                self.batch = self.new_batch()

    @unittest.skipUnless(os.name == "nt", "Windows Croc pin")
    def test_wrong_digest_never_executes_binary(self):
        self.binary.write_bytes(b"untrusted fixture")
        with patch("ratatoss.transport.subprocess.run") as probe:
            with self.assertRaisesRegex(CrocError, "^CROC_DIGEST_MISMATCH$"):
                CrocAdapter(self.binary, self.attempts, self.profile)
        probe.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows Croc pin")
    def test_wrong_reported_version_blocks_adapter(self):
        self.binary.touch()
        with (
            patch("ratatoss.transport.sha256_file", return_value=WINDOWS_X64_SHA256),
            patch("ratatoss.transport.subprocess.run", return_value=subprocess.CompletedProcess(
                [], 0, b"croc version 11.6.50\n",
            )) as probe,
        ):
            with self.assertRaisesRegex(CrocError, "^CROC_VERSION_MISMATCH$"):
                CrocAdapter(self.binary, self.attempts, self.profile)
        probe.assert_called_once()
        self.assertFalse(probe.call_args.kwargs["shell"])

    async def test_lease_rejects_before_spawn_and_does_not_reserve_attempt(self):
        with patch("ratatoss.transport.start_croc_child") as spawn:
            with self.assertRaisesRegex(CrocError, "^INSUFFICIENT_LEASE_BUDGET$"):
                await self.receive(self.adapter(), lease=time.monotonic())
        spawn.assert_not_called()
        self.assertEqual(list(self.attempts.iterdir()), [])

    async def test_preflight_rechecks_lease_after_preparing_tx(self):
        adapter = self.adapter()
        self.destination.write_bytes(self.payload)
        with (
            patch("ratatoss.transport.start_croc_child") as spawn,
            patch("ratatoss.transport._remaining_ms", side_effect=[100, 100, 0, 100]),
        ):
            with self.assertRaisesRegex(CrocError, "^INSUFFICIENT_LEASE_BUDGET$"):
                await adapter.send(
                    self.destination, "test-session-code", batch=self.batch,
                    timeout=2, lease_deadline=time.monotonic() + 2,
                )
        spawn.assert_not_called()
        self.assertEqual(list((self.attempts / self.batch.attempt_id.hex / "tx").iterdir()), [])

    async def test_preflight_only_charges_setup_still_required_at_spawn(self):
        self.profile = replace(self.profile, setup_ms=3000)
        adapter = self.adapter()
        self.destination.write_bytes(self.payload)
        lease = time.monotonic() + 2
        with patch("ratatoss.transport.start_croc_child", return_value=FakeChild(0)) as spawn:
            with self.assertRaisesRegex(CrocError, "^INSUFFICIENT_LEASE_BUDGET$"):
                await adapter.send(
                    self.destination, "test-session-code", batch=self.batch,
                    timeout=4, lease_deadline=lease,
                )
            spawn.assert_not_called()
            result = await adapter.send(
                self.destination, "test-session-code", batch=self.batch,
                timeout=4, lease_deadline=lease, remaining_setup_ms=100,
            )
        spawn.assert_called_once()
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.deadline_monotonic, lease)

    async def test_timeout_isolates_partial_retry_verifies_and_existing_output_survives(self):
        adapter = self.adapter()
        timed_out = FakeChild(None)

        def write_partial(argv, *, cwd, env, stdout, stderr):
            self.assertEqual(list(cwd.iterdir()), [])
            self.assertEqual(argv[-3:], ["--relay", self.profile.endpoint, "--yes"])
            self.assertNotIn("test-session-code", " ".join(argv))
            self.assertNotIn(self.profile.password, " ".join(argv))
            self.assertEqual(env["CROC_SECRET"], "test-session-code")
            self.assertEqual(env["CROC_PASS"], self.profile.password)
            self.assertNotIn("PATH", env)
            self.assertTrue(Path(env["CROC_CONFIG_DIR"]).is_dir())
            (cwd / self.batch.filename).write_bytes(self.payload[:3])
            return timed_out

        with patch("ratatoss.transport.start_croc_child", side_effect=write_partial):
            with self.assertRaisesRegex(CrocError, "^TRANSPORT_TIMEOUT$") as failure:
                await self.receive(adapter, timeout=0.2)
        self.assertTrue(timed_out.stopped)
        self.assertEqual(failure.exception.process.job.active_after_stop, 0)
        self.assertTrue(failure.exception.partial_isolated)
        self.assertFalse(self.destination.exists())
        area = self.attempts / self.batch.attempt_id.hex / "rx"
        self.assertEqual(list(area.iterdir()), [area / "quarantine"])
        self.assertEqual((area / "quarantine" / self.batch.filename).read_bytes(), self.payload[:3])

        retry = self.new_batch()
        successful = FakeChild(0)

        def write_verified(argv, *, cwd, env, stdout, stderr):
            (cwd / retry.filename).write_bytes(self.payload)
            return successful

        with patch("ratatoss.transport.start_croc_child", side_effect=write_verified) as spawn:
            with self.assertRaisesRegex(CrocError, "^ATTEMPT_ALREADY_USED$"):
                await self.receive(adapter)
            result = await self.receive(adapter, retry)
            with self.assertRaisesRegex(CrocError, "^DESTINATION_EXISTS$"):
                await self.receive(adapter, self.new_batch())
        spawn.assert_called_once()
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(successful.stopped)
        self.assertEqual(self.destination.read_bytes(), self.payload)
        self.assertIsNone(result.first_byte_monotonic)
        self.assertIsNone(result.last_byte_monotonic)
        self.assertIsNotNone(result.sha256_done_monotonic)

    async def test_wrong_hash_after_exit_never_delivers(self):
        def corrupt(argv, *, cwd, env, stdout, stderr):
            (cwd / self.batch.filename).write_bytes(b"x" * self.batch.size)
            return FakeChild(0)

        with patch("ratatoss.transport.start_croc_child", side_effect=corrupt):
            with self.assertRaisesRegex(CrocError, "^CORRUPT$") as failure:
                await self.receive(self.adapter())
        self.assertTrue(failure.exception.partial_isolated)
        self.assertFalse(self.destination.exists())

    async def test_transient_croc_probe_must_disappear_before_delivery(self):
        child = FakeChild(None)

        def create_probe(argv, *, cwd, env, stdout, stderr):
            (cwd / self.batch.filename).write_bytes(self.payload)
            (cwd / (".croc-bundle-probe-" + "0" * 24)).mkdir()
            child.poll = unittest.mock.Mock(side_effect=[None, 0])
            return child

        with patch("ratatoss.transport.start_croc_child", side_effect=create_probe):
            with self.assertRaisesRegex(CrocError, "^CORRUPT$"):
                await self.receive(self.adapter())
        self.assertEqual(child.poll.call_count, 2)
        self.assertTrue(child.stopped)
        self.assertFalse(self.destination.exists())

    async def test_cleanup_failure_after_verified_delivery_keeps_success(self):
        def write_verified(argv, *, cwd, env, stdout, stderr):
            (cwd / self.batch.filename).write_bytes(self.payload)
            return FakeChild(0)

        with (
            patch("ratatoss.transport.start_croc_child", side_effect=write_verified),
            patch.object(CrocAdapter, "_cleanup_staging", side_effect=PermissionError),
        ):
            result = await self.receive(self.adapter())
        self.assertTrue(result.staging_cleanup_pending)
        self.assertEqual(self.destination.read_bytes(), self.payload)

    async def test_cancel_stops_worker_before_isolating_staging(self):
        spawned = asyncio.Event()
        child = FakeChild(None)

        def write_partial(argv, *, cwd, env, stdout, stderr):
            (cwd / self.batch.filename).write_bytes(self.payload[:3])
            spawned.set()
            return child

        with patch("ratatoss.transport.start_croc_child", side_effect=write_partial):
            task = asyncio.create_task(self.receive(self.adapter()))
            await asyncio.wait_for(spawned.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(child.stopped)
        self.assertFalse(self.destination.exists())
        self.assertTrue((self.attempts / self.batch.attempt_id.hex / "rx" / "quarantine").is_dir())

    async def test_cancel_during_verification_keeps_staging_owned_and_prevents_delivery(self):
        loop = asyncio.get_running_loop()
        hashing = asyncio.Event()
        allow_hash_to_finish = threading.Event()
        child = FakeChild(0)
        attempt = self.attempts / self.batch.attempt_id.hex / "rx"

        def write_verified(argv, *, cwd, env, stdout, stderr):
            (cwd / self.batch.filename).write_bytes(self.payload)
            return child

        def verify_with_open_file(path):
            with path.open("rb") as stream:
                loop.call_soon_threadsafe(hashing.set)
                if not allow_hash_to_finish.wait(5):
                    raise TimeoutError("Test did not unblock verification")
                return hashlib.file_digest(stream, "sha256").hexdigest()

        with (
            patch("ratatoss.transport.start_croc_child", side_effect=write_verified),
            patch("ratatoss.transport.sha256_file", side_effect=verify_with_open_file),
        ):
            task = asyncio.create_task(self.receive(self.adapter(), timeout=5, lease=time.monotonic() + 5))
            try:
                await asyncio.wait_for(hashing.wait(), 2)
                self.assertTrue(child.stopped)
                for _ in range(2):
                    self.assertTrue(task.cancel())
                    await asyncio.sleep(0)
                self.assertFalse(task.done())
                self.assertTrue((attempt / "data" / self.batch.filename).is_file())
                self.assertFalse(self.destination.exists())
            finally:
                allow_hash_to_finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        self.assertFalse(self.destination.exists())
        self.assertEqual((attempt / "quarantine" / self.batch.filename).read_bytes(), self.payload)


@unittest.skipUnless(os.name == "nt", "Windows process tree")
class WindowsJobTests(unittest.TestCase):
    def test_stop_terminates_live_descendant_and_releases_file_handle(self):
        import _winapi

        worker = """
from pathlib import Path
import os
import time

with Path("held").open("w") as held:
    Path("ready").write_text(str(os.getpid()), encoding="ascii")
    time.sleep(60)
"""
        parent = """
import subprocess
import sys
import time

subprocess.Popen([sys.executable, "-c", sys.argv[1]])
time.sleep(60)
"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            process = WindowsChild(
                [sys.executable, "-c", parent, worker], cwd=root,
                env={"SystemRoot": os.environ["SystemRoot"]},
            )
            descendant = None
            try:
                ready = root / "ready"
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        pid = int(ready.read_text(encoding="ascii"))
                    except (OSError, ValueError):
                        time.sleep(0.025)
                        continue
                    descendant = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
                    break
                self.assertIsNotNone(descendant)
            finally:
                try:
                    cleanup = process.stop()
                    if descendant is not None:
                        self.assertEqual(
                            _winapi.WaitForSingleObject(descendant, 1000), _winapi.WAIT_OBJECT_0,
                        )
                finally:
                    if descendant is not None:
                        _winapi.CloseHandle(descendant)
            self.assertGreaterEqual(cleanup.active_before_stop, 2)
            self.assertGreaterEqual(cleanup.total_processes, 2)
            self.assertEqual(cleanup.active_after_stop, 0)
            (root / "held").unlink()


if __name__ == "__main__":
    unittest.main()
