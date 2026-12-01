"""End-to-end pairing of two Nodes on one host with the real Croc and ratatoss-link.

Each Node has its own data directory, identity and sidecar, pinned to one DERP
region picked once. Cards travel through the public Croc relay; decisions go
through the Tailcat tunnel. The report holds statuses, timings and paths only:
no codes, secrets, keys or addresses.

    python packaging/croc-direct/pairing_e2e.py --croc <croc 11.6.5> --link <ratatoss-link> --work <empty dir> --report <json>

Cases:
- confirm: both confirm; both Nodes store an ACTIVE pair with the other's keys and region.
- reject: the opener rejects; both sessions end REJECTED and nothing is stored.
- wrong-code: a code for another relay room fails only the joiner and the shown code stays
  valid; a wrong code in the opener's room fails both sessions (PAKE) and the opener's next
  session shows a new code.
- confirm also checks that each Node holds the pair token the other issued.
- revoke-and-repair: only one side unpairs; its notice over the tunnel unpairs the other
  side, the listener drops the peer's key, and the two Nodes pair again with a fresh code.
"""

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from ratatoss.database import NODE_DATABASE_NAME, initialize_database, open_database  # noqa: E402
from ratatoss.identity import load_or_create_identity, pin_derp_home_region  # noqa: E402
from ratatoss.link import DERP_MAP_CACHE_NAME, pick_region, verify_link_executable  # noqa: E402
from ratatoss.pair_store import list_pairs  # noqa: E402
from ratatoss.pairing import (  # noqa: E402
    DEFAULT_RELAY, CrocCardChannel, LinkHost, PairingManager, sha256_file,
)

WAIT_S = 120


def wait(manager, statuses, timeout=WAIT_S):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session = manager.state()["session"] or {}
        if session.get("status") in statuses:
            return session
        time.sleep(0.2)
    raise TimeoutError(f"pairing did not reach {statuses}")


def decide(manager, decision):
    return manager.decide(manager.state()["session"]["id"], decision)


def cancel(manager):
    return manager.cancel(manager.state()["session"]["id"])


def wait_stored(manager, states, timeout=WAIT_S):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if [pair.state for pair in stored(manager)] == states:
            return True
        time.sleep(0.2)
    return False


def stored(manager):
    connection = open_database(manager.data_dir / NODE_DATABASE_NAME, "node")
    try:
        return list_pairs(connection)
    finally:
        connection.close()


def node(work, name, region, croc, link, link_sha, relay):
    data = work / name
    load_or_create_identity(data)
    identity = pin_derp_home_region(data, region)
    (data / DERP_MAP_CACHE_NAME).write_bytes((work / DERP_MAP_CACHE_NAME).read_bytes())
    initialize_database(data / NODE_DATABASE_NAME, "node")
    channel = CrocCardChannel(croc, relay, work_root=data / "pairing-work", expected_sha256=sha256_file(croc))
    channel.verify()
    return PairingManager(data, channel, LinkHost(link, data, identity, expected_sha256=link_sha))


def pair(a, b, decide_a="CONFIRM"):
    started = time.monotonic()
    shown = a.open("Máy A")["session"]["code"]
    b.join(shown, "Máy B")
    a_view, b_view = wait(a, {"CONFIRM"}), wait(b, {"CONFIRM"})
    exchanged_ms = round((time.monotonic() - started) * 1000)
    decide(b, "CONFIRM")
    decide(a, decide_a)
    final = {"ACTIVE", "REJECTED", "FAILED", "EXPIRED"}
    return (a_view["digits"] == b_view["digits"], wait(a, final), wait(b, final), exchanged_ms,
            round((time.monotonic() - started) * 1000))


def run(croc: Path, link: Path, work: Path, relay: str) -> dict:
    link_sha = verify_link_executable(link, expected_sha256=sha256_file(link))
    region = pick_region(link, work / DERP_MAP_CACHE_NAME, expected_sha256=link_sha)
    report = {"croc_sha256": sha256_file(croc), "link_sha256": link_sha, "region_id": region, "relay": relay,
              "cases": {}}
    cases = report["cases"]
    a = node(work, "A", region, croc, link, link_sha, relay)
    b = node(work, "B", region, croc, link, link_sha, relay)
    try:
        same, a_end, b_end, exchanged_ms, total_ms = pair(a, b)
        a_pairs, b_pairs = stored(a), stored(b)
        dial = next((item for item in b.link_host.get().status()["dials"]
                     if item["peer"] == a.identity.listen_public), None)
        cases["confirm"] = {
            "ok": same and a_end["status"] == b_end["status"] == "ACTIVE"
            and [(p.listen_public_key, p.derp_home_region) for p in a_pairs] == [(b.identity.listen_public, region)]
            and [(p.listen_public_key, p.dial_public_key) for p in b_pairs]
            == [(a.identity.listen_public, a.identity.dial_public)]
            and b.identity.dial_public in a.link_host.get().status()["allowed"],
            "digits_match": same, "cards_exchanged_ms": exchanged_ms, "active_ms": total_ms,
            "control_path": {key: ((dial or {}).get("path") or {}).get(key) for key in ("path", "family")},
        }

        tokens = (a.credentials.bearer(b.identity.device_id) is not None
                  and b.credentials.bearer(a.identity.device_id) is not None)
        cases["confirm"]["ok"] = cases["confirm"]["ok"] and tokens
        cases["confirm"]["pair_tokens_exchanged"] = tokens

        # Only A unpairs; the notice over the tunnel unpairs B as well.
        started = time.monotonic()
        a.revoke(b.identity.device_id)
        notified = wait_stored(b, ["REVOKED"])
        notice_ms = round((time.monotonic() - started) * 1000)
        dropped = b.identity.dial_public not in a.link_host.get().status()["allowed"]
        same, a_end, b_end, _, total_ms = pair(a, b)
        cases["revoke-and-repair"] = {
            "ok": notified and dropped and a_end["status"] == b_end["status"] == "ACTIVE"
            and [p.state for p in stored(a)] == ["ACTIVE"] and a.credentials.pending() == [],
            "peer_unpaired_by_notice": notified, "notice_ms": notice_ms,
            "listener_dropped_key": dropped, "active_ms": total_ms,
        }

        a.revoke(b.identity.device_id)
        wait_stored(b, ["REVOKED"])
        same, a_end, b_end, _, _ = pair(a, b, decide_a="REJECT")
        cases["reject"] = {
            "ok": a_end["status"] == b_end["status"] == "REJECTED"
            and [p.state for p in stored(a)] == ["REVOKED"] and [p.state for p in stored(b)] == ["REVOKED"],
            "statuses": [a_end["status"], b_end["status"]],
        }

        # A code for another relay room: only the joiner fails, the shown code stays valid.
        shown = a.open("Máy A")["session"]["code"]
        other_room = ("1111" if shown[:4] == "0000" else "0000") + shown[4:]
        b.join(other_room, "Máy B")
        b_other = wait(b, {"FAILED"})
        a_waiting = a.state()["session"]
        # A wrong code in the opener's room: PAKE fails on both sides.
        same_room = shown[:5] + ("1111-1111" if shown[5:] == "0000-0000" else "0000-0000")
        b.join(same_room, "Máy B")
        a_fail, b_fail = wait(a, {"FAILED"}), wait(b, {"FAILED"})
        next_code = a.open("Máy A")["session"]["code"]
        cancel(a)
        cases["wrong-code"] = {
            "ok": b_other["error"]["code"] == "PAIRING_CODE_FAILED"
            and (a_waiting["status"], a_waiting.get("code")) == ("WAITING_PEER", shown)
            and a_fail["error"]["code"] == b_fail["error"]["code"] == "PAIRING_CODE_FAILED"
            and next_code != shown,
            "other_room": [a_waiting["status"], b_other["status"]],
            "same_room": [a_fail["status"], b_fail["status"]],
        }
    finally:
        a.close()
        b.close()
    report["ok"] = bool(cases) and all(case["ok"] for case in cases.values())
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--croc", type=Path, required=True)
    parser.add_argument("--link", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True, help="Empty directory")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--relay", default=DEFAULT_RELAY)
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()):
        raise SystemExit("--work must be an empty directory")
    try:
        report = run(args.croc.resolve(), args.link.resolve(), work, args.relay)
    except Exception as exc:  # report and fail; the traceback type is enough without secrets
        report = {"ok": False, "error": type(exc).__name__ + (f": {exc.code}" if hasattr(exc, "code") else "")}
    args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for name, case in report.get("cases", {}).items():
        print(f"{name}: {'ok' if case['ok'] else 'FAILED'}")
    print("all cases ok" if report["ok"] else f"FAILED {report.get('error', '')}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
