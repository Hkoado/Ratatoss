"""Record Croc transfer status and progress timing on a lab route (#102).

Run the same script on both ends of a route. The sender generates a synthetic
random payload, so no user data leaves the machine. The Croc session code is
passed through CROC_SECRET or entered without echo on both ends. It is never
written to the output.

    python r21_croc.py send    --croc PATH --route A-D --size 8000000 --mode relay
    python r21_croc.py receive --croc PATH --route A-D --mode relay

With ``--repeat N`` on both ends, the route runs N batches back to back from
one shared code; batch k uses ``batch_code(code, route, k)``, whose first
four characters (Croc's relay room) differ per route and batch. Concurrent routes then stay busy
long enough to overlap without hand timing.

Each run appends one JSON line to ``runs/<route>-<role>.jsonl`` with the Croc
version and SHA-256, mode, batch size, timestamps, progress estimates and
status. Croc progress output cannot identify the first or last payload byte.
Raw output with the code or peer addresses is never stored.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROGRESS = re.compile(rb"(\d{1,3})%\s*\|")
FLAGS = ["--disable-clipboard", "--no-update-check", "--no-compress", "--yes"]
# Tailcat summary printed by Croc --debug, as parsed by ratatoss/transport.py.
SUMMARY = re.compile(
    rb"\bTailcat transport summary: path=(direct|derp|relay|mixed|unknown|connecting) "
    rb"streams=([0-9]{1,3}) setup=[0-9.hmsu\xc2\xb5]{1,32} sent=([0-9]{1,20}) "
    rb"received=([0-9]{1,20})(?: derp_data_bytes=([0-9]{1,20}) "
    rb"relay_blocked_packets=([0-9]{1,20}) direct_only=(true|false))?(?=\s|$)"
)
# Only these fixed phrases are matched; the raw line is never kept.
REASONS = (
    (re.compile(rb"direct-only unsupported by peer|direct-only requires Tailcat on both peers"),
     "DIRECT_ONLY_UNSUPPORTED"),
    (re.compile(rb"\bTailcat transport: direct path lost\b"), "DIRECT_PATH_LOST"),
    (re.compile(rb"\bTailcat [a-z ]{1,40} failed:"), "DIRECT_PATH_UNAVAILABLE"),
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def classify(line: bytes) -> str | None:
    low = line.lower()
    for word, message in ((b"panic", "error: panic"), (b"timeout", "error: timeout"),
                          (b"refused", "error: connection refused"),
                          (b"reset", "error: connection reset")):
        if word in low:
            return message
    if b"pake" in low and (b"fail" in low or b"error" in low):
        return "error: pake failed"
    if b"room" in low and (b"full" in low or b"not ready" in low):
        return "error: room"
    if b"error" in low or b"fail" in low:
        return "error: other"
    match = PROGRESS.search(line)
    return f"progress {int(match.group(1))}%" if match else None


def run_croc(croc: Path, args: list[str], code: str, cwd: Path, timeout_s: int,
             tailcat: bool = False) -> dict:
    env = {**os.environ, "CROC_SECRET": code}
    started = time.monotonic()
    first_progress = None
    last_percent = -1
    errors: list[str] = []
    summary = None
    proc = subprocess.Popen([str(croc), *args], cwd=cwd, env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    assert proc.stdout is not None

    def observe_line(line: bytes) -> None:
        nonlocal summary, first_progress, last_percent
        if tailcat:
            # --debug output is noisy: keep progress, the summary and the
            # fixed Tailcat failure phrases only.
            if found := SUMMARY.search(line):
                summary = {
                    "path": found[1].decode(), "streams": int(found[2]),
                    "sent": int(found[3]), "received": int(found[4]),
                }
                if found[5] is not None:
                    summary.update(derp_data_bytes=int(found[5]),
                                   relay_blocked_packets=int(found[6]),
                                   direct_only=found[7] == b"true")
            for pattern, reason in REASONS:
                if pattern.search(line) and reason not in errors:
                    errors.append(reason)
            match = PROGRESS.search(line)
            message = f"progress {int(match.group(1))}%" if match else None
        else:
            message = classify(line)
        if message is None:
            return
        if message.startswith("progress"):
            percent = int(message.split()[1][:-1])
            if first_progress is None and 0 < percent < 100:
                first_progress = time.monotonic()
            last_percent = max(last_percent, percent)
        elif message not in errors:
            errors.append(message)

    def observe_pipe() -> None:
        pending = b""
        with proc.stdout as pipe:
            while chunk := pipe.read1(65536):
                *lines, pending = re.split(rb"[\r\n]", pending + chunk)
                for line in lines:
                    observe_line(line)
                pending = pending[-65536:]
            if pending:
                observe_line(pending)

    reader = threading.Thread(target=observe_pipe, daemon=True)
    reader.start()
    timed_out = False
    try:
        code_rc = proc.wait(timeout=max(0, started + timeout_s - time.monotonic()))
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        code_rc = proc.wait()
    finished = time.monotonic()
    reader.join(timeout=1)
    if reader.is_alive():
        observed_errors = ["error: Croc output did not close"]
        estimate, percent, tailcat_summary = None, -1, None
    else:
        observed_errors = errors
        estimate = first_progress if first_progress is not None and first_progress < finished else None
        percent, tailcat_summary = last_percent, summary
    if timed_out:
        observed_errors.append("error: runner timeout")
    return {
        "exit_code": code_rc,
        "errors": observed_errors,
        "last_percent": percent,
        "timing_method": "croc-progress-to-exit",
        "progress_setup_ms": round((estimate - started) * 1000) if estimate is not None else None,
        "progress_transfer_ms": round((finished - estimate) * 1000) if estimate is not None else None,
        "elapsed_ms": round((finished - started) * 1000),
        "tailcat": tailcat_summary,
    }


def batch_code(base: str, route: str, index: int) -> str:
    """Derive the code of one batch in repeat mode.

    Croc 11.6.5 picks the relay room from the first four characters of a
    legacy code, so every batch and route needs its own prefix. The prefix is
    the first four hex digits of an HMAC over the route and batch index keyed
    by the shared base code, so both ends derive the same code independently.
    """
    digest = hmac.new(base.encode(), f"{route}|{index}".encode(), hashlib.sha256).hexdigest()
    return f"{digest[:4]}-{base}-{index}"


def croc_version(croc: Path) -> str:
    out = subprocess.run([str(croc), "--version"], capture_output=True, text=True, timeout=15)
    return out.stdout.strip().splitlines()[0] if out.stdout.strip() else "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("role", choices=("send", "receive"))
    parser.add_argument("--croc", required=True, type=Path)
    parser.add_argument("--route", required=True, help="e.g. A-D, B-C")
    parser.add_argument("--mode", required=True, choices=("direct", "relay"))
    parser.add_argument("--relay", default=None, help="relay host:port when not the Croc default")
    parser.add_argument("--size", type=int, default=8_000_000, help="batch bytes (send only)")
    parser.add_argument("--label", default="", help="free text, e.g. concurrent-with-A-B")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--transport", default="relay", choices=("relay", "derp"),
                        help="derp = Tailcat (direct UDP when NAT traversal works)")
    parser.add_argument("--direct-only", action="store_true",
                        help="croc-direct build only: never send file packets over relay/DERP")
    parser.add_argument("--repeat", type=int, default=1,
                        help="back-to-back batches; batch k uses code '<code>-k' (k from 1)")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.timeout < 1 or args.size < 1:
        parser.error("--timeout and --size must be positive")
    if args.direct_only and args.transport != "derp":
        parser.error("--direct-only needs --transport derp")

    base = os.environ.get("CROC_SECRET")
    if not base and sys.stdin.isatty():
        base = getpass.getpass("Shared Croc code: ").strip()
    if not base:
        parser.error("Provide the shared code through CROC_SECRET or at an interactive prompt")
    croc = args.croc.resolve()
    version, croc_hash = croc_version(croc), sha256(croc)
    failed = 0
    for index in range(1, args.repeat + 1):
        code = base if args.repeat == 1 else batch_code(base, args.route, index)
        record = run_batch(args, croc, version, croc_hash, code, index)
        failed += record["status"] != "ok"
    return 1 if failed else 0


def run_batch(args: argparse.Namespace, croc: Path, version: str, croc_hash: str,
              code: str, index: int) -> dict:
    record = {
        "issue": 102,
        "route": args.route,
        "role": args.role,
        "mode": args.mode,
        "relay": "default" if args.relay is None else "custom",
        "transport": args.transport,
        "direct_only": args.direct_only,
        "label": args.label,
        "platform": sys.platform,
        "croc_version": version,
        "croc_sha256": croc_hash,
    }
    if args.repeat > 1:
        record["repeat_index"] = index
        record["repeat_total"] = args.repeat
    extra = FLAGS + (["--relay", args.relay] if args.relay else [])
    tailcat = args.transport != "relay"
    if tailcat:
        extra = extra + ["--debug"]
    if args.direct_only:
        extra = extra + ["--direct-only"]
    workdir = Path(tempfile.mkdtemp(prefix="r21-"))
    try:
        if args.role == "send":
            record["started_at"] = now()
            payload = workdir / "batch.bin"
            with payload.open("wb") as handle:
                remaining = args.size
                while remaining:
                    step = min(remaining, 1 << 20)
                    handle.write(os.urandom(step))
                    remaining -= step
            record["size"] = args.size
            record["payload_sha256"] = sha256(payload)
            send_args = extra + ["send"] + (["--no-local"] if args.mode == "relay" else [])
            if tailcat:
                send_args += ["--transport", args.transport]
            send_args.append(payload.name)
            result = run_croc(croc, send_args, code, workdir, args.timeout, tailcat)
        else:
            # In repeat mode the sender opens batch k only after batch k-1
            # ends, so give it a moment and retry while no payload has moved.
            attempts = 0
            while True:
                attempts += 1
                if index > 1:
                    time.sleep(1.5)
                record["started_at"] = now()
                result = run_croc(croc, extra, code, workdir, args.timeout, tailcat)
                if result["exit_code"] == 0 or result["last_percent"] > 0 or attempts >= 5 or index == 1:
                    break
            if args.repeat > 1:
                record["attempts"] = attempts
            received = [path for path in workdir.iterdir() if path.is_file()]
            if received:
                record["size"] = received[0].stat().st_size
                record["payload_sha256"] = sha256(received[0])
        record.update(result)
        record["finished_at"] = now()
        ok = result["exit_code"] == 0 and not result["errors"] and record.get("payload_sha256") is not None
        if args.direct_only:
            # Publish only what the build itself proves went direct.
            summary = result["tailcat"] or {}
            if summary.get("direct_only") is not True or summary.get("derp_data_bytes") != 0:
                ok = False
                if "RELAY_PAYLOAD_DETECTED" not in result["errors"] and summary.get("derp_data_bytes"):
                    result["errors"].append("RELAY_PAYLOAD_DETECTED")
        record["status"] = "ok" if ok else "failed"
        duration = result["progress_transfer_ms"]
        if ok and duration and record.get("size"):
            record["progress_rate_bps"] = round(record["size"] * 8 * 1000 / duration)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    out_dir = ROOT / "runs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{args.route}-{args.role}.jsonl"
    with out.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    print(json.dumps(record, indent=2, sort_keys=True), flush=True)
    return record


if __name__ == "__main__":
    raise SystemExit(main())
