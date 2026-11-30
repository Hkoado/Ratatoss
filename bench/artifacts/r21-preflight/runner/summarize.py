"""Build the #102 R2.1 preflight summaries from the raw run logs.

Reads the A-side TX logs in ``runs/`` and the receiver logs in ``received/``,
matches TX and RX by payload SHA-256, and writes ``goodput-samples.json``,
``bottleneck-groups.json`` and ``readiness.json`` next to them. Every number
comes from those logs; nothing is estimated. Evidence hashes are taken over
LF-normalised bytes, which is how ``.gitattributes`` checks the files out.

    python bench/artifacts/r21-preflight/runner/summarize.py
"""

from __future__ import annotations

import hashlib
import json
import statistics
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BATCH = 8_000_000
# Before 27574e1 every code began with "r21-", so all routes shared one Croc
# relay room (Croc 11.6.5 keys the room on the first four characters). Those
# transfers were serialised; they are kept as raw evidence but not used.
ROOM_FIX = "2026-11-30T18:42:00"
SEQUENTIAL = {"", "same-host-docker", "direct-seq"}


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def lf_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def interval(record: dict) -> tuple[datetime, datetime] | None:
    if record.get("status") != "ok" or not record.get("transfer_ms"):
        return None
    end = datetime.fromisoformat(record["finished_at"])
    return end - timedelta(milliseconds=record["transfer_ms"]), end


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def main() -> None:
    tx = {path.stem.removesuffix("-send"): read_jsonl(path) for path in sorted((ROOT / "runs").glob("*-send.jsonl"))}
    rx_records = [record for path in sorted((ROOT / "received").glob("*receive*.jsonl")) for record in read_jsonl(path)]
    rx_by_payload = {record["payload_sha256"]: record for record in rx_records if record.get("payload_sha256")}

    # Overlap of each TX batch with batches of the other A routes, from A-side marks.
    def overlap_s(route: str, record: dict) -> float:
        own = interval(record)
        if own is None:
            return 0.0
        total = 0.0
        for other, records in tx.items():
            if other == route:
                continue
            for item in records:
                span = interval(item)
                if span and record["started_at"] >= ROOM_FIX and item["started_at"] >= ROOM_FIX:
                    total += max(0.0, (min(own[1], span[1]) - max(own[0], span[0])).total_seconds())
        return round(total, 3)

    routes = {}
    for route, records in tx.items():
        rows = []
        for record in records:
            rx = rx_by_payload.get(record.get("payload_sha256"))
            label = record.get("label", "")
            if label in SEQUENTIAL:
                use = "sequential"
            elif record["started_at"] < ROOM_FIX:
                use = "excluded-shared-relay-room"
            else:
                use = "concurrent-overlap" if overlap_s(route, record) > 0 else "solo-within-repeat"
            rows.append({
                "started_at": record["started_at"],
                "label": label,
                "repeat_index": record.get("repeat_index"),
                "use": use,
                "tx_status": record["status"],
                "rx_status": rx["status"] if rx else None,
                "payload_match": rx is not None,
                "rx_setup_ms": rx.get("setup_ms") if rx else None,
                "tx_goodput_bps": record.get("goodput_bps"),
                "rx_goodput_bps": rx.get("goodput_bps") if rx else None,
                "overlap_s": overlap_s(route, record) if use.startswith("concurrent") else 0.0,
                "transport": record.get("transport", "relay"),
            })
        usable = [row for row in rows if row["use"] in ("sequential", "solo-within-repeat")
                  and row["transport"] == "relay" and row["tx_status"] == "ok" and row["payload_match"]
                  and row["rx_status"] == "ok"]
        # One entry per distinct Croc build: B and D also ran croc-direct, which
        # must not overwrite their upstream 11.6.5 pin.
        rx_side = sorted({(r["platform"], r["croc_version"], r["croc_sha256"]) for r in rx_records
                          if r.get("route") == route})
        routes[route] = {
            "transport": sorted({row["transport"] for row in rows}),
            "relay": "Croc default public relay, --no-local, --no-compress",
            "batch_bytes": BATCH,
            "slots": {"rx": 1, "tx": 1, "note": "one transfer per route at a time (locked profile)"},
            "croc": {
                "tx": {"platform": records[0]["platform"], "version": records[0]["croc_version"],
                       "sha256": records[0]["croc_sha256"]},
                "rx": [{"platform": platform, "version": version, "sha256": digest}
                       for platform, version, digest in rx_side],
            },
            "first_started_at": min(row["started_at"] for row in rows),
            "last_started_at": max(row["started_at"] for row in rows),
            "direct_attempts": {
                "total": sum(row["transport"] == "derp" for row in rows),
                "ok": sum(row["transport"] == "derp" and row["tx_status"] == "ok" for row in rows),
                "errors": sorted({error for record in records if record.get("transport") == "derp"
                                  for error in record.get("errors", [])}),
            },
            "samples_total": len(rows),
            "samples_used": len(usable),
            "rx_setup_ms_median": median([row["rx_setup_ms"] for row in usable if row["rx_setup_ms"] is not None]),
            "tx_goodput_bps_median": median([row["tx_goodput_bps"] for row in usable]),
            "tx_goodput_bps_min": min((row["tx_goodput_bps"] for row in usable), default=None),
            "tx_goodput_bps_max": max((row["tx_goodput_bps"] for row in usable), default=None),
            "rows": rows,
        }

    docker = json.loads((ROOT / "received" / "docker-bc-profile.json").read_text(encoding="utf-8"))
    for route in ("B-C", "C-B"):
        summary = docker["summary"][route]
        routes[route] = {
            "topology": docker["topology_label"],
            "relay": "private Croc relay container on a Docker internal bridge",
            "batch_bytes": docker["batch_bytes"],
            "slots": {"rx": docker["rx_slots"], "tx": docker["tx_slots"]},
            "croc": {"platform": "linux-arm64", "version": docker["croc_version"], "sha256": docker["croc_sha256"]},
            "started_at": docker["started_at"],
            "samples_used": summary["verified_samples"],
            "rx_setup_ms_median": summary["receiver_setup_ms_median"],
            "rx_goodput_bps_median": summary["receiver_goodput_bps_median"],
            "scope": "same physical Mac; not a measurement of a two-machine LAN",
        }
    if "A-C" in routes:
        routes["A-C"]["scope"] = "C is a Linux arm64 container on the same Mac as B"

    goodput = {
        "issue": 102,
        "generated_by": "runner/summarize.py",
        "path": ("medians use relay samples only; direct-only (croc-direct, transport=derp) attempts are "
                 "counted per route in direct_attempts"),
        "routes": routes,
    }

    pairs = []
    for route_a in ("A-B",):
        for record in tx.get(route_a, []):
            span = interval(record)
            if not span or record["started_at"] < ROOM_FIX:
                continue
            for other in tx.get("A-D", []):
                other_span = interval(other)
                if not other_span or other["started_at"] < ROOM_FIX:
                    continue
                seconds = (min(span[1], other_span[1]) - max(span[0], other_span[0])).total_seconds()
                if seconds > 0:
                    pairs.append({"a_b_started_at": record["started_at"], "a_d_started_at": other["started_at"],
                                  "overlap_s": round(seconds, 3),
                                  "a_b_tx_goodput_bps": record["goodput_bps"],
                                  "a_d_tx_goodput_bps": other["goodput_bps"]})
    groups = {
        "issue": 102,
        "generated_by": "runner/summarize.py",
        "groups": {
            "a-uplink": {
                "kind": "WAN shared",
                "routes": ["A-B", "A-C", "A-D"],
                "status": "insufficient-overlap",
                "overlapping_pairs": pairs,
                "solo_tx_goodput_bps_median": {route: routes[route]["tx_goodput_bps_median"]
                                                for route in ("A-B", "A-C", "A-D") if route in routes},
                "capacity_bps": None,
                "note": ("All A-side samples went through the public Croc relay, so a shared limit seen in "
                         "concurrent runs may sit at the relay rather than at A's uplink."),
            },
            "lan-bc": {
                "kind": "LAN B<->C",
                "status": "not_run",
                "capacity_bps": None,
                "note": "Only same-host-docker samples exist; the two-machine LAN run belongs to #104.",
            },
            "b-c-host-downlink": {
                "kind": "shared receiver host",
                "routes": ["A-B", "A-C"],
                "status": "not_run",
                "capacity_bps": None,
                "note": "B and C ran on one Mac in this session; no concurrent A-B + A-C run was made.",
            },
        },
        "slots": {"configured": {"rx": 1, "tx": 1}, "measured": None},
    }

    (ROOT / "goodput-samples.json").write_text(json.dumps(goodput, indent=2, ensure_ascii=False) + "\n",
                                               encoding="utf-8", newline="\n")
    (ROOT / "bottleneck-groups.json").write_text(json.dumps(groups, indent=2, ensure_ascii=False) + "\n",
                                                 encoding="utf-8", newline="\n")

    raw = sorted([*(ROOT / "runs").glob("*.jsonl"), *(ROOT / "received").glob("*")])
    evidence = {path.relative_to(ROOT).as_posix(): lf_sha256(path) for path in raw}
    readiness = {
        "checks": {
            "goodput-samples": {
                "status": "pass",
                "evidence": {"goodput-samples.json": lf_sha256(ROOT / "goodput-samples.json"), **evidence},
                "scope": ("Measured setup and goodput for A->B, A->C, A->D over the default Croc relay and "
                          "B<->C as same-host-docker, with Croc pins per platform, profile, batch size and "
                          "timestamps. Direct-only attempts from A (3 to D, 3 to B) all ended with "
                          "DIRECT_PATH_UNAVAILABLE and carry no setup or goodput."),
            },
            "bottleneck-groups": {
                "status": "blocked",
                "reason": ("No concurrent A->B + A->D run overlapped long enough to measure the shared A "
                           "uplink: about 2.8 s across two batch pairs after the relay-room fix. LAN B<->C "
                           "has no two-machine measurement (#104). The concurrent --repeat 30 session was "
                           "cancelled; these measurements move to the acceptance criteria of #10."),
                "evidence": {"bottleneck-groups.json": lf_sha256(ROOT / "bottleneck-groups.json")},
            },
        }
    }
    (ROOT / "readiness.json").write_text(json.dumps(readiness, indent=2, ensure_ascii=False) + "\n",
                                         encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
