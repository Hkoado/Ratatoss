"""Build one JSON-ready PLARS decision record per scheduling tick.

The record keeps the snapshot inputs, the policy, the selections, the waiting
targets, the rejected routes and any cooldown decisions, so a run can be
replayed and diagnosed. It holds identifiers, sizes, rates and times only.
Snapshot and the decision types carry no tokens, Croc codes, paths or file
content, and this module adds none.

Usage::

    result = select_assignments(snapshot)
    record = tick_record(job_id=job_id, tick=7, now_ms=clock_ms,
                         snapshot=snapshot, result=result)
    line = dumps(record)

The output does not depend on the order of the snapshot collections, so the
same inputs give byte-identical lines.
"""

import json
from typing import Any, Mapping

from .plars_cooldown import CooldownDecision
from .plars_selection import SelectionRound, Snapshot

SCHEMA = "ratatoss.plars.tick/v1"


def tick_record(*, job_id: str, tick: int, now_ms: int, snapshot: Snapshot,
                result: SelectionRound,
                cooldown: Mapping[str, CooldownDecision] | None = None) -> dict[str, Any]:
    """Return the record of one tick.

    ``now_ms`` is the controller's monotonic clock at the snapshot instant.
    ``cooldown`` maps a target ID to the cooldown decision taken for it.
    """
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("job_id must be a non-empty string")
    for name, value in (("tick", tick), ("now_ms", now_ms)):
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} must be a non-negative integer")
    if not isinstance(snapshot, Snapshot) or not isinstance(result, SelectionRound):
        raise ValueError("Expected a Snapshot and a SelectionRound")
    cooldown = dict(cooldown or {})
    for target_id, decision in cooldown.items():
        if not isinstance(target_id, str) or not target_id:
            raise ValueError("cooldown keys must be non-empty target IDs")
        if not isinstance(decision, CooldownDecision):
            raise ValueError("cooldown values must be CooldownDecision")

    selections = [
        {
            "source_id": item.source_id,
            "target_id": item.target_id,
            "batch_id": item.batch_id,
            "goodput_bps": item.goodput_bps,
            "finish_in_ms": item.finish_in_ms,
            "wan_bytes": item.wan_bytes,
            "origin_bytes": item.origin_bytes,
            **({"link": item.link} if item.link else {}),
        }
        for item in result.selections
    ]
    return {
        "schema": SCHEMA,
        "job_id": job_id,
        "tick": tick,
        "now_ms": now_ms,
        "policy": {
            "target_order": snapshot.target_order,
            "seed_first": snapshot.seed_first,
            "tolerance_ms": snapshot.tolerance_ms,
            "lease_budget_ms": snapshot.lease_budget_ms,
            "lease_margin_ms": snapshot.lease_margin_ms,
            "starvation_ms": snapshot.starvation_ms,
            **({"max_selections": snapshot.max_selections} if snapshot.max_selections is not None else {}),
            # PLARS selection only assigns batches a target is missing.
            "redundant_replication": False,
        },
        "inputs": {
            "batches": [
                {"batch_id": batch.batch_id, "size": batch.size}
                for batch in sorted(snapshot.batches, key=lambda batch: batch.batch_id)
            ],
            "devices": [
                {
                    "device_id": device.device_id,
                    "online": device.online,
                    "reconciled": device.reconciled,
                    "is_target": device.is_target,
                    "can_transmit": device.can_transmit,
                    "is_origin": device.is_origin,
                    "eta_ms": device.eta_ms,
                    "verify_ms": device.verify_ms,
                    "idle_ms": device.idle_ms,
                    **({"reach": device.reach} if device.reach else {}),
                    **({"failed_ago_ms": device.failed_ago_ms} if device.failed_ago_ms is not None else {}),
                    "verified_batches": sorted(device.verified_batches),
                    "rx_slot_free_in_ms": sorted(device.rx_slot_free_in_ms),
                    "tx_slot_free_in_ms": sorted(device.tx_slot_free_in_ms),
                }
                for device in sorted(snapshot.devices, key=lambda device: device.device_id)
            ],
            "routes": [
                {
                    "source_id": route.source_id,
                    "target_id": route.target_id,
                    "goodput_bps": route.goodput_bps,
                    "setup_ms": route.setup_ms,
                    "wan": route.wan,
                    "resources": sorted(route.resources),
                    **({
                        "link": route.link,
                        "verify_ms": route.verify_ms,
                        "lease_budget_ms": route.lease_budget_ms,
                        "lease_margin_ms": route.lease_margin_ms,
                        "lease_setup_ms": route.lease_setup_ms,
                        **({"lease_goodput_bps": route.lease_goodput_bps}
                           if route.lease_goodput_bps is not None else {}),
                        "eligible_batches": sorted(route.eligible_batches)
                        if route.eligible_batches is not None else None,
                        **({"session_limit": route.session_limit} if route.session_limit is not None else {}),
                    } if route.link else {}),
                }
                for route in sorted(snapshot.routes,
                                    key=lambda route: (route.source_id, route.target_id, route.link))
            ],
            "resources": [
                {"resource_id": resource.resource_id, "available_bps": resource.available_bps}
                for resource in sorted(snapshot.resources, key=lambda resource: resource.resource_id)
            ],
            "leased": [
                {"target_id": target_id, "batch_id": batch_id}
                for target_id, batch_id in sorted(snapshot.leased)
            ],
            **({"link_slots": dict(snapshot.link_slots)} if snapshot.link_slots else {}),
        },
        "selections": selections,
        "waiting": [
            {"target_id": item.target_id, "reason": item.reason} for item in result.waiting
        ],
        "rejected": [
            {"source_id": item.source_id, "target_id": item.target_id, "reason": item.reason}
            for item in result.rejected
        ],
        "cooldown": [
            {
                "target_id": target_id,
                "action": decision.action,
                "reason": decision.reason,
                "gain_ms": decision.gain_ms,
                "gain_permille": decision.gain_permille,
                "cooldown_left_ms": decision.cooldown_left_ms,
            }
            for target_id, decision in sorted(cooldown.items())
        ],
        "totals": {
            "selected": len(selections),
            "wan_bytes": sum(item["wan_bytes"] for item in selections),
            "origin_bytes": sum(item["origin_bytes"] for item in selections),
        },
    }


def dumps(record: Mapping[str, Any]) -> str:
    """Serialize a record as one canonical JSON line."""
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3


def append_lines(path, lines, *, max_bytes: int = LOG_MAX_BYTES, backups: int = LOG_BACKUPS) -> None:
    """Append whole JSONL lines, rotating before the file would exceed max_bytes."""
    data = "".join(lines).encode("utf-8")
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        size = 0
    if size and size + len(data) > max_bytes:
        for index in range(backups, 0, -1):
            older = path.with_name(f"{path.name}.{index}")
            newer = path if index == 1 else path.with_name(f"{path.name}.{index - 1}")
            if newer.exists():
                newer.replace(older)
    with path.open("ab") as log:
        log.write(data)
