"""Build the #102 R2.1 preflight summaries from the raw run logs.

Reads the A-side TX logs in ``runs/`` and the receiver logs in ``received/``,
matches TX and RX by payload SHA-256, and writes ``goodput-samples.json``,
``bottleneck-groups.json`` and ``readiness.json`` next to them. Croc progress
timings are estimates. Readiness requires actual payload markers. Evidence hashes use
LF-normalised bytes, which is how ``.gitattributes`` checks the files out.

    python bench/artifacts/r21-preflight/runner/summarize.py
"""

from __future__ import annotations

import hashlib
import json
import re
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
RX_PINS = {
    "A-B": "56d4c1845f2638217c6e8fe2464e3db19db518a0772b570aafbe61af0125a54b",
    "A-C": "93648f374ef5dcdb9e64d78ca9729f13af3e723312db44278970695be877f2d2",
    "A-D": "1c59981c97f704baba20c59018c1d19047b67ed9c5a70c460e13d1eb733da22e",
}
TX_PIN = RX_PINS["A-D"]
SHA256 = re.compile(r"[0-9a-f]{64}")


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def lf_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def progress(record: dict, metric: str, legacy: str) -> int | None:
    # Only the retired log format used the standard measurement field names.
    return record.get(f"progress_{metric}", record.get(legacy) if "timing_method" not in record else None)


def interval(record: dict) -> tuple[datetime, datetime] | None:
    duration = progress(record, "transfer_ms", "transfer_ms")
    if record.get("status") != "ok" or not duration:
        return None
    end = datetime.fromisoformat(record["finished_at"])
    return end - timedelta(milliseconds=duration), end


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def receiver_key(record: dict) -> tuple | None:
    digest = record.get("payload_sha256")
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        return None
    return (
        record.get("route"), record.get("mode"), record.get("relay"),
        record.get("transport", "relay"), record.get("size"), digest,
    )


def payload_window(record: dict) -> tuple[int, int] | None:
    if record.get("timing_method") != "payload-byte-markers":
        return None
    started = record.get("session_started_monotonic_ms")
    first = record.get("first_payload_byte_monotonic_ms")
    last = record.get("last_payload_byte_monotonic_ms")
    if not all(type(value) is int for value in (started, first, last)):
        return None
    return (first - started, last - first) if 0 <= started <= first < last else None


def payload_measurements(tx: dict, rx: dict | None) -> tuple[int | None, int | None]:
    if (
        rx is None or tx.get("role") != "send" or tx.get("status") != "ok" or rx.get("status") != "ok"
        or tx.get("mode") != "relay" or tx.get("relay") != "default"
        or tx.get("transport", "relay") != "relay" or tx.get("size") != BATCH
        or tx.get("route") not in RX_PINS
        or tx.get("croc_sha256") != TX_PIN or rx.get("croc_sha256") != RX_PINS[tx["route"]]
    ):
        return None, None
    sent, received = payload_window(tx), payload_window(rx)
    if sent is None or received is None:
        return None, None
    return received[0], round(tx["size"] * 8 * 1000 / sent[1])


def main() -> None:
    tx = {path.stem.removesuffix("-send"): read_jsonl(path) for path in sorted((ROOT / "runs").glob("*-send.jsonl"))}
    rx_records = [record for path in sorted((ROOT / "received").glob("*receive*.jsonl")) for record in read_jsonl(path)]
    rx_by_payload = {}
    for record in rx_records:
        if record.get("role") != "receive" or (key := receiver_key(record)) is None:
            continue
        # Prefer successful evidence to failed retries, and exact timings to progress estimates.
        rank = record.get("status") == "ok", payload_window(record) is not None
        previous = rx_by_payload.get(key)
        if previous is None or rank > (previous.get("status") == "ok", payload_window(previous) is not None):
            rx_by_payload[key] = record

    # Estimated overlap of TX batches from the same A-side progress observations.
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
        if not records:
            continue
        rows = []
        for record in records:
            rx = rx_by_payload.get(receiver_key(record)) if record.get("route") == route else None
            payload_setup_ms, payload_goodput_bps = payload_measurements(record, rx)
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
                "rx_setup_ms": payload_setup_ms,
                "tx_goodput_bps": payload_goodput_bps,
                "rx_progress_setup_ms": progress(rx, "setup_ms", "setup_ms") if rx else None,
                "tx_progress_rate_bps": progress(record, "rate_bps", "goodput_bps"),
                "rx_progress_rate_bps": progress(rx, "rate_bps", "goodput_bps") if rx else None,
                "estimated_overlap_s": overlap_s(route, record) if use.startswith("concurrent") else 0.0,
                "transport": record.get("transport", "relay"),
            })
        usable = [
            row for row in rows
            if row["use"] in ("sequential", "solo-within-repeat")
            and row["transport"] == "relay" and row["tx_status"] == row["rx_status"] == "ok"
            and row["payload_match"]
        ]
        setups = [row["rx_setup_ms"] for row in usable if row["rx_setup_ms"] is not None]
        rates = [row["tx_goodput_bps"] for row in usable if row["tx_goodput_bps"] is not None]
        progress_setups = [row["rx_progress_setup_ms"] for row in usable if row["rx_progress_setup_ms"] is not None]
        progress_rates = [row["tx_progress_rate_bps"] for row in usable if row["tx_progress_rate_bps"] is not None]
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
            "trusted_samples_used": len(rates),
            "rx_setup_ms_median": median(setups),
            "tx_goodput_bps_median": median(rates),
            "tx_goodput_bps_min": min(rates, default=None),
            "tx_goodput_bps_max": max(rates, default=None),
            "rx_progress_setup_ms_median": median(progress_setups),
            "tx_progress_rate_bps_median": median(progress_rates),
            "tx_progress_rate_bps_min": min(progress_rates, default=None),
            "tx_progress_rate_bps_max": max(progress_rates, default=None),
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
            "rx_progress_setup_ms_median": summary["receiver_setup_ms_median"],
            "rx_progress_rate_bps_median": summary["receiver_goodput_bps_median"],
            "scope": "same physical Mac; not a measurement of a two-machine LAN",
        }
    if "A-C" in routes:
        routes["A-C"]["scope"] = "C is a Linux arm64 container on the same Mac as B"

    goodput = {
        "issue": 102,
        "generated_by": "runner/summarize.py",
        "path": ("Paired relay samples only. Fields with progress are timing estimates from Croc output. "
                 "Direct-only attempts are counted separately."),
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
                                  "estimated_overlap_s": round(seconds, 3),
                                  "a_b_tx_progress_rate_bps": progress(record, "rate_bps", "goodput_bps"),
                                  "a_d_tx_progress_rate_bps": progress(other, "rate_bps", "goodput_bps")})
    groups = {
        "issue": 102,
        "generated_by": "runner/summarize.py",
        "groups": {
            "a-uplink": {
                "kind": "WAN shared",
                "routes": ["A-B", "A-C", "A-D"],
                "status": "insufficient-overlap",
                "overlapping_pairs": pairs,
                "solo_tx_progress_rate_bps_median": {
                    route: routes[route]["tx_progress_rate_bps_median"] for route in RX_PINS if route in routes
                },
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
    missing = [route for route in RX_PINS if not routes.get(route, {}).get("trusted_samples_used")]
    readiness = {
        "checks": {
            "goodput-samples": {
                "status": "blocked" if missing else "pass",
                "evidence": {"goodput-samples.json": lf_sha256(ROOT / "goodput-samples.json"), **evidence},
                "routes_missing_payload_markers": missing,
                "scope": ("Paired 8,000,000-byte relay samples on A->B, A->C and A->D using the locked builds "
                          "and first/last payload byte markers from each observer. Croc progress estimates "
                          "and same-host Docker diagnostics do not satisfy this check."),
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
