"""Record setup and goodput for one Croc transfer on a real A/B/C/D route (#102).

Run the same script on both ends of a route. The sender generates a synthetic
random payload, so no user data leaves the machine. The Croc session code is
passed through CROC_SECRET and is never written to disk: the sender prints it
once on the console for the operator to hand over out of band.

    python r21_croc.py send    --croc PATH --route A-D --size 8000000 --mode relay
    python r21_croc.py receive --croc PATH --route A-D --mode relay

Each run appends one JSON line to ``runs/<route>-<role>.jsonl`` with the Croc
version and SHA-256, mode, batch size, timestamps, setup_ms, transfer_ms,
goodput_bps and status. Croc output is reduced to fixed messages; raw lines,
which hold the code and peer addresses, are never stored.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROGRESS = re.compile(rb"(\d{1,3})%\s*\|")
FLAGS = ["--disable-clipboard", "--no-update-check", "--no-compress", "--yes"]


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


def run_croc(croc: Path, args: list[str], code: str, cwd: Path, timeout_s: int) -> dict:
    env = {**os.environ, "CROC_SECRET": code}
    started = time.monotonic()
    first_progress = None
    last_percent = -1
    errors: list[str] = []
    proc = subprocess.Popen([str(croc), *args], cwd=cwd, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    buffer = b""
    assert proc.stdout is not None
    deadline = started + timeout_s
    while True:
        chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
        if not chunk:
            break
        *lines, buffer = re.split(rb"[\r\n]", buffer + chunk)
        for line in lines:
            message = classify(line)
            if message is None:
                continue
            if message.startswith("progress"):
                percent = int(message.split()[1][:-1])
                if first_progress is None and percent > 0:
                    first_progress = time.monotonic()
                last_percent = max(last_percent, percent)
            elif message not in errors:
                errors.append(message)
        if time.monotonic() > deadline:
            proc.kill()
            errors.append("error: runner timeout")
            break
    code_rc = proc.wait()
    finished = time.monotonic()
    return {
        "exit_code": code_rc,
        "errors": errors,
        "last_percent": last_percent,
        "setup_ms": round((first_progress - started) * 1000) if first_progress else None,
        "transfer_ms": round((finished - first_progress) * 1000) if first_progress else None,
        "elapsed_ms": round((finished - started) * 1000),
    }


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
    args = parser.parse_args()

    croc = args.croc.resolve()
    record = {
        "issue": 102,
        "route": args.route,
        "role": args.role,
        "mode": args.mode,
        "relay": "default" if args.relay is None else "custom",
        "label": args.label,
        "platform": sys.platform,
        "croc_version": croc_version(croc),
        "croc_sha256": sha256(croc),
        "started_at": now(),
    }
    extra = FLAGS + (["--relay", args.relay] if args.relay else [])
    workdir = Path(tempfile.mkdtemp(prefix="r21-"))
    try:
        if args.role == "send":
            code = os.environ.get("CROC_SECRET") or f"r21-{secrets.token_hex(12)}"
            payload = workdir / "batch.bin"
            with payload.open("wb") as handle:
                remaining = args.size
                while remaining:
                    step = min(remaining, 1 << 20)
                    handle.write(os.urandom(step))
                    remaining -= step
            record["size"] = args.size
            record["payload_sha256"] = sha256(payload)
            print(f"\nCroc code (share out of band, do not paste in GitHub): {code}\n", flush=True)
            send_args = extra + ["send"] + (["--no-local"] if args.mode == "relay" else []) + [payload.name]
            result = run_croc(croc, send_args, code, workdir, args.timeout)
        else:
            code = os.environ.get("CROC_SECRET") or input("Croc code from sender: ").strip()
            result = run_croc(croc, extra, code, workdir, args.timeout)
            received = [path for path in workdir.iterdir() if path.is_file()]
            if received:
                record["size"] = received[0].stat().st_size
                record["payload_sha256"] = sha256(received[0])
        record.update(result)
        record["finished_at"] = now()
        ok = result["exit_code"] == 0 and not result["errors"] and result["transfer_ms"]
        record["status"] = "ok" if ok else "failed"
        if ok and record.get("size"):
            record["goodput_bps"] = round(record["size"] * 8 * 1000 / max(result["transfer_ms"], 1))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    out_dir = ROOT / "runs"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{args.route}-{args.role}.jsonl"
    with out.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    print(json.dumps(record, indent=2, sort_keys=True))
    return 0 if record["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
