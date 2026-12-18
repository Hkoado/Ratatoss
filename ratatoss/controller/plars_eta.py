"""Estimate per-target completion from active leases and dispatchable paths."""

from collections import defaultdict
from dataclasses import dataclass, replace
from heapq import heapify, heapreplace

from ..plars_selection import Device, Route, Snapshot, route_fits, route_rates


@dataclass(frozen=True, slots=True)
class Hold:
    link: str
    resources: tuple[str, ...]
    rate_bps: int
    remaining_ms: int


def _route_windows(route: Route, sender: Device, link_slots: int, session_slots: int,
                   available: dict[str, int], holds: list[Hold]) -> tuple[tuple[int, int, int], ...]:
    if not sender.tx_slot_free_in_ms:
        return ()
    first = min(sender.tx_slot_free_in_ms)
    releases = defaultdict(list, {first: []})
    for hold in holds:
        if hold.link == route.link or session_slots == 0 or any(key in hold.resources for key in route.resources):
            releases[max(first, hold.remaining_ms)].append(hold)
    rates = {key: available[key] for key in route.resources}
    windows = []
    for start, released in sorted(releases.items()):
        session_slots += len(released)
        for hold in released:
            link_slots += int(hold.link == route.link)
            for key in hold.resources:
                if key in rates:
                    rates[key] += hold.rate_bps
        rate, budget_rate = route_rates(route, rates)
        if session_slots and link_slots and rate > 0:
            windows.append((start, rate, budget_rate))
    return tuple(windows)


def target_etas(snapshot: Snapshot, holds: list[Hold],
                deadlines: dict[tuple[str, int], int]) -> tuple[tuple[Device, ...], frozenset[str]]:
    """Project queueing on RX/TX and the releases already known to the controller."""
    senders = {device.device_id: device for device in snapshot.devices}
    routes = defaultdict(list)
    link_slots = dict(snapshot.link_slots)
    available = {item.resource_id: item.available_bps for item in snapshot.resources}
    for route in snapshot.routes:
        windows = _route_windows(route, senders[route.source_id], link_slots[route.link],
                                 snapshot.max_selections, available, holds)
        if windows:
            routes[route.target_id].append((route, windows))

    estimates = {}
    for target in snapshot.devices:
        if not target.is_target:
            continue
        rx = list(target.rx_slot_free_in_ms)
        heapify(rx)
        finishes = []
        for batch in snapshot.batches:
            if batch.batch_id in target.verified_batches:
                continue
            lease_left = deadlines.get((target.device_id, batch.batch_id))
            if lease_left is not None:
                finishes.append(lease_left)
                continue
            first = rx[0] if rx else None
            candidates = (
                max(first, start) + route.setup_ms + (batch.size * 8000 + rate - 1) // rate + route.verify_ms
                for route, windows in routes[target.device_id]
                if first is not None and batch.batch_id in route.eligible_batches
                and batch.batch_id in senders[route.source_id].verified_batches
                for start, rate, budget_rate in windows if route_fits(route, batch.size, budget_rate)
            )
            finish = min(candidates, default=None)
            if finish is None:
                break
            finishes.append(finish)
            heapreplace(rx, finish)
        else:
            estimates[target.device_id] = max(finishes, default=0)

    # A target with unavailable batches still competes for known routes. Give
    # it an ordering estimate after comparable targets until the missing path
    # becomes measurable or the starvation rule gives it a turn.
    unknown_eta = max([0, *estimates.values(), *deadlines.values()]) + 1
    devices = tuple(replace(device, eta_ms=estimates.get(device.device_id, unknown_eta))
                    if device.is_target else device for device in snapshot.devices)
    unknown = frozenset(device.device_id for device in devices
                        if device.is_target and device.device_id not in estimates)
    return devices, unknown
