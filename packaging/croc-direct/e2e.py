"""End-to-end checks of the direct-only Croc build on one Linux host.

Each case runs a sender and a receiver with a fresh session code through the
public rendezvous, then checks exit codes, SHA-256 and the Tailcat summary.
Raw Croc output carries the session code, so only parsed fields are reported.

    python packaging/croc-direct/e2e.py --croc <linux binary> --work <empty dir> --report <json>

Cases:
- direct: both peers direct-only. The file arrives and no WireGuard byte goes to DERP.
- direct-group: two batches arrive in one direct-only session and report individual measurements.
- no-direct-path: the receiver cannot use direct UDP. The transfer fails, the
  receiver has no file, both peers report their relay counters with zero
  WireGuard bytes on DERP, and packets were withheld from the relay.
- relay-baseline: same network limit without direct-only. Croc delivers over
  DERP and the counter shows those bytes, which proves it measures relay payload.
- unsupported-peer: only the sender asks for direct-only. The sender stops at
  the handshake with "direct-only unsupported by peer".
"""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
import re
import secrets
import string
import subprocess
import threading
import time
from pathlib import Path

RENDEZVOUS = "1.getcroc.com:9009"
FIXTURE_BYTES = 16 * 1024 * 1024
TIMEOUT_S = 120
SUMMARY = re.compile(
    r"Tailcat transport summary: path=(\w+) streams=(\d+) setup=\S+ sent=(\d+) received=(\d+) "
    r"derp_data_bytes=(\d+) relay_blocked_packets=(\d+) direct_only=(true|false)"
)
FAMILY = re.compile(r"Tailcat transport: path=direct family=(v4|v6)\b")
COUNTERS = re.compile(
    r"Tailcat relay counters: derp_data_bytes=(\d+) relay_blocked_packets=(\d+) direct_only=(true|false)"
)
MARKERS = {
    "reconnect": re.compile(r"reconnect attempt [1-9][0-9]* after"),
    "unsupported_peer": "direct-only unsupported by peer",
    "direct_path_lost": "Tailcat transport: direct path lost",
    "tailcat_failed": re.compile(r"Tailcat [a-z ]+ failed"),
}
BATCH_MARKER = re.compile(r"^Ratatoss RX batch: name=(batch-[0-9a-f]{32}\.bin) kind=(lan|wan) elapsed_ns=([0-9]{1,19}) direct_only=true derp_data_bytes=0$")
CASES = {
    "direct-group": {"tx": True, "rx": True, "rx_env": {}},
    "direct": {"tx": True, "rx": True, "rx_env": {}},
    "mid-transfer-loss": {"tx": True, "rx": True, "rx_env": {}},
    "no-direct-path": {"tx": True, "rx": True, "rx_env": {"TS_DEBUG_NEVER_DIRECT_UDP": "true"}},
    "relay-baseline": {"tx": False, "rx": False, "rx_env": {"TS_DEBUG_NEVER_DIRECT_UDP": "true"}},
    "unsupported-peer": {"tx": True, "rx": False, "rx_env": {}},
}


def session_code() -> str:
    room = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(4))
    return f"{room}-{secrets.token_hex(16)}"


class Peer:
    """Run one Croc process and keep only structured facts from its output."""

    def __init__(self, argv: list[str], cwd: Path, env: dict):
        self.summary = None
        self.counters = None
        self.families = set()
        self.max_derp_bytes = 0
        self.markers = set()
        self.measured_batches = set()
        self.process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for raw in iter(self.process.stdout.readline, b""):
            for line in re.split(r"[\r\n]", raw.decode("utf-8", errors="replace")):
                if match := SUMMARY.search(line):
                    path, streams, sent, received, derp, blocked, enabled = match.groups()
                    self.max_derp_bytes = max(self.max_derp_bytes, int(derp))
                    self.summary = {"path": path, "streams": int(streams), "sent": int(sent),
                                    "received": int(received), "derp_data_bytes": int(derp),
                                    "relay_blocked_packets": int(blocked), "direct_only": enabled == "true"}
                if match := FAMILY.search(line):
                    self.families.add(match[1])
                if match := COUNTERS.search(line):
                    derp, blocked, enabled = match.groups()
                    self.max_derp_bytes = max(self.max_derp_bytes, int(derp))
                    self.counters = {"derp_data_bytes": int(derp), "relay_blocked_packets": int(blocked),
                                     "direct_only": enabled == "true"}
                if (batch := BATCH_MARKER.fullmatch(line)) and int(batch[3]) > 0:
                    self.measured_batches.add(batch[1])
                for name, marker in MARKERS.items():
                    if (marker.search(line) if isinstance(marker, re.Pattern) else marker in line):
                        self.markers.add(name)

    def wait(self, deadline: float) -> int | None:
        try:
            return self.process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            return None
        finally:
            self.reader.join(timeout=5)

    def report(self, exit_code):
        # The bundle summary carries the counters when streams opened. Otherwise
        # Croc logs them when Tailcat setup fails.
        counters = self.counters
        if self.summary is not None:
            counters = {key: self.summary[key] for key in ("derp_data_bytes", "relay_blocked_packets",
                                                           "direct_only")}
        if counters is not None:
            counters = dict(counters, derp_data_bytes=self.max_derp_bytes)
        return {"exit_code": exit_code, "summary": self.summary, "counters": counters,
                "families": sorted(self.families),
                "markers": sorted(self.markers)}


def udp_ports(pid: int) -> set[int]:
    """Find just this peer's bound UDP socket ports in its Linux network namespace."""
    proc = Path(f"/proc/{pid}")
    sockets = set()
    for fd in (proc / "fd").iterdir():
        try:
            sockets.add(os.readlink(fd))
        except FileNotFoundError:
            continue
    ports = set()
    for family in ("udp", "udp6"):
        for line in (proc / "net" / family).read_text().splitlines()[1:]:
            fields = line.split()
            if f"socket:[{fields[9]}]" in sockets:
                ports.add(int(fields[1].split(":")[1], 16))
    return ports


def interrupt_udp(rx: Peer, received: Path, fixture: Path, deadline: float, cleanup: ExitStack) -> bool:
    # Croc preallocates the file. Match fixture bytes to prove payload was received.
    with fixture.open("rb") as stream:
        prefix = stream.read(4096)
    while time.monotonic() < deadline and rx.process.poll() is None:
        if received.is_file():
            with received.open("rb") as stream:
                if stream.read(len(prefix)) == prefix:
                    break
        time.sleep(0.05)
    else:
        return False
    ports = udp_ports(rx.process.pid)
    for port in sorted(ports):
        for tool in ("iptables", "ip6tables"):
            command = ["sudo", "-n", tool, "-w"]
            rule = ["OUTPUT", "-p", "udp", "--sport", str(port), "-m", "owner",
                    "--uid-owner", str(os.getuid()), "-j", "DROP"]
            subprocess.run([*command, "-I", *rule], check=True)
            cleanup.callback(subprocess.run, [*command, "-D", *rule], check=True)
    return bool(ports)


def run_case(name: str, case: dict, croc: Path, fixture: Path, work: Path) -> dict:
    area = work / name
    send_dir, receive_dir = area / "send", area / "receive"
    send_dir.mkdir(parents=True)
    receive_dir.mkdir()
    grouped = name == "direct-group"
    payload = fixture.name
    batch_names = ()
    if grouped:
        payload = "batches"
        (send_dir / payload).mkdir()
        batch_names = tuple(f"batch-{index:032x}.bin" for index in range(2))
        for batch_name in batch_names:
            shutil_copy(fixture, send_dir / payload / batch_name)
    else:
        shutil_copy(fixture, send_dir / payload)
    code = session_code()
    common = [str(croc), "--debug", "--no-update-check", "--disable-clipboard", "--relay", RENDEZVOUS]
    base_env = {"PATH": os.environ.get("PATH", ""), "HOME": str(area), "CROC_SECRET": code}
    if grouped:
        common.append("--ratatoss-multi")
    if name == "mid-transfer-loss":
        common.extend(["--throttleUpload", "512K"])
    tx_argv = [*common, *(["--direct-only"] if case["tx"] else []),
               "send", "--no-local", "--transport", "derp", payload]
    rx_argv = [*common, *(["--direct-only"] if case["rx"] else []),
               *(["--ratatoss-measure"] if grouped else []), "--yes", "--out", str(receive_dir)]
    started = time.monotonic()
    tx = Peer(tx_argv, send_dir, {**base_env, "CROC_CONFIG_DIR": str(area / "tx-config")})
    time.sleep(2)
    rx = Peer(rx_argv, receive_dir, {**base_env, "CROC_CONFIG_DIR": str(area / "rx-config"), **case["rx_env"]})
    deadline = started + TIMEOUT_S
    received = receive_dir / fixture.name
    with ExitStack() as cleanup:
        try:
            interrupted = name == "mid-transfer-loss" and interrupt_udp(rx, received, fixture, deadline, cleanup)
            rx_exit, tx_exit = rx.wait(deadline), tx.wait(deadline)
        finally:
            for peer in (tx, rx):
                if peer.process.poll() is None:
                    peer.wait(time.monotonic())
    result = {
        "case": name, "seconds": round(time.monotonic() - started, 1),
        "tx": tx.report(tx_exit), "rx": rx.report(rx_exit),
        "received_sha256": sha256(received) if received.is_file() else None,
    }
    if name == "mid-transfer-loss":
        result["udp_cut_after_payload"] = interrupted
    digest = sha256(fixture)
    if grouped:
        result["batch_sha256"] = []
        for batch_name in batch_names:
            batch = receive_dir / payload / batch_name
            result["batch_sha256"].append(sha256(batch) if batch.is_file() else None)
        result["batches_measured"] = len(rx.measured_batches & set(batch_names))
    result["checks"] = expectations(name, result, digest)
    result["status"] = "pass" if all(result["checks"].values()) else "fail"
    return result


def expectations(name: str, result: dict, digest: str) -> dict[str, bool]:
    tx, rx = result["tx"], result["rx"]
    no_relay_bytes = all(side["summary"] is None or side["summary"]["derp_data_bytes"] == 0 for side in (tx, rx))
    if name in ("direct", "direct-group"):
        checks = {
            "both_exit_zero": tx["exit_code"] == 0 and rx["exit_code"] == 0,
            "sha256_matches": (result["batch_sha256"] == [digest, digest] if name == "direct-group"
                               else result["received_sha256"] == digest),
            "summaries_present": tx["summary"] is not None and rx["summary"] is not None,
            "path_direct": all(side["summary"] and side["summary"]["path"] == "direct" for side in (tx, rx)),
            "zero_relay_bytes": no_relay_bytes,
            "direct_only_enabled": all(side["summary"] and side["summary"]["direct_only"] for side in (tx, rx)),
            "family_reported": all(side["families"] for side in (tx, rx)),
        }
        if name == "direct-group":
            checks["both_batches_measured"] = result["batches_measured"] == 2
        return checks
    if name == "mid-transfer-loss":
        return {
            "udp_cut_after_payload": result["udp_cut_after_payload"],
            "both_failed_without_timeout": all(side["exit_code"] not in (None, 0) for side in (tx, rx)),
            "direct_path_lost": any("direct_path_lost" in side["markers"] for side in (tx, rx)),
            "no_reconnect": all("reconnect" not in side["markers"] for side in (tx, rx)),
            "no_complete_file": result["received_sha256"] != digest,
            "zero_relay_bytes": all(side["counters"] and side["counters"]["direct_only"]
                                    and side["counters"]["derp_data_bytes"] == 0 for side in (tx, rx)),
        }
    if name == "no-direct-path":
        counters = [side["counters"] for side in (tx, rx)]
        return {
            "transfer_failed": tx["exit_code"] != 0 or rx["exit_code"] != 0,
            "no_complete_file": result["received_sha256"] != digest,
            "counters_reported": all(item is not None and item["direct_only"] for item in counters),
            "zero_relay_bytes": all(item is not None and item["derp_data_bytes"] == 0 for item in counters),
            "packets_withheld": any(item is not None and item["relay_blocked_packets"] > 0 for item in counters),
        }
    if name == "relay-baseline":
        return {
            "both_exit_zero": tx["exit_code"] == 0 and rx["exit_code"] == 0,
            "sha256_matches": result["received_sha256"] == digest,
            "relay_bytes_counted": any(side["summary"] and side["summary"]["derp_data_bytes"] > 0
                                       for side in (tx, rx)),
        }
    return {
        "sender_refused": tx["exit_code"] != 0 and "unsupported_peer" in tx["markers"],
        "no_file": result["received_sha256"] is None,
    }


def shutil_copy(source: Path, destination: Path) -> None:
    with source.open("rb") as incoming, destination.open("xb") as outgoing:
        while block := incoming.read(1 << 20):
            outgoing.write(block)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--croc", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--case", choices=sorted(CASES), action="append",
                        help="Run only these cases. Defaults to all.")
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()):
        raise SystemExit("--work must be an empty directory")
    fixture = work / "fixture.bin"
    with fixture.open("xb") as stream:
        stream.write(os.urandom(FIXTURE_BYTES))
    results = [run_case(name, CASES[name], args.croc.resolve(), fixture, work)
               for name in (args.case or CASES)]
    report = {"rendezvous": RENDEZVOUS, "fixture_bytes": FIXTURE_BYTES, "cases": results}
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if all(result["status"] == "pass" for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
