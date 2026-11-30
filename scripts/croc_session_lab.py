"""Compare one batch per Croc session with a grouped session on one Windows host."""

import argparse
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import random
import re
import secrets
import subprocess
import threading
import time

from ratatoss._croc_process import WindowsChild
from ratatoss.transport import (
    COMMON_FLAGS, DIRECT_ONLY_VERSION, DIRECT_ONLY_WINDOWS_X64_SHA256, RelayProfile,
    _PayloadProgress, child_environment, sha256_file,
)
from scripts.croc_smoke import HOST, PORTS, new_code, wait_for_relay


VERSION = "11.6.7"
WINDOWS_X64_SHA256 = "03f6ea3334979d9112d5f4dcaa618e82d0c42e24357ac3e3bef35e9328cf5284"
BATCH_BYTES = 8 * 1024 * 1024
UPLOAD_LIMIT = "2M"
START_GAP_S = 0.75
TIMEOUT_S = 40
FILENAMES = ("batch-0.bin", "batch-1.bin")
FILE_CLOSED = re.compile(rb"Successful closing (?:[^\r\n]*[\\/])?(batch-[01]\.bin)(?=\s|\x1b|$)")


def offset_ms(start, event):
    return round((event - start) * 1000, 1)


def start_observed_peer(argv, area, env, events=None, *, tailcat=False):
    output = _PayloadProgress(observe_progress=False, observe_tailcat=tailcat)

    def observe(pipe):
        with pipe:
            for line in iter(lambda: pipe.readline(32768), b""):
                observed = time.monotonic()
                output.feed(line, observed)
                if events is not None and (match := FILE_CLOSED.search(line)):
                    events.setdefault(match[1].decode("ascii"), observed)

    read_fd, write_fd = os.pipe()
    reader = os.fdopen(read_fd, "rb")
    try:
        with os.fdopen(write_fd, "wb", buffering=0) as writer:
            child = WindowsChild(argv, cwd=area, env=env, stdout=writer, stderr=writer)
    except BaseException:
        reader.close()
        raise
    thread = threading.Thread(target=observe, args=(reader,), daemon=True)
    thread.start()
    return child, thread, output


def run_session(binary, area, expected, code, profile, experiment_start, *, interrupt_after=None):
    """Hash at Croc's close marker for measurement and again after process exit."""
    send_dir, receive_dir = area / "send", area / "receive"
    send_dir.mkdir(parents=True)
    receive_dir.mkdir()
    for name, data in expected.items():
        (send_dir / name).write_bytes(data[0])

    env = {"CROC_SECRET": code}
    if profile.password is not None:
        env["CROC_PASS"] = profile.password
    common = [str(binary), *COMMON_FLAGS, "--no-compress", "--relay", profile.endpoint]
    if profile.direct_only:
        common.extend(("--direct-only", "--debug"))
    receive_debug = () if profile.direct_only else ("--debug",)
    close_events, verified, process_cleanup = {}, {}, {}
    interrupted_ms = None
    started = time.monotonic()
    deadline = started + TIMEOUT_S
    with ExitStack() as cleanup:
        tx, tx_reader, tx_output = start_observed_peer(
            [*common, "--throttleUpload", UPLOAD_LIMIT, "send", "--no-local",
             "--transport", profile.transport, *expected],
            send_dir, child_environment(send_dir) | env, tailcat=profile.direct_only,
        )
        cleanup.callback(tx_reader.join, 2)
        cleanup.callback(lambda: process_cleanup.update(tx=asdict(tx.stop())))
        time.sleep(START_GAP_S)
        rx, reader, rx_output = start_observed_peer(
            [*common, *receive_debug, "--yes", "--out", str(receive_dir)],
            receive_dir, child_environment(receive_dir) | env, close_events, tailcat=profile.direct_only,
        )
        cleanup.callback(reader.join, 2)
        cleanup.callback(lambda: process_cleanup.update(rx=asdict(rx.stop())))

        def verify_closed_files():
            for name, at in close_events.copy().items():
                if name in expected and name not in verified:
                    path = receive_dir / name
                    digest = sha256_file(path) if path.is_file() else None
                    verified[name] = {
                        "close_marker_ms": offset_ms(experiment_start, at),
                        "hash_observed_ms": offset_ms(experiment_start, time.monotonic()),
                        "hash_matches": digest == expected[name][1],
                        "receiver_alive_at_hash": rx.poll() is None,
                    }

        while time.monotonic() < deadline:
            verify_closed_files()
            observed = verified.get(interrupt_after)
            if observed and observed["hash_matches"] and rx.poll() is None:
                interrupted_ms = offset_ms(experiment_start, time.monotonic())
                break
            tx_exit, rx_exit = tx.poll(), rx.poll()
            if tx_exit is not None and rx_exit is not None:
                reader.join(timeout=2)
                verify_closed_files()
                break
            time.sleep(0.02)
        tx_exit, rx_exit = tx.poll(), rx.poll()

    ended = time.monotonic()
    direct_evidence = None
    if profile.direct_only:
        direct_evidence = {
            name: {"summary": asdict(output.tailcat) if output.tailcat else None,
                   "relay_payload_detected": output.relay_payload_detected, "reason": output.reason}
            for name, output in (("tx", tx_output), ("rx", rx_output))
        }
    direct_verified = not profile.direct_only or all(
        output.tailcat is not None and output.tailcat.direct_only is True
        and output.tailcat.derp_data_bytes == 0 and not output.relay_payload_detected
        for output in (tx_output, rx_output)
    )

    for name, (_, expected_digest) in expected.items():
        path = receive_dir / name
        observed_digest = sha256_file(path) if path.is_file() else None
        verified.setdefault(name, {}).update({
            "sha256_after_exit": observed_digest,
            "hash_matches_after_exit": observed_digest == expected_digest,
            "hash_after_exit_ms": offset_ms(experiment_start, time.monotonic()),
        })
    if interrupted_ms is not None:
        status = "interrupted"
    elif tx_exit == rx_exit == 0 and direct_verified and all(
            batch["hash_matches_after_exit"] for batch in verified.values()):
        status = "pass"
    elif tx_exit is None or rx_exit is None:
        status = "timeout"
    else:
        status = "fail"
    return {
        "started_ms": offset_ms(experiment_start, started),
        "processes_ended_ms": offset_ms(experiment_start, ended),
        "tx_exit": tx_exit,
        "rx_exit": rx_exit,
        "status": status,
        "interrupted_ms": interrupted_ms,
        "process_cleanup": process_cleanup,
        "direct_evidence": direct_evidence,
        "batches": verified,
    }


def run_comparison(binary, area, repeats, interrupt, *, rendezvous=None):
    generator = random.Random(89)
    fixtures = {}
    for name in FILENAMES:
        payload = generator.randbytes(BATCH_BYTES)
        fixture = area / name
        fixture.write_bytes(payload)
        fixtures[name] = (payload, sha256_file(fixture))

    profile = RelayProfile(
        rendezvous or f"{HOST}:{PORTS[0]}", None if rendezvous else secrets.token_hex(16),
        1, 0, 0, 0, transport="derp" if rendezvous else "relay", direct_only=bool(rendezvous),
    )
    runs, rooms = [], set()
    recovery = None
    with ExitStack() as cleanup:
        if rendezvous is None:
            relay_area = area / "relay"
            relay_area.mkdir()
            relay = WindowsChild(
                [str(binary), *COMMON_FLAGS, "relay", "--host", HOST, "--ports", ",".join(map(str, PORTS))],
                cwd=relay_area, env=child_environment(relay_area) | {"CROC_PASS": profile.password},
            )
            cleanup.callback(relay.stop)
            wait_for_relay(relay)
        for repeat in range(repeats):
            modes = ("separate", "grouped") if repeat % 2 == 0 else ("grouped", "separate")
            for mode in modes:
                groups = [{name: fixtures[name]} for name in FILENAMES] if mode == "separate" else [fixtures]
                experiment_start = time.monotonic()
                sessions = []
                for index, group in enumerate(groups):
                    session_area = area / f"run-{repeat + 1}-{mode}" / f"session-{index + 1}"
                    sessions.append(run_session(binary, session_area, group, new_code(rooms), profile, experiment_start))
                runs.append({"repeat": repeat + 1, "mode": mode, "sessions": sessions})
        if interrupt:
            recovery_start = time.monotonic()
            fault_area = area / "grouped-interrupted"
            first, second = FILENAMES
            stopped = run_session(binary, fault_area, fixtures, new_code(rooms), profile, recovery_start,
                                  interrupt_after=first)
            recovery = {"first_session": stopped, "retry_session": None, "status": "fail"}
            if (stopped["status"] == "interrupted" and stopped["batches"][first]["hash_matches_after_exit"]
                    and not stopped["batches"][second]["hash_matches_after_exit"]):
                retry = run_session(binary, area / "retry-missing", {second: fixtures[second]}, new_code(rooms),
                                    profile, recovery_start)
                recovery["retry_session"] = retry
                recovery["first_hash_matches_after_retry"] = sha256_file(fault_area / "receive" / first) == fixtures[first][1]
                if retry["status"] == "pass" and recovery["first_hash_matches_after_retry"]:
                    recovery["status"] = "pass"
    return {
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "os": platform.platform(),
        "croc_version": DIRECT_ONLY_VERSION if rendezvous else VERSION,
        "croc_sha256": DIRECT_ONLY_WINDOWS_X64_SHA256 if rendezvous else WINDOWS_X64_SHA256,
        "profile": {"topology": "one Windows host", "endpoint": profile.endpoint, "transport": profile.transport,
                    "direct_only": profile.direct_only, "compression": False, "upload_limit": UPLOAD_LIMIT,
                    "start_gap_s": START_GAP_S, "timeout_s": TIMEOUT_S},
        "fixture": {name: {"bytes": BATCH_BYTES, "sha256": value[1]} for name, value in fixtures.items()},
        "runs": runs,
        "interruption_and_retry": recovery,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--croc", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--interrupt", action="store_true", help="Stop a grouped session after the first verified file")
    parser.add_argument("--direct-only", action="store_true", help="require a pinned direct-only Croc build")
    parser.add_argument("--rendezvous", help="approved host:port for the direct-only case")
    args = parser.parse_args()
    if not 1 <= args.repeats <= 10:
        parser.error("--repeats must be between 1 and 10")
    if args.direct_only != bool(args.rendezvous):
        parser.error("--direct-only and --rendezvous must be used together")
    binary, area = args.croc.resolve(strict=True), args.work.resolve()
    expected_hash = DIRECT_ONLY_WINDOWS_X64_SHA256 if args.direct_only else WINDOWS_X64_SHA256
    expected_version = DIRECT_ONLY_VERSION if args.direct_only else VERSION
    if sha256_file(binary) != expected_hash:
        parser.error("unexpected Croc binary SHA-256")
    version = subprocess.run([str(binary), "--version"], capture_output=True, check=True, timeout=15)
    if version.stdout.decode("utf-8").strip().split()[-1] != expected_version:
        parser.error("unexpected Croc version")
    area.mkdir(parents=True, exist_ok=True)
    if any(area.iterdir()):
        parser.error("--work must be an empty directory")
    with args.report.open("x", encoding="utf-8") as report_file:
        report = run_comparison(binary, area, args.repeats, args.interrupt, rendezvous=args.rendezvous)
        json.dump(report, report_file, indent=2)
        report_file.write("\n")
    failed = any(session["status"] != "pass" for run in report["runs"] for session in run["sessions"])
    recovery = report["interruption_and_retry"]
    return int(failed or (recovery is not None and recovery["status"] != "pass"))


if __name__ == "__main__":
    raise SystemExit(main())
