"""Compare PLARS modes against the same snapshot using projected completions."""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from ..plars_selection import SharedResource, Snapshot, select_assignments

# Bound optional counterfactual work performed in the writer transaction.
MAX_FORECAST_WORK = 250_000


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


def prefer_direct_paths(snapshot: Snapshot, relay_links: frozenset[str]) -> Snapshot:
    """Keep a consented relay only for batches with no viable direct sender."""
    covered = defaultdict(set)
    inventory = {device.device_id: device.verified_batches for device in snapshot.devices}
    for route in snapshot.routes:
        if route.link not in relay_links:
            covered[route.target_id].update(route.eligible_batches & inventory[route.source_id])
    routes = []
    for route in snapshot.routes:
        if route.link in relay_links:
            route = replace(route, eligible_batches=route.eligible_batches - covered[route.target_id])
        if route.eligible_batches:
            routes.append(route)
    return replace(snapshot, routes=tuple(routes))


def projected_makespan(snapshot: Snapshot, relay_links: frozenset[str]) -> int | None:
    """Simulate dispatch and verified arrival from an idle snapshot.

    Reuse the actual selector at each projected completion. Bandwidth and
    slots remain held until estimated arrival, including verification.
    """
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
        result = select_assignments(prefer_direct_paths(current, relay_links))
        running.extend((now + selection.finish_in_ms, selection) for selection in result.selections)
        if not running:
            return None
        now = min(finish for finish, _ in running)
        for finish, selection in running:
            if finish == now:
                inventory[selection.target_id].add(selection.batch_id)
        running = [(finish, selection) for finish, selection in running if finish > now]
    return now
