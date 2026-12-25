"""Pinned Croc transport with operator-selected relay and Tailcat profiles."""

import asyncio
import errno
import hashlib
import ipaddress
import logging
import math
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Literal, Protocol
from uuid import UUID

from ._croc_process import JobCleanup, start_croc_child
from .lease_profile import MAX_SESSION_BATCHES, evaluate_lease_budget

CROC_VERSION = "11.6.5"
WINDOWS_X64_SHA256 = "1c59981c97f704baba20c59018c1d19047b67ed9c5a70c460e13d1eb733da22e"
DARWIN_ARM64_SHA256 = "56d4c1845f2638217c6e8fe2464e3db19db518a0772b570aafbe61af0125a54b"
# Croc built by packaging/croc-direct with the direct-only patches (#89).
DIRECT_ONLY_VERSION = "11.6.5-ratatoss.direct.6"
DIRECT_ONLY_WINDOWS_X64_SHA256 = "ada16913caaa225c2718dbda4879edb4087def4e2d3a252abca738530d06bb9b"
DIRECT_ONLY_DARWIN_ARM64_SHA256 = "659e4bdb7414cfe10bc6dc721e851ceaac1aea5e6c11d8763c6616776ab5dd97"
# Reasons the direct-only profile reports for the target's UI (#9, ADR 0003).
DIRECT_ONLY_REASONS = ("DIRECT_ONLY_UNSUPPORTED", "DIRECT_PATH_UNAVAILABLE", "DIRECT_PATH_LOST",
                       "RELAY_PAYLOAD_DETECTED")
COMMON_FLAGS = ("--disable-clipboard", "--no-update-check")
MAX_BATCH_BYTES = 128 * 1024 * 1024
DIRECT_FIRST_BYTE_TIMEOUT = 20
CrocTransport = Literal["relay", "derp", "auto"]


@dataclass(frozen=True)
class TailcatSummary:
    # Local final path as reported by Croc, not a classification of RX payload.
    path: str
    streams: int
    sent: int
    received: int
    # Present with the direct-only build. WireGuard bytes handed to DERP and
    # packets withheld from DERP or a peer relay. Disco traffic is excluded.
    derp_data_bytes: int | None = None
    relay_blocked_packets: int | None = None
    direct_only: bool | None = None


@dataclass(frozen=True)
class RouteSample:
    kind: Literal["lan", "wan", "relay"]
    elapsed_ns: int


# Milestones of one direct session, in order (#181). Each maps fixed Croc
# debug phrases to a name. A milestone not observed is reported as unknown.
SESSION_MILESTONES = ("rendezvous", "paired", "probe", "direct", "stream", "first_byte", "first_ack", "end")
SESSION_FAMILIES = ("v4", "v6", "unknown")
SESSION_LOGGER = logging.getLogger("ratatoss.transport")
# Counts Croc reports while it looks for a direct path. tx and rx are this side's.
PATH_SETUP_COUNTS = ("meow_tx", "meow_rx", "meowed_rx", "adv_tx", "adv_rx", "ep_lan4", "ep_wan4", "ep_v6",
                     "ping_tx", "ping_rx", "pong_tx", "pong_rx", "map_tx", "map_ok")
_SAFE_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,39}")


class SessionTrace:
    """Milestones of one Croc session, as offsets from process start.

    Only fixed phrases are matched and only names, numbers and fixed codes are
    kept: never the raw line, an address, a session code or a file name.
    """

    _reached = (
        (re.compile(rb"\bstartup milestone relay-control-ready elapsed="), "rendezvous"),
        (re.compile(rb"\bstartup milestone peer-pake-complete elapsed="), "paired"),
        (re.compile(rb"\bTailcat bootstrap region prepared\b|\bTailcat transport: starting Tailcat server\b"
                    rb"|\bTailcat transport: path=connecting\b"), "probe"),
        (re.compile(rb"\bTailcat transport: path=direct\b"), "direct"),
        (re.compile(rb"\bstartup milestone transport-ready elapsed=|\bselected (?:staged )?Tailcat data transport\b"),
         "stream"),
        (re.compile(rb"\bstartup milestone first-decrypted-data-byte elapsed="), "first_byte"),
        (re.compile(rb"^Ratatoss RX batch: "), "first_ack"),
    )
    # The step a fixed Tailcat failure phrase belongs to.
    _failed = (
        (re.compile(rb"\bTailcat (?:preparation|listener setup|offer creation) failed:"), "probe"),
        (re.compile(rb"\bTailcat peer connection failed:"), "direct"),
        (re.compile(rb"\bTailcat transport selection failed:"), "stream"),
    )
    _lost = re.compile(rb"\bTailcat transport: direct path lost\b")
    _family = re.compile(rb"\bTailcat transport: path=direct family=(v4|v6)(?=\s|$)")
    _progress = re.compile(rb"^\s*(?:1/1 )?batch-[^\r\n]*?\s+(\d{1,3})%\s*\|")
    _path_setup = re.compile(rb"\bTailcat path setup: "
                             + b" ".join(name.encode("ascii") + rb"=(\d{1,12})" for name in PATH_SETUP_COUNTS)
                             + rb"(?=\s|$)")

    def __init__(self, started: float):
        self.started = started
        self.reached: dict[str, int] = {}
        self.failed: dict[str, int] = {}
        self.family = "unknown"
        self.direct_at: float | None = None
        self.lost_ms: int | None = None
        self.loss_source = "unknown"
        self.derp_data_bytes: int | None = None
        self.relay_blocked_packets: int | None = None
        self.path_setup: tuple[int, ...] | None = None

    def _offset(self, observed: float) -> int:
        return max(0, math.floor((observed - self.started) * 1000))

    def observe(self, frame: bytes, observed: float) -> None:
        at = self._offset(observed)
        for pattern, name in self._reached:
            if name not in self.reached and pattern.search(frame):
                self.reached[name] = at
                if name == "direct":
                    self.direct_at = observed
        for pattern, name in self._failed:
            if name not in self.failed and pattern.search(frame):
                self.failed[name] = at
        if self.lost_ms is None and self._lost.search(frame):
            self.lost_ms = at
            self.loss_source = "croc"
        if counts := self._path_setup.search(frame):
            self.path_setup = tuple(map(int, counts.groups()))
        if family := self._family.search(frame):
            self.family = family[1].decode("ascii")
        if "first_byte" not in self.reached and (progress := self._progress.match(frame)) and int(progress[1]) > 0:
            self.reached["first_byte"] = at

    def first_byte_timed_out(self, now: float) -> bool:
        if (self.direct_at is None or now < self.direct_at + DIRECT_FIRST_BYTE_TIMEOUT
                or self.lost_ms is not None or "first_byte" in self.reached or "first_ack" in self.reached):
            return False
        self.lost_ms = self._offset(now)
        self.loss_source = "first_byte_timeout"
        return True

    def counters(self, summary: "TailcatSummary | None") -> None:
        if summary is not None:
            self.derp_data_bytes = summary.derp_data_bytes
            self.relay_blocked_packets = summary.relay_blocked_packets

    def stage(self) -> str:
        """The step a failed session stopped at: the first failed or the first missing step."""
        for name in SESSION_MILESTONES[:-1]:
            if name in self.failed:
                return name
        last = None
        for name in SESSION_MILESTONES[:-1]:
            if name in self.reached:
                last = name
        if last is None:
            return "unknown"
        index = SESSION_MILESTONES.index(last)
        return SESSION_MILESTONES[index + 1] if index + 1 < len(SESSION_MILESTONES) - 1 else last

    def probe_ms(self, end_ms: int) -> int | None:
        """Time spent opening a direct path, kept apart from a later loss of that path."""
        start = self.reached.get("probe")
        if start is None:
            return None
        stop = self.reached.get("direct", self.failed.get("direct", self.failed.get("probe", end_ms)))
        return max(0, stop - start)

    def lost_after_ms(self) -> int | None:
        """Time from the first direct milestone to detection of a loss."""
        direct = self.reached.get("direct")
        if self.lost_ms is None or direct is None:
            return None
        return max(0, self.lost_ms - direct)

    def record(self, role: str, session: str, outcome: str, end_ms: int) -> str:
        def mark(name: str) -> str:
            if name == "end":
                return f"end=+{end_ms}"
            if name in self.failed:
                return f"{name}=failed+{self.failed[name]}"
            if name in self.reached:
                return f"{name}=+{self.reached[name]}"
            return f"{name}=unknown"

        def number(value: int | None) -> str:
            return "unknown" if value is None else str(value)

        stage = "end" if outcome == "OK" else self.stage()
        return (f"direct session {session} {role}: outcome={outcome} stage={stage} family={self.family} "
                f"probe_ms={number(self.probe_ms(end_ms))} lost_after_ms={number(self.lost_after_ms())} "
                f"loss_source={self.loss_source} "
                f"relay_blocked_packets={number(self.relay_blocked_packets)} "
                f"derp_data_bytes={number(self.derp_data_bytes)} "
                + " ".join(mark(name) for name in SESSION_MILESTONES)
                + (" path_setup=unknown" if self.path_setup is None else "".join(
                    f" {name}={value}" for name, value in zip(PATH_SETUP_COUNTS, self.path_setup))))


class _PayloadProgress:
    """Extract only progress timestamps and a bounded Tailcat summary."""

    _frame = re.compile(rb"^\s*(?:1/1 )?batch-[^\r\n]*?\s+(\d{1,3})%\s*\|")
    _summary = re.compile(
        rb"\bTailcat transport summary: path=(direct|derp|relay|mixed|unknown|connecting) "
        rb"streams=([0-9]{1,3}) setup=[0-9.hmsu\xc2\xb5]{1,32} sent=([0-9]{1,20}) "
        rb"received=([0-9]{1,20})(?: derp_data_bytes=([0-9]{1,20}) "
        rb"relay_blocked_packets=([0-9]{1,20}) direct_only=(true|false))?(?=\s|$)"
    )
    _measurement = re.compile(rb"^Ratatoss RX measurement: kind=(lan|wan|relay) elapsed_ns=([0-9]{1,19})$")
    _transport_ready = re.compile(rb"\bstartup milestone transport-ready elapsed=(\S{1,32})(?=\s|$)")
    _duration = re.compile(rb"([0-9]+(?:\.[0-9]+)?)(ns|us|\xc2\xb5s|ms|s|m|h)")
    _duration_units_ms = {b"ns": 1e-6, b"us": 1e-3, b"\xc2\xb5s": 1e-3, b"ms": 1,
                          b"s": 1000, b"m": 60_000, b"h": 3_600_000}
    _batch_done = re.compile(
        rb"^Ratatoss RX batch: name=(batch-[0-9a-f]{32}\.bin) kind=(lan|wan|relay|unknown) "
        rb"elapsed_ns=([0-9]{1,19}) direct_only=(true|false) derp_data_bytes=([0-9]{1,20})$"
    )
    _counters = re.compile(
        rb"\bTailcat relay counters: derp_data_bytes=([0-9]{1,20}) "
        rb"relay_blocked_packets=[0-9]{1,20} direct_only=(?:true|false)(?=\s|$)"
    )
    # Only these fixed phrases are matched. The raw line is never kept.
    _reasons = (
        (re.compile(rb"direct-only unsupported by peer|direct-only requires Tailcat on both peers"),
         "DIRECT_ONLY_UNSUPPORTED"),
        (re.compile(rb"\bTailcat transport: direct path lost\b"), "DIRECT_PATH_LOST"),
        (re.compile(rb"\bTailcat [a-z ]{1,40} failed:"), "DIRECT_PATH_UNAVAILABLE"),
    )

    def __init__(self, *, observe_progress: bool = True, observe_tailcat: bool = False,
                 observe_measurement: bool = False, observe_batches: bool = False,
                 rendezvous: str | None = None, started: float | None = None):
        self.observe_progress = observe_progress
        # Session milestones for node.log (#181), kept for Tailcat sessions only.
        self.trace = SessionTrace(started) if observe_tailcat and started is not None else None
        self.observe_tailcat = observe_tailcat
        self.observe_measurement = observe_measurement
        self.route_sample = None
        self.setup_ms = None
        self.completed = SimpleQueue() if observe_batches else None
        self.first = None
        self.last = None
        self.first_percent = None
        self.tailcat = None
        self.reason = None
        self.relay_payload_detected = False
        self.rendezvous_marker = (f"could not connect to {rendezvous}:".encode("ascii")
                                  if rendezvous is not None else None)
        self.rendezvous_unreachable = False

    def feed(self, frame: bytes, observed: float, *, complete: bool = True):
        if self.trace is not None and complete:
            self.trace.observe(frame, observed)
        if self.observe_tailcat and complete and self.setup_ms is None:
            if ready := self._transport_ready.search(frame):
                self.setup_ms = self._duration_ms(ready[1])
        if complete and self.rendezvous_marker and self.rendezvous_marker in frame:
            # Croc can also report authentication/protocol errors in the same
            # wrapper. Only a network dial failure supports this diagnosis.
            detail = frame.split(self.rendezvous_marker, 1)[1]
            if b"dial tcp " in detail or b"lookup " in detail:
                self.rendezvous_unreachable = True
        if self.completed is not None and complete and (record := self._batch_done.fullmatch(frame)):
            kind, elapsed_ns = record[2].decode("ascii"), int(record[3])
            sample = RouteSample(kind, elapsed_ns) if kind != "unknown" and 0 < elapsed_ns < 2**63 else None
            derp_bytes = int(record[5])
            self.relay_payload_detected |= derp_bytes > 0
            policy_verified = record[4] == b"true" and derp_bytes == 0 and kind != "relay"
            self.completed.put((record[1].decode("ascii"), sample, _utc_now(), policy_verified))
        if self.observe_measurement and complete and (sample := self._measurement.fullmatch(frame)):
            elapsed_ns = int(sample[2])
            if 0 < elapsed_ns < 2**63:
                self.route_sample = RouteSample(sample[1].decode("ascii"), elapsed_ns)
        if self.observe_tailcat and complete and (summary := self._summary.search(frame)):
            extended = summary[5] is not None
            self.tailcat = TailcatSummary(
                summary[1].decode("ascii"), int(summary[2]), int(summary[3]), int(summary[4]),
                derp_data_bytes=int(summary[5]) if extended else None,
                relay_blocked_packets=int(summary[6]) if extended else None,
                direct_only=summary[7] == b"true" if extended else None,
            )
            if extended and int(summary[5]) > 0:
                self.relay_payload_detected = True
        if self.observe_tailcat and complete:
            counters = self._counters.search(frame)
            if counters and int(counters[1]) > 0:
                self.relay_payload_detected = True
            # A terminal loss overrides an earlier setup diagnostic.
            for pattern, reason in self._reasons:
                if pattern.search(frame):
                    if self.reason is None or reason == "DIRECT_PATH_LOST":
                        self.reason = reason
                    break
        if not self.observe_progress:
            return
        match = self._frame.match(frame)
        if match is None:
            return
        percent = int(match[1])
        if 0 < percent < 100 and self.first is None:
            self.first = observed
            self.first_percent = percent
        elif percent == 100 and self.first is not None and self.last is None:
            if observed > self.first:
                self.last = observed

    @classmethod
    def _duration_ms(cls, duration: bytes) -> int | None:
        fields = tuple(cls._duration.finditer(duration))
        if b"".join(field[0] for field in fields) != duration:
            return None
        elapsed = math.ceil(sum(float(field[1]) * cls._duration_units_ms[field[2]] for field in fields))
        return elapsed if 0 < elapsed < 2**31 else None

    def drain(self, read_fd):
        # Discard all child output after inspecting a bounded frame in memory.
        with os.fdopen(read_fd, "rb", buffering=0) as pipe:
            pending = b""
            while chunk := pipe.read(4096):
                observed = time.monotonic()
                *frames, pending = re.split(rb"[\r\n]", pending + chunk)
                for frame in frames:
                    self.feed(frame, observed)
                self.feed(pending, observed, complete=False)
                if len(pending) > 4096:
                    pending = b""
            self.feed(pending, time.monotonic())


@dataclass(frozen=True)
class Batch:
    attempt_id: UUID
    size: int
    sha256: str

    def __post_init__(self):
        if not isinstance(self.attempt_id, UUID):
            raise ValueError("Expected an assignment UUID")
        if type(self.size) is not int or not 1 <= self.size <= MAX_BATCH_BYTES:
            raise ValueError("Batch size exceeds the transport profile")
        if not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("Expected a lowercase SHA-256 digest")

    @property
    def filename(self) -> str:
        return f"batch-{self.attempt_id.hex}.bin"


@dataclass(frozen=True)
class RelayProfile:
    endpoint: str
    password: str | None = field(repr=False)
    min_goodput_bps: int
    setup_ms: int
    verify_commit_ms: int
    margin_ms: int
    transport: CrocTransport = field(default="relay", kw_only=True)
    no_compress: bool = field(default=False, kw_only=True)
    # ADR 0003: carry file data only over a verified direct path. Needs the
    # patched Croc from packaging/croc-direct on both peers.
    direct_only: bool = field(default=False, kw_only=True)
    # Paired Nodes share the selected Croc rendezvous as a consented fallback.
    public_relay: bool = field(default=False, kw_only=True)

    def __post_init__(self):
        if self.transport not in ("relay", "derp", "auto"):
            raise ValueError("Expected relay, derp or auto for Croc transport")
        if type(self.no_compress) is not bool:
            raise ValueError("Expected no_compress to be a boolean")
        if type(self.direct_only) is not bool:
            raise ValueError("Expected direct_only to be a boolean")
        if self.direct_only and self.transport != "derp":
            raise ValueError("The direct-only profile requires transport derp")
        host, _, port = self.endpoint.rpartition(":")
        try:
            ipaddress.IPv4Address(host)
        except ipaddress.AddressValueError:
            labels = host.split(".")
            if (
                (self.transport == "relay" and not self.public_relay)
                or len(host) > 253 or labels[-1].isdigit()
                or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label) for label in labels)
            ):
                raise ValueError("Invalid relay or rendezvous host for the Croc profile") from None
        if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
            raise ValueError("Expected a TCP port for the Croc profile")
        public_default = self.password is None and (self.transport != "relay" or self.public_relay)
        if not public_default and (
            not isinstance(self.password, str) or not self.password or "\0" in self.password
        ):
            raise ValueError("Expected a relay password")
        evaluate_lease_budget(
            batch_bytes=1, min_goodput_bps=self.min_goodput_bps,
            remaining_lease_ms=0, remaining_adapter_ms=0,
            remaining_setup_ms=self.setup_ms, verify_commit_ms=self.verify_commit_ms,
            margin_ms=self.margin_ms,
        )


@dataclass(frozen=True)
class ProcessRun:
    pid: int
    started_at: str
    stopped_at: str
    started_monotonic: float
    stopped_monotonic: float
    deadline_monotonic: float
    exit_code: int
    job: JobCleanup
    staging_cleanup_pending: bool = False
    # Legacy field names for Croc progress-bar observations (monotonic seconds).
    # Use only as estimates. They do not identify the first or last payload byte.
    first_byte_monotonic: float | None = None
    last_byte_monotonic: float | None = None
    sha256_done_monotonic: float | None = None
    first_progress_percent: int | None = None
    tailcat_summary: TailcatSummary | None = None
    route_sample: RouteSample | None = None
    setup_ms: int | None = None
    trace: SessionTrace | None = None


class CrocError(RuntimeError):
    def __init__(self, code: str, process: ProcessRun | None = None):
        super().__init__(code)
        self.code = code
        self.process = process
        self.partial_isolated = False
        self.staging_cleanup_pending = False


class TransportAdapter(Protocol):
    async def send(
        self, source: Path, session_code: str, *, batch: Batch,
        timeout: float, lease_deadline: float, remaining_setup_ms: int | None = None,
    ) -> ProcessRun: ...

    async def receive(
        self, destination: Path, session_code: str, *, batch: Batch,
        timeout: float, lease_deadline: float, remaining_setup_ms: int | None = None,
    ) -> ProcessRun: ...


def _check_path(path: Path, *, directory: bool) -> os.stat_result:
    """Check an absolute path inside an adapter-owned or trusted directory tree."""
    if not path.is_absolute() or ".." in path.parts:
        raise CrocError("UNSAFE_PATH")
    for component in (*reversed(path.parents), path):
        info = component.lstat()
        is_directory = directory or component != path
        check_type = stat.S_ISDIR if is_directory else stat.S_ISREG
        if not check_type(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise CrocError("UNSAFE_PATH")
    return info


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _macos_arm64() -> bool:
    return sys.platform == "darwin" and platform.machine() == "arm64"


def direct_only_sha256() -> str | None:
    if sys.platform == "win32":
        return DIRECT_ONLY_WINDOWS_X64_SHA256
    if _macos_arm64():
        return DIRECT_ONLY_DARWIN_ARM64_SHA256
    return None


def child_environment(private: Path) -> dict[str, str]:
    config = private / "config"
    temp = private / "temp"
    config.mkdir(mode=0o700)
    temp.mkdir(mode=0o700)
    return {
        **({"SystemRoot": os.environ["SystemRoot"]} if "SystemRoot" in os.environ else {}),
        "CROC_CONFIG_DIR": str(config),
        "TMPDIR": str(temp),
        "TMP": str(temp),
        "TEMP": str(temp),
    }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _remaining_ms(deadline: float, now: float) -> int:
    return max(0, math.floor((deadline - now) * 1000))


class CrocAdapter:
    """Use a trusted executable and an exclusive, access-controlled staging root.

    The caller supplies a fresh attempt ID and a deadline after authorization and
    holds its transfer slot until this call returns. Supply the estimated setup
    still needed at spawn. If omitted, the adapter reserves the profile's full
    setup budget. Cancel the RX task when the assignment becomes terminal.
    RX delivers a verified file into caller staging for a separate store commit.
    """

    def __init__(self, executable: Path, root: Path, relay: RelayProfile, *, observe_payload=False, measure_route=False):
        self.executable = executable
        self.root = root
        self.relay = relay
        self.observe_payload = observe_payload
        self.measure_route = measure_route
        try:
            _check_path(root, directory=True)
        except OSError as exc:
            raise self._io_error(exc) from None
        self._verify_binary()

    def _expected_binary(self) -> tuple[str, str, tuple[str, ...]]:
        """Return the pinned digest, version and extra flags for this profile."""
        if self.relay.direct_only or self.measure_route:
            if not (digest := direct_only_sha256()):
                raise CrocError("CROC_DIRECT_ONLY_NOT_PINNED")
            flags = ("--direct-only", "--ratatoss-measure", "--ratatoss-multi") if self.measure_route else ("--direct-only",)
            return digest, DIRECT_ONLY_VERSION, flags
        return DARWIN_ARM64_SHA256 if _macos_arm64() else WINDOWS_X64_SHA256, CROC_VERSION, ()

    def _verify_binary(self) -> None:
        windows_binary = sys.platform == "win32" and self.executable.suffix.lower() == ".exe"
        if not (windows_binary or _macos_arm64()):
            raise CrocError("CROC_PLATFORM_UNSUPPORTED")
        digest, version, extra_flags = self._expected_binary()
        try:
            _check_path(self.executable, directory=False)
            if sha256_file(self.executable) != digest:
                raise CrocError("CROC_DIGEST_MISMATCH")
            checks = (
                (("--version",), (f"croc version {version}",)),
                (("--help",), (*COMMON_FLAGS, "--relay", "--yes", "--throttleUpload", *extra_flags)),
                (("send", "--help"), ("--no-local", "--transport")),
                (("relay", "--help"), ("--host", "--ports")),
            )
            with tempfile.TemporaryDirectory(dir=self.root) as directory:
                probe_dir = Path(directory)
                env = child_environment(probe_dir)
                for argv, required in checks:
                    result = subprocess.run(
                        [str(self.executable), *argv], shell=False, cwd=probe_dir, env=env,
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=10,
                    )
                    stdout = result.stdout.decode("utf-8", errors="replace")
                    if argv == ("--version",) and stdout.strip() != required[0]:
                        raise CrocError("CROC_VERSION_MISMATCH")
                    if result.returncode or not all(flag in stdout for flag in required):
                        raise CrocError("CROC_PROBE_FAILED")
        except (OSError, subprocess.TimeoutExpired):
            raise CrocError("CROC_PROBE_FAILED") from None

    def argv(self, role: str, batch: Batch | tuple[Batch, ...]) -> list[str]:
        grouped = isinstance(batch, tuple)
        common = [str(self.executable), *COMMON_FLAGS]
        if self.relay.no_compress:
            common.append("--no-compress")
        if self.relay.transport != "relay":
            common.append("--debug")
        if self.relay.direct_only:
            common.append("--direct-only")
        if grouped:
            common.append("--ratatoss-multi")
        if role == "rx" and self.measure_route:
            common.append("--ratatoss-measure")
        common.extend(("--relay", self.relay.endpoint))
        if role == "tx":
            return [*common, "send", "--no-local", "--transport", self.relay.transport,
                    "batches" if grouped else batch.filename]
        return [*common, "--yes"]

    async def send(
        self, source: Path, session_code: str, *, batch: Batch,
        timeout: float, lease_deadline: float, remaining_setup_ms: int | None = None,
    ) -> ProcessRun:
        return await self._transfer(
            "tx", source, session_code, batch, timeout, lease_deadline, remaining_setup_ms,
        )

    async def receive(
        self, destination: Path, session_code: str, *, batch: Batch,
        timeout: float, lease_deadline: float, remaining_setup_ms: int | None = None,
    ) -> ProcessRun:
        return await self._transfer(
            "rx", destination, session_code, batch, timeout, lease_deadline, remaining_setup_ms,
        )

    async def send_batches(self, items, session_code, *, timeout, lease_deadline):
        return await self._transfer_batches("tx", items, session_code, timeout, lease_deadline)

    async def receive_batches(self, items, session_code, *, timeout, lease_deadline, on_received):
        return await self._transfer_batches("rx", items, session_code, timeout, lease_deadline, on_received)

    async def _transfer_batches(self, role, items, session_code, timeout, lease_deadline, on_received=None):
        batches = tuple(batch for batch, _ in items)
        paths = {batch.filename: (batch, path) for batch, path in items}
        if not 2 <= len(batches) <= MAX_SESSION_BATCHES or len(paths) != len(batches):
            raise ValueError("Expected a bounded group of distinct batch assignments")
        if not session_code or "\0" in session_code:
            raise ValueError("Expected the authorization's Croc session code")
        if not math.isfinite(timeout) or timeout <= 0 or not math.isfinite(lease_deadline):
            raise ValueError("Expected finite transfer deadlines and a positive timeout")
        adapter_deadline = time.monotonic() + timeout
        deadline = min(adapter_deadline, lease_deadline)
        self._check_group_budget(batches, adapter_deadline, lease_deadline)
        try:
            work = self._reserve(role, batches[0])
        except OSError as exc:
            raise self._io_error(exc) from None
        stage = work / "data"
        payloads = stage / "batches"
        completed = set()
        failure = None

        async def checkpoint(name, sample, stopped_at):
            if name in completed:
                return
            try:
                batch, destination = paths[name]
            except KeyError:
                raise CrocError("CORRUPT") from None
            # Croc owns the live receive directory and may reopen a file on
            # restart. Verify a separate inode before handing it to the store.
            snapshot = work / name
            await self._file_work(self._checkpoint_file, payloads / name, snapshot, destination, batch)
            await on_received(batch, sample, stopped_at, policy_verified=True)
            completed.add(name)

        try:
            stage.mkdir(mode=0o700)
            if role == "tx":
                payloads.mkdir(mode=0o700)
            env = child_environment(work) | {"CROC_SECRET": session_code}
            if self.relay.password is not None:
                env["CROC_PASS"] = self.relay.password
            await self._file_work(self._stage_batch_files, role, items, stage, payloads)
            self._check_group_budget(batches, adapter_deadline, lease_deadline)
            process = await self._run(role, batches, stage, env, deadline,
                                      on_complete=checkpoint if role == "rx" else None,
                                      idle_timeout=timeout / len(batches))
            if role == "rx":
                for batch in batches:
                    await checkpoint(batch.filename, None, process.stopped_at)
            return process
        except OSError as exc:
            failure = self._io_error(exc)
            raise failure from None
        except BaseException as exc:
            failure = exc
            raise
        finally:
            if not isinstance(failure, CrocError) or failure.code != "PROCESS_CLEANUP_FAILED":
                try:
                    await self._file_work(self._cleanup_staging, work, quarantine=False)
                except OSError:
                    if isinstance(failure, CrocError):
                        failure.staging_cleanup_pending = True
                    elif failure is None:
                        raise CrocError("STAGING_CLEANUP_FAILED") from None

    def _stage_batch_files(self, role, items, stage, payloads):
        filesystem = stage.stat().st_dev
        for batch, path in items:
            if role == "tx":
                if _check_path(path, directory=False).st_size != batch.size:
                    raise CrocError("CORRUPT")
                payload = payloads / batch.filename
                pinned = True
                try:
                    os.link(path, payload)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    shutil.copyfile(path, payload)
                    pinned = False
                self._check_payload(payload, batch, pinned=pinned)
            elif _check_path(path.parent, directory=True).st_dev != filesystem:
                raise CrocError("STAGING_FILESYSTEM_MISMATCH")
            elif os.path.lexists(path):
                raise CrocError("DESTINATION_EXISTS")

    def _checkpoint_file(self, source, snapshot, destination, batch):
        size = _check_path(source, directory=False).st_size
        if size != batch.size:
            raise CrocError("CORRUPT")
        shutil.copyfile(source, snapshot)
        self._check_payload(snapshot, batch)
        os.link(snapshot, destination)
        snapshot.unlink()

    def _check_group_budget(self, batches, adapter_deadline, lease_deadline):
        now = time.monotonic()
        budget = evaluate_lease_budget(
            batch_bytes=sum(batch.size for batch in batches),
            min_goodput_bps=self.relay.min_goodput_bps,
            remaining_lease_ms=_remaining_ms(lease_deadline, now),
            remaining_adapter_ms=_remaining_ms(adapter_deadline, now),
            remaining_setup_ms=self.relay.setup_ms,
            verify_commit_ms=self.relay.verify_commit_ms * len(batches),
            margin_ms=self.relay.margin_ms,
        )
        if not budget.fits:
            raise CrocError("INSUFFICIENT_LEASE_BUDGET")

    async def _transfer(self, role, path, session_code, batch, timeout, lease_deadline, remaining_setup_ms):
        if not math.isfinite(timeout) or timeout <= 0 or not math.isfinite(lease_deadline):
            raise ValueError("Expected finite transfer deadlines and a positive timeout")
        if not session_code or "\0" in session_code:
            raise ValueError("Expected the authorization's Croc session code")
        adapter_deadline = time.monotonic() + timeout
        deadline = min(adapter_deadline, lease_deadline)
        setup_ms = self.relay.setup_ms if remaining_setup_ms is None else remaining_setup_ms
        self._check_budget(batch, adapter_deadline, lease_deadline, setup_ms)
        try:
            work = self._reserve(role, batch)
        except OSError as exc:
            raise self._io_error(exc) from None

        stage = work / "data"
        payload = stage / batch.filename
        process = None
        failure = None
        delivered = False
        try:
            stage.mkdir(mode=0o700)
            env = child_environment(work) | {"CROC_SECRET": session_code}
            if self.relay.password is not None:
                env["CROC_PASS"] = self.relay.password
            if role == "tx":
                if _check_path(path, directory=False).st_size != batch.size:
                    raise CrocError("CORRUPT")
                shutil.copyfile(path, payload)
                self._check_payload(payload, batch)
            else:
                parent = _check_path(path.parent, directory=True)
                if parent.st_dev != stage.stat().st_dev:
                    raise CrocError("STAGING_FILESYSTEM_MISMATCH")
                if os.path.lexists(path):
                    raise CrocError("DESTINATION_EXISTS")

            self._check_budget(batch, adapter_deadline, lease_deadline, setup_ms)
            process = await self._run(role, batch, stage, env, deadline)
            if role == "rx":
                await self._verify_received(stage, payload, batch)
                process = replace(
                    process,
                    sha256_done_monotonic=time.monotonic(),
                )
                # Dispatch queued cancellation before entering the atomic handoff.
                await asyncio.sleep(0)
                if time.monotonic() >= deadline:
                    raise CrocError("TRANSPORT_TIMEOUT")
                os.link(payload, path)
                delivered = True
        except (OSError, CrocError, asyncio.CancelledError) as exc:
            failure = self._io_error(exc) if isinstance(exc, OSError) else exc
            if isinstance(failure, CrocError) and failure.process is None:
                failure.process = process
            if failure is exc:
                raise
            raise failure from None
        finally:
            # A failed stop leaves the reserved staging untouched for recovery.
            if isinstance(failure, CrocError) and failure.code == "PROCESS_CLEANUP_FAILED":
                failure.staging_cleanup_pending = True
            else:
                try:
                    isolated = self._cleanup_staging(work, quarantine=role == "rx" and failure is not None)
                    if isinstance(failure, CrocError):
                        failure.partial_isolated = isolated
                except OSError:
                    if delivered:
                        process = replace(process, staging_cleanup_pending=True)
                    elif isinstance(failure, CrocError):
                        failure.staging_cleanup_pending = True
                    else:
                        raise CrocError("STAGING_CLEANUP_FAILED", process) from None
        return process

    async def _verify_received(self, stage, payload, batch):
        def verify_and_flush():
            self._check_receive_directory(stage, batch)
            self._check_payload(payload, batch)
            with payload.open("r+b") as stream:
                os.fsync(stream.fileno())

        await self._file_work(verify_and_flush)

    @staticmethod
    async def _file_work(operation, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Hold staging until the file operation closes all handles.
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError:
                    continue
            if not task.cancelled():
                task.exception()
            raise

    @staticmethod
    def _cleanup_staging(work, *, quarantine):
        stage = work / "data"
        isolated = False
        deadline = time.monotonic() + 1
        while True:
            try:
                if quarantine and stage.is_dir() and any(stage.iterdir()):
                    stage.rename(work / "quarantine")
                    isolated = True
                for name in ("data", "config", "temp"):
                    directory = work / name
                    if directory.exists():
                        shutil.rmtree(directory)
                return isolated
            except OSError as exc:
                # On Windows, a closed process can leave a handle in rundown briefly.
                if getattr(exc, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)

    def _reserve(self, role, batch):
        assignment = self.root / batch.attempt_id.hex
        assignment.mkdir(mode=0o700, exist_ok=True)
        _check_path(assignment, directory=True)
        work = assignment / role
        try:
            work.mkdir(mode=0o700)
        except FileExistsError:
            raise CrocError("ATTEMPT_ALREADY_USED") from None
        return work

    def _check_budget(self, batch, adapter_deadline, lease_deadline, remaining_setup_ms):
        now = time.monotonic()
        budget = evaluate_lease_budget(
            batch_bytes=batch.size, min_goodput_bps=self.relay.min_goodput_bps,
            remaining_lease_ms=_remaining_ms(lease_deadline, now),
            remaining_adapter_ms=_remaining_ms(adapter_deadline, now),
            remaining_setup_ms=remaining_setup_ms, verify_commit_ms=self.relay.verify_commit_ms,
            margin_ms=self.relay.margin_ms,
        )
        if not budget.fits:
            raise CrocError("INSUFFICIENT_LEASE_BUDGET")

    @staticmethod
    def _check_payload(path, batch, *, pinned=False):
        try:
            info = _check_path(path, directory=False)
        except (FileNotFoundError, CrocError):
            raise CrocError("CORRUPT") from None
        if (not pinned and info.st_nlink != 1) or info.st_size != batch.size or sha256_file(path) != batch.sha256:
            raise CrocError("CORRUPT")

    @staticmethod
    def _check_receive_directory(stage, batch, *, running=False, failed=False):
        grouped = isinstance(batch, tuple)
        batches = batch if grouped else (batch,)
        if grouped:
            for entry in stage.iterdir():
                if entry.name == "batches" or running and re.fullmatch(r"\.croc-bundle-probe-[0-9a-f]{24}", entry.name):
                    try:
                        _check_path(entry, directory=True)
                    except FileNotFoundError:
                        continue
                else:
                    raise CrocError("CORRUPT")
            stage = stage / "batches"
            if not stage.exists() and (running or failed):
                return
            _check_path(stage, directory=True)
        by_name = {item.filename: item for item in batches}
        for path in stage.iterdir():
            # v11.6.5 briefly probes hardlinks in these directories on receive.
            if running and re.fullmatch(r"\.croc-bundle-probe-[0-9a-f]{24}", path.name):
                try:
                    _check_path(path, directory=True)
                except FileNotFoundError:
                    pass
                continue
            expected = by_name.get(path.name)
            if expected is None:
                raise CrocError("CORRUPT")
            try:
                info = _check_path(path, directory=False)
            except FileNotFoundError:
                continue
            # Windows may omit the link count while Croc holds the write handle.
            if info.st_nlink > 1 or info.st_size > expected.size:
                raise CrocError("CORRUPT")

    async def _run(self, role, batch, stage, env, deadline, *, on_complete=None, idle_timeout=None):
        started = time.monotonic()
        started_at = _utc_now()
        observe_progress = role == "rx" and self.observe_payload
        observe_tailcat = self.relay.transport != "relay"
        observe_measurement = role == "rx" and self.measure_route
        output = _PayloadProgress(observe_progress=observe_progress, observe_tailcat=observe_tailcat,
                                  observe_measurement=observe_measurement, observe_batches=on_complete is not None,
                                  rendezvous=self.relay.endpoint, started=started)
        # Only RX sees Croc's first decrypted byte, before it writes to disk.
        first_byte_trace = output.trace if self.relay.direct_only and role == "rx" else None

        # Allow two intervals for rendezvous and the first verified batch.
        run_deadline = deadline
        if on_complete is not None and idle_timeout is not None:
            run_deadline = min(deadline, started + 2 * idle_timeout)

        async def drain_batches():
            nonlocal run_deadline
            if on_complete is None:
                return
            if self.relay.direct_only and output.relay_payload_detected:
                raise CrocError("RELAY_PAYLOAD_DETECTED")
            while True:
                try:
                    name, sample, observed_at, policy_verified = output.completed.get_nowait()
                except Empty:
                    return
                if not self.relay.direct_only or policy_verified:
                    await on_complete(name, sample, observed_at)
                    if idle_timeout is not None:
                        run_deadline = min(deadline, time.monotonic() + idle_timeout)

        reader = None
        try:
            argv = self.argv(role, batch)
            read_fd, write_fd = os.pipe()
            try:
                with os.fdopen(write_fd, "wb", buffering=0) as pipe:
                    child = start_croc_child(argv, cwd=stage, env=env, stdout=pipe, stderr=pipe)
            except BaseException:
                os.close(read_fd)
                raise
            reader = threading.Thread(target=output.drain, args=(read_fd,), daemon=True)
            reader.start()
        except OSError:
            raise CrocError("CROC_SPAWN_FAILED") from None
        exit_code = None
        error = None
        cancelled = False
        try:
            while time.monotonic() < run_deadline:
                exit_code = child.poll()
                if role == "rx":
                    self._check_receive_directory(stage, batch, running=exit_code is None,
                                                  failed=exit_code not in (None, 0))
                if exit_code is not None:
                    break
                await drain_batches()
                now = time.monotonic()
                if first_byte_trace is not None and now < run_deadline and first_byte_trace.first_byte_timed_out(now):
                    output.reason = "DIRECT_PATH_LOST"
                    break
                await asyncio.sleep(min(0.025, max(0, run_deadline - now)))
            if exit_code is None:
                error = CrocError("TRANSPORT_TIMEOUT")
            elif exit_code:
                error = CrocError("CROC_EXIT_NONZERO")
        except CrocError as exc:
            error = exc
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            try:
                cleanup = child.stop()
            except OSError:
                raise CrocError("PROCESS_CLEANUP_FAILED") from None
            finally:
                if reader is not None:
                    reader.join(timeout=1)
                if cancelled:
                    # A withdrawn lease still leaves this side's half of the session.
                    self._try_log_session(role, batch, output, CrocError("CANCELLED"), time.monotonic())
        if not self.relay.direct_only or not output.relay_payload_detected:
            await drain_batches()
        result = ProcessRun(
            child.pid, started_at, _utc_now(), started, time.monotonic(), deadline, cleanup.exit_code, cleanup,
            first_byte_monotonic=output.first,
            last_byte_monotonic=output.last,
            first_progress_percent=output.first_percent,
            tailcat_summary=output.tailcat,
            route_sample=output.route_sample,
            setup_ms=output.setup_ms,
            trace=output.trace,
        )
        if self.relay.direct_only:
            error = self._direct_only_outcome(error, output)
        if (error is not None and error.code in ("CROC_EXIT_NONZERO", "TRANSPORT_TIMEOUT")
                and output.rendezvous_unreachable):
            error = CrocError("CROC_RENDEZVOUS_UNREACHABLE")
        self._try_log_session(role, batch, output, error, result.stopped_monotonic)
        if error:
            error.process = result
            raise error
        return result

    @classmethod
    def _try_log_session(cls, *record):
        try:
            cls._log_session(*record)
        except Exception:  # A diagnostic record must never change the transfer outcome.
            SESSION_LOGGER.warning("direct session record skipped")

    @staticmethod
    def _log_session(role, batch, output, error, stopped):
        """Write one record per Tailcat session so both ends can be matched (#181).

        The session is named by the first assignment ID prefix, which both ends share.
        """
        trace = output.trace
        if trace is None:
            return
        if output.rendezvous_unreachable:
            trace.failed.setdefault("rendezvous", trace._offset(stopped))
        trace.counters(output.tailcat)
        first = batch[0] if isinstance(batch, tuple) else batch
        session = first.attempt_id.hex[:8]
        code = getattr(error, "code", None)
        outcome = "OK" if error is None else (code if isinstance(code, str) and _SAFE_CODE.fullmatch(code)
                                              else "UNKNOWN")
        end_ms = trace._offset(stopped)
        SESSION_LOGGER.log(logging.INFO if error is None else logging.WARNING, "%s",
                           trace.record(role.upper(), session, outcome, end_ms))

    @staticmethod
    def _direct_only_outcome(error, output):
        """Name the observed reason, and never accept a run that used a relay."""
        summary = output.tailcat
        if output.relay_payload_detected:
            return CrocError("RELAY_PAYLOAD_DETECTED")
        if output.reason == "DIRECT_PATH_LOST":
            return CrocError("DIRECT_PATH_LOST")
        if error is not None:
            if output.reason is not None and error.code in ("CROC_EXIT_NONZERO", "TRANSPORT_TIMEOUT"):
                return CrocError(output.reason)
            return error
        if summary is None or summary.direct_only is not True or summary.derp_data_bytes != 0:
            return CrocError("DIRECT_PATH_UNAVAILABLE")
        return None

    @staticmethod
    def _io_error(exc: OSError) -> CrocError:
        if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112:
            return CrocError("NO_SPACE")
        if isinstance(exc, FileExistsError):
            return CrocError("DESTINATION_EXISTS")
        return CrocError("STAGING_IO_FAILED")
