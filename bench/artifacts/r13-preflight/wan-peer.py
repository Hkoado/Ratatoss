"""Run one physical endpoint of the direct-only lab and emit a redacted report."""

import argparse
import getpass
import importlib.util
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
E2E = ROOT / "packaging" / "croc-direct" / "e2e.py"
SPEC = importlib.util.spec_from_file_location("croc_direct_e2e", E2E)
CHECK = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CHECK)
CHECK.MARKERS.update(
    rendezvous_connected=re.compile(r"\bconnected to 1\.getcroc\.com:9009\b"),
    pake_confirmed="PAKE key confirmation succeeded",
    pake_confirmation_failed=re.compile(r"\b(?:recipient|sender) PAKE confirmation failed\b"),
)

VERSION = "croc version 11.6.5-ratatoss.direct.1"
FIXTURE = "a-32mib.bin"
FIXTURE_BYTES = 32 * 1024 * 1024
FIXTURE_HASH = "25716462de562377f7c3b37dc26507d5cce2d66338af3cc3b415b956b4c2ec8a"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("tx", "rx"))
    parser.add_argument("--croc", required=True, type=Path)
    parser.add_argument("--croc-sha256", required=True)
    parser.add_argument("--work", required=True, type=Path, help="New private directory for this attempt")
    parser.add_argument("--fixture", type=Path, help="Pinned fixture from machine A; required for TX")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--start-at", type=datetime.fromisoformat, help="Start at this ISO 8601 time with offset")
    parser.add_argument("--case", choices=("direct", "no-direct-path"), default="direct")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("timeout must be positive")
    if args.start_at is not None and args.start_at.utcoffset() is None:
        parser.error("start-at must include a UTC offset")
    binary = args.croc.resolve(strict=True)
    digest = CHECK.sha256(binary)
    if digest != args.croc_sha256.lower():
        parser.error("Croc executable does not match the agreed SHA-256")
    if subprocess.check_output([str(binary), "--version"], text=True).strip() != VERSION:
        parser.error("Croc executable does not report the agreed version")
    fixture = args.fixture.resolve(strict=True) if args.fixture else None
    if args.role == "tx" and (
        fixture is None or fixture.name != FIXTURE or fixture.stat().st_size != FIXTURE_BYTES
        or CHECK.sha256(fixture) != FIXTURE_HASH
    ):
        parser.error("TX requires the pinned 32 MiB fixture")
    secret = os.environ.pop("CROC_SECRET", "") or getpass.getpass("Mã phiên riêng của lượt chạy: ")
    if not re.fullmatch(r"[a-zA-Z0-9]{4}-[a-f0-9]{32}", secret):
        parser.error("invalid session-code format")
    work = args.work.resolve()
    work.mkdir(mode=0o700)
    env = {key: val for key, val in os.environ.items() if not key.startswith(("CROC_", "TS_DEBUG_"))}
    env.update(CROC_SECRET=secret, CROC_CONFIG_DIR=str(work / "config"))
    if args.case == "no-direct-path" and args.role == "rx":
        env["TS_DEBUG_NEVER_DIRECT_UDP"] = "true"
    argv = [str(binary), "--debug", "--direct-only", "--no-update-check", "--disable-clipboard",
            "--relay", CHECK.RENDEZVOUS]
    if args.role == "tx":
        argv.extend(["send", "--no-local", "--transport", "derp", fixture.name])
    else:
        argv.extend(["--yes", "--out", str(work)])
    if args.start_at is not None:
        delay = (args.start_at - datetime.now(timezone.utc)).total_seconds()
        if delay < -2:
            parser.error("the agreed start time has already passed")
        time.sleep(max(delay, 0))
    started_at = datetime.now(timezone.utc)
    started = time.monotonic()
    peer = CHECK.Peer(argv, fixture.parent if args.role == "tx" else work, env)
    del env["CROC_SECRET"], secret
    exit_code = peer.wait(started + args.timeout)
    report = peer.report(exit_code)
    report.update(role=args.role, croc_version=VERSION.removeprefix("croc version "),
                  croc_sha256=digest, rendezvous=CHECK.RENDEZVOUS,
                  started_at=started_at.isoformat(timespec="milliseconds"),
                  finished_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                  elapsed_ms=round(1000 * (time.monotonic() - started)), fixture_name=FIXTURE)
    if args.case != "direct":
        report.update(case=args.case, direct_udp_disabled=args.role == "rx")
    received = work / FIXTURE
    if args.role == "rx" and received.is_file():
        report.update(fixture_bytes=received.stat().st_size, fixture_sha256=CHECK.sha256(received))
    if args.role == "tx":
        report.update(fixture_bytes=FIXTURE_BYTES, fixture_sha256=FIXTURE_HASH)
    counters = report["counters"] or {}
    enforced = counters.get("direct_only") is True and counters.get("derp_data_bytes") == 0
    if args.case == "no-direct-path":
        # A pairing or setup failure must not pass. When the two reports of one
        # run are merged, at least one side must also report relay_blocked_packets > 0.
        passed = (exit_code not in (0, None) and enforced and "pake_confirmed" in report["markers"]
                  and (args.role == "tx" or report.get("fixture_sha256") != FIXTURE_HASH))
    else:
        # The path sampled at close can read "derp" after the last byte went direct;
        # derp_data_bytes == 0 is the evidence, and the summary keeps the path as recorded.
        passed = (exit_code == 0 and enforced and report.get("fixture_sha256") == FIXTURE_HASH)
    report["status"] = "pass" if passed else "timeout" if exit_code is None else "fail"
    data = json.dumps(report, indent=2) + "\n"
    (work / "report.json").write_text(data, encoding="utf-8")
    print(data, end="")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
