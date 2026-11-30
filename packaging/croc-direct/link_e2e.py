"""End-to-end checks of the ratatoss-link sidecar: several sidecars on one host.

Each sidecar has its own fresh device identity pinned to the same DERP region,
picked once with ``pick-region``. Traffic goes through the public Tailcat DERP
map and relays, then magicsock looks for a direct UDP path. The report holds
parsed fields only: no private keys, API tokens or IP addresses.

    python packaging/croc-direct/link_e2e.py --link <ratatoss-link binary> --work <empty dir> --report <json>

Cases:
- listener-pinned-region: the listener's DERP map holds only the pinned region.
- allowed-roundtrip: B's allowed dial key reaches a loopback service behind A
  and gets back the same SHA-256; reports the path and address family.
- own-key-refused: A refuses to allow its own keys.
- unknown-key-refused: C, never allowed, gets no data from A.
- unserved-port: B reaches A but a port A does not serve returns no data.
- revoke-cuts-connection: removing B's key closes B's open connection and
  refuses the next one.
- control-over-derp: D cannot use direct UDP; control traffic still flows over
  DERP and the DERP counter is positive (ADR 0004 §2 allows this for control).
- one-dial-key-two-listeners: D's single dial key reaches A and F, both in the
  same DERP region, in alternating rounds over DERP.
- listener-restart: A restarts with the same identity, keeps its listen key and
  region, and B reaches it again without being reconfigured.
- parent-exit: closing the sidecar's stdin, as when the Node exits, stops it.
"""

import argparse
import hashlib
import json
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from ratatoss.identity import load_or_create_identity, pin_derp_home_region  # noqa: E402
from ratatoss.link import (  # noqa: E402
    DERP_MAP_CACHE_NAME, LINK_VERSION, LinkError, LinkSidecar, pick_region, verify_link_executable,
)

SERVICE_PORT = 7000
UNSERVED_PORT = 7001
PAYLOAD_BYTES = 1024 * 1024
DIRECT_WAIT_S = 20.0
SHARED_KEY_ROUNDS = 10
# The sidecar tries a tunnel dial twice for up to 30 s each before giving up.
REFUSED_WAIT_S = 75.0


def echo_server() -> int:
    server = socket.create_server(("127.0.0.1", 0))

    def serve(conn: socket.socket) -> None:
        with conn:
            while chunk := conn.recv(65536):
                conn.sendall(chunk)

    def accept() -> None:
        while True:
            conn, _ = server.accept()
            threading.Thread(target=serve, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return server.getsockname()[1]


def roundtrip(address: tuple[str, int], payload: bytes, timeout: float) -> dict:
    """Send payload, half-close, read to EOF. Report digest match and timing only."""
    started = time.monotonic()
    received = bytearray()
    error = None
    try:
        with socket.create_connection(address, timeout=timeout) as conn:
            conn.settimeout(timeout)
            conn.sendall(payload)
            conn.shutdown(socket.SHUT_WR)
            while chunk := conn.recv(65536):
                received += chunk
    except OSError as exc:
        error = type(exc).__name__
    return {
        "ok": hashlib.sha256(received).digest() == hashlib.sha256(payload).digest() and len(received) == len(payload),
        "received_bytes": len(received), "elapsed_ms": round((time.monotonic() - started) * 1000),
        **({"error": error} if error else {}),
    }


def dial_path(sidecar: LinkSidecar, peer: str) -> dict | None:
    for dial in sidecar.status()["dials"]:
        if dial["peer"] == peer and dial.get("path"):
            return {"path": dial["path"]["path"], "family": dial["path"].get("family")}
    return None


def listener_path(sidecar: LinkSidecar, peer: str) -> dict | None:
    for entry in sidecar.status()["listener_peers"]:
        if entry["key"] == peer:
            return {"path": entry["path"], "family": entry.get("family")}
    return None


class Lab:
    def __init__(self, link: Path, work: Path, region: int, digest: str):
        self.link = link
        self.digest = digest
        self.work = work
        self.region = region
        self.sidecars: list[LinkSidecar] = []

    def node(self, name: str, env: dict | None = None) -> LinkSidecar:
        data = self.work / name
        load_or_create_identity(data)
        identity = pin_derp_home_region(data, self.region)
        (data / DERP_MAP_CACHE_NAME).write_bytes((self.work / DERP_MAP_CACHE_NAME).read_bytes())
        sidecar = LinkSidecar(self.link, identity, data, stderr_path=data / "sidecar.stderr",
                              env={**os.environ, **(env or {})}, expected_sha256=self.digest)
        sidecar.start()
        self.sidecars.append(sidecar)
        return sidecar

    def close(self) -> None:
        for sidecar in self.sidecars:
            sidecar.stop()


def run(link: Path, work: Path) -> dict:
    digest = verify_link_executable(link)
    cache = work / DERP_MAP_CACHE_NAME
    region = pick_region(link, cache, expected_sha256=digest)
    report = {"link_version": LINK_VERSION, "link_sha256": digest, "region_id": region, "cases": {}}
    cases = report["cases"]
    payload = secrets.token_bytes(PAYLOAD_BYTES)
    echo_port = echo_server()
    lab = Lab(link, work, region, digest)
    try:
        a, b = lab.node("A"), lab.node("B")
        a_key, b_dial = a.identity.listen_public, b.identity.dial_public

        status = a.status()
        cases["listener-pinned-region"] = {
            "ok": status["derp_regions"] == [region] and status["region_id"] == region,
            "derp_regions": status["derp_regions"],
        }

        a.set_services({SERVICE_PORT: echo_port})
        a.set_allowed([b_dial])
        b_service = b.dial(a_key, region, SERVICE_PORT)
        first = roundtrip(b_service, payload, REFUSED_WAIT_S)
        path = None
        deadline = time.monotonic() + DIRECT_WAIT_S
        while first["ok"] and time.monotonic() < deadline:
            roundtrip(b_service, b"ping", 10)
            path = dial_path(b, a_key)
            if path and path["path"] == "direct":
                break
            time.sleep(1)
        cases["allowed-roundtrip"] = {
            **first, "dialer_path": path, "listener_path": listener_path(a, b_dial),
            "dialer_derp_data_bytes": b.status()["derp_data_bytes"],
        }

        try:
            a.set_allowed([a.identity.dial_public])
            cases["own-key-refused"] = {"ok": False}
        except LinkError:
            cases["own-key-refused"] = {"ok": a.status()["allowed"] == [b_dial]}

        c = lab.node("C")
        refused = roundtrip(c.dial(a_key, region, SERVICE_PORT), payload, REFUSED_WAIT_S)
        cases["unknown-key-refused"] = {**refused, "ok": refused["received_bytes"] == 0,
                                        "listener_path": listener_path(a, c.identity.dial_public)}

        unserved = roundtrip(b.dial(a_key, region, UNSERVED_PORT), payload, REFUSED_WAIT_S)
        cases["unserved-port"] = {**unserved, "ok": unserved["received_bytes"] == 0}

        held = socket.create_connection(b_service, timeout=30)
        held.settimeout(30)
        held.sendall(b"before revoke")
        echoed = held.recv(64) == b"before revoke"
        a.set_allowed([])
        held.settimeout(10)
        started = time.monotonic()
        try:
            cut = held.recv(64) == b""
        except OSError:
            cut = True
        cut_ms = round((time.monotonic() - started) * 1000)
        held.close()
        after = roundtrip(b_service, payload, REFUSED_WAIT_S)
        cases["revoke-cuts-connection"] = {
            "ok": echoed and cut and after["received_bytes"] == 0, "open_connection_closed_ms": cut_ms,
            "next_connection": after,
        }

        d = lab.node("D", env={"TS_DEBUG_NEVER_DIRECT_UDP": "true"})
        a.set_allowed([b_dial, d.identity.dial_public])
        via_derp = roundtrip(d.dial(a_key, region, SERVICE_PORT), payload, REFUSED_WAIT_S)
        d_status = d.status()
        d_path = dial_path(d, a_key)
        cases["control-over-derp"] = {
            **via_derp, "ok": via_derp["ok"] and d_path is not None and d_path["path"] == "derp"
            and d_status["derp_data_bytes"] > 0,
            "dialer_path": d_path, "dialer_derp_data_bytes": d_status["derp_data_bytes"],
        }

        # One device-wide dial key reaches two listeners in the same region at
        # once, over DERP where a duplicate key would matter most.
        f = lab.node("F")
        f.set_services({SERVICE_PORT: echo_port})
        f.set_allowed([d.identity.dial_public])
        targets = {"A": d.dial(a_key, region, SERVICE_PORT),
                   "F": d.dial(f.identity.listen_public, region, SERVICE_PORT)}
        rounds = {name: 0 for name in targets}
        for _ in range(SHARED_KEY_ROUNDS):
            for name, address in targets.items():
                rounds[name] += roundtrip(address, payload[:65536], 30)["ok"]
            time.sleep(0.3)
        cases["one-dial-key-two-listeners"] = {
            "ok": all(count == SHARED_KEY_ROUNDS for count in rounds.values()), "rounds_ok": rounds,
            "rounds": SHARED_KEY_ROUNDS,
        }

        a.stop()
        lab.sidecars.remove(a)
        a2 = LinkSidecar(link, a.identity, work / "A", stderr_path=work / "A" / "sidecar.stderr",
                         expected_sha256=digest)
        ready = a2.start()
        lab.sidecars.append(a2)
        a2.set_services({SERVICE_PORT: echo_port})
        a2.set_allowed([b_dial])
        again = roundtrip(b_service, payload, REFUSED_WAIT_S)
        cases["listener-restart"] = {
            **again, "ok": again["ok"] and ready["listen_public"] == a_key and ready["region_id"] == region,
            "same_listen_key": ready["listen_public"] == a_key,
        }

        e = lab.node("E")
        process = e.process
        process.stdin.close()
        try:
            exit_code = process.wait(timeout=10)
        except Exception:
            exit_code = None
        cases["parent-exit"] = {"ok": exit_code == 0, "exit_code": exit_code}
    finally:
        lab.close()
    report["ok"] = bool(cases) and all(case["ok"] for case in cases.values())
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--link", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True, help="Empty directory")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()):
        raise SystemExit("--work must be an empty directory")
    try:
        report = run(args.link.resolve(), work)
    except (LinkError, OSError) as exc:
        report = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for name, case in report.get("cases", {}).items():
        print(f"{name}: {'ok' if case['ok'] else 'FAILED'}")
    print("all cases ok" if report["ok"] else f"FAILED {report.get('error', '')}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
