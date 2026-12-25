"""Compare PLARS modes against the same snapshot using projected completions."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import Iterable

from ..plars_selection import SharedResource, Snapshot, route_fits, route_rates, select_assignments

# Bound optional counterfactual work performed in the writer transaction.
MAX_FORECAST_WORK = 250_000


def may_forward(offer_state: str | None, allow_forward: object) -> bool:
    """A member that accepted with forwarding allowed may send the batches it holds onward."""
    return offer_state in {"ACCEPTED", "VERIFIED"} and bool(allow_forward)


def gateway_candidates(devices: Iterable) -> list[str]:
    """Members that may act as gateway, by device ID: not the origin, may transmit, online and reconciled."""
    return sorted(device.device_id for device in devices
                  if device.can_transmit and device.online and device.reconciled and not device.is_origin)


def fixed_gateway(devices: Iterable) -> str | None:
    """The forwarder a fixed ``gateway`` mode sends through: the first gateway candidate.

    Both the scheduler and relay proposals use this rule.
    """
    return next(iter(gateway_candidates(devices)), None)


@dataclass(frozen=True)
class Mode:
    name: str
    gateway: str | None = None

    def snapshot(self, snapshot: Snapshot) -> Snapshot:
        if self.name == "swarm":
            return snapshot
        sources = {device.device_id for device in snapshot.devices if device.is_origin}
        if self.gateway is not None:
            sources.add(self.gateway)
        return replace(snapshot, routes=tuple(route for route in snapshot.routes if route.source_id in sources),
                       seed_first=self.gateway is not None)


def paths_for_mode(snapshot: Snapshot, mode: Mode, relay_links: frozenset[str], *,
                   allow_relay_fallback: bool, broken: frozenset[tuple[str, str]] = frozenset(),
                   ) -> tuple[Snapshot, set[tuple[str, str, str]]]:
    """Keep authorized direct paths and let Auto use a confirmed last-resort relay.

    A ``broken`` pair may be tried again, but it holds back neither other direct
    paths nor a relay the receiver has allowed.
    """
    allowed = mode.snapshot(snapshot)
    covered, dispatchable = defaultdict(set), defaultdict(set)
    devices = {device.device_id: device for device in snapshot.devices}
    sizes = {batch.batch_id: batch.size for batch in snapshot.batches}
    available = {item.resource_id: item.available_bps for item in snapshot.resources}
    link_slots = dict(snapshot.link_slots)
    for route in snapshot.routes:
        if route.link not in relay_links and (route.source_id, route.target_id) not in broken:
            covered[route.target_id].update(route.eligible_batches & devices[route.source_id].verified_batches)
    if len(allowed.routes) < len(snapshot.routes):
        for route in allowed.routes:
            sender = devices[route.source_id]
            if (route.source_id, route.target_id) in broken:
                continue
            if route.link in relay_links or not link_slots[route.link] or 0 not in sender.tx_slot_free_in_ms:
                continue
            _, rate = route_rates(route, available)
            if rate:
                dispatchable[route.target_id].update(
                    batch for batch in route.eligible_batches & sender.verified_batches
                    if route_fits(route, sizes[batch], rate)
                )

    mode_relays = defaultdict(set)
    if allow_relay_fallback:
        for route in allowed.routes:
            if route.link in relay_links:
                mode_relays[route.target_id].update(
                    route.eligible_batches & devices[route.source_id].verified_batches,
                )

    allowed_keys = {(route.source_id, route.target_id, route.link) for route in allowed.routes}
    routes, overrides = [], set()
    for route in snapshot.routes:
        key = route.source_id, route.target_id, route.link
        batches = route.eligible_batches
        if route.link in relay_links:
            batches = batches - covered[route.target_id]
        if key not in allowed_keys:
            batches = batches & devices[route.source_id].verified_batches
            if route.link in relay_links:
                if not allow_relay_fallback:
                    continue
                batches = batches - mode_relays[route.target_id]
            else:
                batches = batches - dispatchable[route.target_id]
            if batches:
                overrides.add(key)
        if batches:
            routes.append(replace(route, eligible_batches=batches))
    return replace(allowed, routes=tuple(routes)), overrides


def projected_makespan(snapshot: Snapshot, mode: Mode, relay_links: frozenset[str]) -> int | None:
    """Simulate dispatch and verified arrival from an idle snapshot.

    Foreign reservations stay unavailable across the comparison. This job's
    projected reservations release on estimated arrival, including verification.
    """
    snapshot = replace(snapshot, devices=tuple(replace(
        device, rx_slot_free_in_ms=tuple(wait for wait in device.rx_slot_free_in_ms if wait == 0),
        tx_slot_free_in_ms=tuple(wait for wait in device.tx_slot_free_in_ms if wait == 0),
    ) for device in snapshot.devices))
    profiles = {(route.source_id, route.target_id, route.link): route for route in snapshot.routes}
    all_batches = frozenset(batch.batch_id for batch in snapshot.batches)
    running = []
    inventory = {device.device_id: set(device.verified_batches) for device in snapshot.devices}
    now = 0
    while any(device.is_target and all_batches - inventory[device.device_id]
              for device in snapshot.devices):
        tx, rx, links, bandwidth = Counter(), Counter(), Counter(), Counter()
        keys = set()
        for _, selection in running:
            key = selection.source_id, selection.target_id, selection.link
            for resource in profiles[key].resources:
                bandwidth[resource] += selection.goodput_bps
            tx[selection.source_id] += 1
            rx[selection.target_id] += 1
            links[selection.link] += 1
            keys.add((selection.target_id, selection.batch_id))

        devices = tuple(replace(
            device,
            verified_batches=frozenset(inventory[device.device_id]),
            rx_slot_free_in_ms=device.rx_slot_free_in_ms[rx[device.device_id]:],
            tx_slot_free_in_ms=device.tx_slot_free_in_ms[tx[device.device_id]:],
        ) for device in snapshot.devices)
        current = replace(
            snapshot, devices=devices, leased=frozenset(keys),
            max_selections=snapshot.max_selections - len(running),
            resources=tuple(SharedResource(item.resource_id, item.available_bps - bandwidth[item.resource_id])
                            for item in snapshot.resources),
            link_slots=tuple((link, count - links[link]) for link, count in snapshot.link_slots),
        )
        selection_snapshot, _ = paths_for_mode(current, mode, relay_links, allow_relay_fallback=True)
        result = select_assignments(selection_snapshot)
        running.extend((now + selection.finish_in_ms, selection) for selection in result.selections)
        if not running:
            return None
        now = min(finish for finish, _ in running)
        for finish, selection in running:
            if finish == now:
                inventory[selection.target_id].add(selection.batch_id)
        running = [(finish, selection) for finish, selection in running if finish > now]
    return now
