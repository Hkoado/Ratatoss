"""Choose one round of PLARS assignments from an immutable resource snapshot.

The function is pure: it reads a snapshot and returns the assignments to grant
now, plus the targets that should wait. The caller supplies measured setup,
goodput, target ETA, held load and tolerance values. The controller still
checks consent and leases inside its own transaction when it grants work.

All times are integer milliseconds relative to the snapshot instant. Rates are
payload bits per second. Iteration follows sorted identifiers, so the result
does not depend on the order of the input collections.

The policy fields on Snapshot default to the base PLARS plan: the target with
the highest ETA goes first and no capacity is held for seeding. ADR 0003
proposes, for large files, seeding distinct batches from the origin first and
then favoring the target with the shorter remaining ETA. The caller opts in
with ``seed_first`` and ``target_order`` and can keep slow targets moving
with ``starvation_ms``. Every threshold stays caller supplied.
"""

from dataclasses import dataclass
from typing import Iterable

from .lease_profile import MAX_SESSION_BATCHES, evaluate_lease_budget

WAIT_FOR_SLOT = "WAIT_FOR_SLOT"
NO_CANDIDATE = "NO_CANDIDATE"
# The target waits because every option it has would outrun the lease budget.
LEASE_BUDGET = "LEASE_BUDGET"
# A route was skipped because a shared resource on it has no bandwidth left.
NO_BANDWIDTH = "NO_BANDWIDTH"

LONGEST_ETA_FIRST = "LONGEST_ETA_FIRST"
SHORTEST_ETA_FIRST = "SHORTEST_ETA_FIRST"
TARGET_ORDERS = frozenset({LONGEST_ETA_FIRST, SHORTEST_ETA_FIRST})


@dataclass(frozen=True, slots=True)
class Batch:
    batch_id: int
    size: int


@dataclass(frozen=True, slots=True)
class Device:
    """One job member as seen by the scheduler.

    Each slot tuple holds one entry per configured slot with the milliseconds
    until that slot is free, so 0 means free now and held load is positive.
    An empty tuple disables the direction.
    """

    device_id: str
    online: bool
    reconciled: bool
    verified_batches: frozenset[int]
    rx_slot_free_in_ms: tuple[int, ...] = ()
    tx_slot_free_in_ms: tuple[int, ...] = ()
    is_target: bool = False
    can_transmit: bool = False
    is_origin: bool = False
    eta_ms: int = 0
    verify_ms: int = 0
    # Time since this target last gained a batch, or since it accepted, tracked
    # by the caller across rounds. Compared with Snapshot.starvation_ms.
    idle_ms: int = 0
    # Age of a failed session after which no other target had its turn yet.
    # None once another target was served or this one gained a batch.
    failed_ago_ms: int | None = None
    reach: int = 0


@dataclass(frozen=True, slots=True)
class Route:
    """A permitted directed path with its measured or configured estimates."""

    source_id: str
    target_id: str
    goodput_bps: int
    setup_ms: int
    wan: bool = False
    resources: tuple[str, ...] = ()
    link: str = ""
    verify_ms: int | None = None
    lease_budget_ms: int | None = None
    lease_margin_ms: int = 0
    lease_setup_ms: int | None = None
    eligible_batches: frozenset[int] | None = None
    lease_goodput_bps: int | None = None
    # The controller can carry the contiguous missing run in one session on
    # this route. Options then rank, and grants reserve, the whole run.
    session_runs: bool = False
    # The most batches one session may carry here, so a waiting receiver gets
    # its turn at the end of it. None keeps only the technical limit.
    session_limit: int | None = None


@dataclass(frozen=True, slots=True)
class SharedResource:
    """A shared bottleneck such as an uplink, branch WAN, access point or relay."""

    resource_id: str
    available_bps: int


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Inputs for one round plus the caller's policy choices.

    ``lease_budget_ms`` is the time a granted transfer may use, typically the
    earlier of the run lease and the adapter timeout. An option needs setup,
    transfer, verification and ``lease_margin_ms`` to fit it. None disables
    the check.

    ``starvation_ms`` keeps a slow target progressing under any target order:
    a target whose ``idle_ms`` reached it is visited before the others, the
    longest idle first. None disables the rule.

    ``opening_batches`` is the size of the first short run each target gets.
    None keeps the plain order.
    """

    batches: tuple[Batch, ...]
    devices: tuple[Device, ...]
    routes: tuple[Route, ...]
    resources: tuple[SharedResource, ...] = ()
    leased: frozenset[tuple[str, int]] = frozenset()
    tolerance_ms: int = 0
    target_order: str = LONGEST_ETA_FIRST
    seed_first: bool = False
    lease_budget_ms: int | None = None
    lease_margin_ms: int = 0
    starvation_ms: int | None = None
    link_slots: tuple[tuple[str, int], ...] = ()
    max_selections: int | None = None
    opening_batches: int | None = None


@dataclass(frozen=True, slots=True)
class Selection:
    source_id: str
    target_id: str
    batch_id: int
    goodput_bps: int
    finish_in_ms: int
    wan_bytes: int
    origin_bytes: int
    link: str = ""
    # The run that finish_in_ms and the byte totals describe, first batch
    # first. A single batch unless the route carries session runs.
    batch_ids: tuple[int, ...] = ()
    # The ETA goodput behind finish_in_ms, for re-estimating a shorter run.
    rate_bps: int = 0


@dataclass(frozen=True, slots=True)
class Waiting:
    target_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class Rejection:
    """A route that offered a target no option when last considered this round."""

    source_id: str
    target_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class SelectionRound:
    selections: tuple[Selection, ...]
    waiting: tuple[Waiting, ...]
    rejected: tuple[Rejection, ...] = ()


@dataclass(frozen=True, slots=True)
class _Span:
    """A run one session can carry, with its payload and repeated batches.

    ``rank`` holds the sessions and payload of all contiguous batches when
    the run is only a turn of them.
    """
    run: range
    size: int
    repeated: int = 0
    rank: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class _Option:
    source_id: str
    batch_id: int
    wait_ms: int
    transfer_end_ms: int
    finish_ms: int
    goodput_bps: int
    wan_bytes: int
    origin_bytes: int
    # Batches of a limited run that a forwarder already holds or is receiving.
    repeated: int
    route: Route
    batch_ids: range
    size: int
    rate_bps: int
    # Finish, WAN bytes and origin bytes compared when choosing.
    rank: tuple[int, int, int]


def select_assignments(snapshot: Snapshot) -> SelectionRound:
    """Return the assignments to grant now for one scheduling round.

    Targets are visited in passes in ``target_order``, then device ID. With
    the default LONGEST_ETA_FIRST the target with the highest ETA goes first.
    Targets idle for at least ``starvation_ms`` go before all others.
    Each pass gives a target at most one assignment. For the visited target,
    the option with the earliest finish wins, where finish adds slot wait,
    setup, transfer at the usable goodput and verification. Options within
    the tolerance of the earliest finish are ranked by fewer WAN bytes, fewer
    origin bytes, then batch ID and source ID.

    If the winning option must wait for a busy slot, its batch, or its whole
    run on a session route, stays for that faster path. Options that start now on a different batch are first kept
    only when granting them leaves the waiting option's finish unchanged, and
    the target takes the best of those. Otherwise the target waits for this
    round. Every
    selection reserves its slots, shared bandwidth and key before the next
    choice.

    Starved targets are ordered by the longest ``idle_ms`` first, then by
    ``target_order`` and device ID. A starved target with ``failed_ago_ms``
    lets the other starved targets go first, and those that failed take turns
    by the oldest failure.

    With ``seed_first``, each starved target first takes its first regular
    pass, so seeding cannot claim the origin before a target past the
    threshold has been considered. A seeding phase follows. In each of its
    passes a target that may transmit can take one batch from an origin on
    slots free now, limited to batches that no other device has verified or
    holds a lease for, and that the target could forward to another target
    still missing it. Forwarding counts only when that route's setup,
    transfer at its usable goodput (the route goodput capped by what its
    shared resources have left, as for regular options), the other target's
    verification and the lease margin fit the lease budget. Each seeded batch goes to one target
    only, so the origin spreads distinct batches that peers can forward. The
    regular passes then share what capacity is left, including origin routes
    to targets that cannot forward.

    On a route with ``session_runs`` an option covers the contiguous run of
    missing batches the source can send around its batch. Its finish and byte
    totals use the whole run, and a grant reserves the whole run for that
    target, so one receiver is not split across sessions. For a target with
    such a route, the other routes still grant one batch but are ranked as one
    session per batch of the same run, so options compare the same data.
    Seeding still offers single batches, so the origin spreads distinct
    batches to forwarders.

    ``session_limit`` caps that run. The capped route still ranks as all the
    sessions its contiguous batches need, so it compares the same data as an
    uncapped route. A capped run starts at its batch, seeding
    on such a route offers whole runs of unseeded batches, and equally good
    runs to a target that may forward prefer batches its peers do not have.

    With ``opening_batches`` a target missing at most that many goes first.
    On a capped route a target without batches opens at the end of the file
    once another one has some, so what it still misses stays one contiguous
    run. Targets that can forward to more others (``reach``) go before the rest.

    Routes that offered a target no option when last considered are listed
    in ``rejected`` with NO_BANDWIDTH or LEASE_BUDGET. A target without any
    option waits with LEASE_BUDGET when the lease budget ruled out one of its
    routes, otherwise with NO_CANDIDATE.
    """
    _validate(snapshot)
    sizes = {batch.batch_id: batch.size for batch in snapshot.batches}
    devices = {device.device_id: device for device in snapshot.devices}
    routes = {}
    for route in sorted(snapshot.routes, key=lambda route: route.link):
        routes.setdefault((route.source_id, route.target_id), []).append(route)
    available = {resource.resource_id: resource.available_bps for resource in snapshot.resources}
    rx_slots = {key: list(device.rx_slot_free_in_ms) for key, device in devices.items()}
    tx_slots = {key: list(device.tx_slot_free_in_ms) for key, device in devices.items()}
    reserved = set(snapshot.leased)
    link_slots = dict(snapshot.link_slots)
    limits = (snapshot.lease_budget_ms, snapshot.lease_margin_ms)
    session_targets = {route.target_id for route in snapshot.routes if route.session_runs}
    sign = 1 if snapshot.target_order == SHORTEST_ETA_FIRST else -1
    starvation = snapshot.starvation_ms

    def starved(device: Device) -> bool:
        return starvation is not None and device.idle_ms >= starvation

    # A target about to finish goes first, then the one that can forward to
    # most others. Starved targets follow, the longest idle leading.
    opening = snapshot.opening_batches

    def finishing(device: Device) -> bool:
        missing = len(sizes) - len(device.verified_batches | {
            batch_id for target_id, batch_id in snapshot.leased if target_id == device.device_id})
        return opening is not None and 0 < missing <= opening

    def from_end(target: Device) -> bool:
        """A later target opens at the end of the file, so the rest stays one run."""
        return opening is not None and not target.verified_batches and any(
            device.verified_batches or any(target_id == device.device_id for target_id, _ in reserved)
            for device in devices.values() if not device.is_origin and device.device_id != target.device_id)

    targets = sorted(
        (device for device in devices.values()
         if device.is_target and device.online and device.reconciled and device.rx_slot_free_in_ms),
        key=lambda device: (
            not finishing(device),
            -device.reach,
            not starved(device),
            starved(device) and device.failed_ago_ms is not None,
            -(device.failed_ago_ms or 0) if starved(device) else 0,
            -device.idle_ms if starved(device) else 0,
            sign * device.eta_ms,
            device.device_id,
        ),
    )
    sources = sorted(
        (device for device in devices.values()
         if device.can_transmit and device.online and device.reconciled and device.tx_slot_free_in_ms),
        key=lambda device: device.device_id,
    )

    selections: list[Selection] = []
    granted: set[str] = set()

    def missing_for(target: Device) -> list[int]:
        return sorted(
            batch_id for batch_id in sizes
            if batch_id not in target.verified_batches
            and (target.device_id, batch_id) not in reserved
        )

    def held_by_peers(target: Device) -> frozenset[int]:
        """Batches that repeat work when the origin sends them to this forwarder."""
        if not target.can_transmit or not any(
            route.session_limit is not None and route.target_id == target.device_id for route in snapshot.routes
        ):
            return frozenset()
        held = {batch_id for device in devices.values()
                if not device.is_origin and device.device_id != target.device_id
                for batch_id in device.verified_batches}
        held.update(batch_id for target_id, batch_id in reserved if target_id != target.device_id)
        return frozenset(held)

    def grant(choice: _Option, target: Device) -> None:
        _reserve(choice, target.device_id, rx_slots, tx_slots, available, link_slots)
        reserved.update((target.device_id, batch_id) for batch_id in choice.batch_ids)
        granted.add(target.device_id)
        selections.append(Selection(
            source_id=choice.source_id,
            target_id=target.device_id,
            batch_id=choice.batch_id,
            goodput_bps=choice.goodput_bps,
            finish_in_ms=choice.finish_ms,
            wan_bytes=choice.wan_bytes,
            origin_bytes=choice.origin_bytes,
            link=choice.route.link,
            batch_ids=tuple(choice.batch_ids),
            rate_bps=choice.rate_bps,
        ))

    def has_capacity() -> bool:
        return snapshot.max_selections is None or len(selections) < snapshot.max_selections

    waiting: dict[str, str] = {}
    rejected: dict[tuple[str, str], str] = {}

    def visit(target: Device) -> bool:
        """Give the target at most one regular assignment; tell whether it got one."""
        if target.device_id in waiting:
            return False
        missing = missing_for(target)
        if not missing:
            return False
        if not has_capacity():
            waiting[target.device_id] = WAIT_FOR_SLOT
            return False
        options = list(_options(target, missing, sources, sizes, routes, available,
                                rx_slots, tx_slots, limits, link_slots, rejected,
                                runs=target.device_id in session_targets, held=held_by_peers(target)))
        if not options:
            if target.device_id not in granted:
                reasons = {reason for (_, target_id), reason in rejected.items()
                           if target_id == target.device_id}
                waiting[target.device_id] = next(
                    (reason for reason in (WAIT_FOR_SLOT, LEASE_BUDGET) if reason in reasons), NO_CANDIDATE,
                )
            return False
        choice = _choose(options, snapshot.tolerance_ms, from_end(target))
        if choice.wait_ms:
            held = choice
            immediate = [
                option for option in options
                if not option.wait_ms and not _overlaps(option.batch_ids, held.batch_ids)
                and not _delays(held, option, target, devices[held.source_id],
                                sizes, available, rx_slots, tx_slots, limits, link_slots)
            ]
            if not immediate:
                waiting[target.device_id] = WAIT_FOR_SLOT
                return False
            choice = _choose(immediate, snapshot.tolerance_ms)
        grant(choice, target)
        return True

    def forwards(target: Device, batch_id: int) -> bool:
        """Tell whether the target could pass the batch on within the lease budget."""
        for other in targets:
            if batch_id in other.verified_batches or (other.device_id, batch_id) in reserved:
                continue
            for route in routes.get((target.device_id, other.device_id), ()):
                option = _option(other, target, route, batch_id, sizes[batch_id],
                                 available, rx_slots, tx_slots, limits, link_slots)
                if isinstance(option, _Option):
                    return True
        return False

    # Targets already given their first regular pass, mapped to whether it granted.
    visited_first: dict[str, bool] = {}
    origins = [source for source in sources if source.is_origin]
    if snapshot.seed_first and origins:
        # Starved targets take their regular pass before seeding claims the
        # origin, so a batch already seeded to a peer can still reach them.
        for target in targets:
            if starved(target):
                visited_first[target.device_id] = visit(target)

        seeded = {batch_id for device in devices.values() if not device.is_origin
                  for batch_id in device.verified_batches}
        seeded.update(batch_id for target_id, batch_id in reserved
                      if not devices[target_id].is_origin)
        # Seed a batch only to a target that can forward that batch to another
        # target missing it, so the origin sends each batch once.
        source_ids = {source.device_id for source in sources}
        progress = True
        while progress:
            progress = False
            for target in targets:
                if target.device_id not in source_ids or target.device_id in waiting or not has_capacity():
                    continue
                missing = [batch_id for batch_id in missing_for(target)
                           if batch_id not in seeded and forwards(target, batch_id)]
                limited = any(route.session_runs and route.session_limit is not None for origin in origins
                              for route in routes.get((origin.device_id, target.device_id), ()))
                options = [
                    option for option in _options(target, missing, origins, sizes, routes, available,
                                                  rx_slots, tx_slots, limits, link_slots, None, runs=limited)
                    if not option.wait_ms
                ]
                if not options:
                    continue
                choice = _choose(options, snapshot.tolerance_ms, from_end(target))
                grant(choice, target)
                seeded.update(choice.batch_ids)
                progress = True

    progress = True
    while progress:
        progress = False
        for target in targets:
            if target.device_id in visited_first:
                progress = visited_first.pop(target.device_id) or progress
                continue
            progress = visit(target) or progress

    return SelectionRound(
        selections=tuple(selections),
        waiting=tuple(Waiting(target_id, reason) for target_id, reason in sorted(waiting.items())),
        rejected=tuple(Rejection(source_id, target_id, reason)
                       for (source_id, target_id), reason in sorted(rejected.items())),
    )


def _options(target: Device, missing: list[int], sources: list[Device], sizes: dict[int, int],
             routes: dict[tuple[str, str], list[Route]], available: dict[str, int],
             rx_slots: dict[str, list[int]], tx_slots: dict[str, list[int]],
             limits: tuple[int | None, int], link_slots: dict[str, int],
             rejected: dict[tuple[str, str], str] | None, *, runs: bool = False,
             held: frozenset[int] = frozenset()) -> Iterable[_Option]:
    """Yield the usable options and record, per route, why none was usable.

    With ``runs`` the target has a route that carries session runs, so every
    route to it is ranked on the contiguous run its source could send.
    """
    for source in sources:
        if source.device_id == target.device_id:
            continue
        reason = None
        found = False
        for route in routes.get((source.device_id, target.device_id), ()):
            spans = _spans(missing, target, source, route, sizes, available, held) if runs else {}
            for batch_id in missing:
                if batch_id not in source.verified_batches:
                    continue
                option = _option(target, source, route, batch_id, sizes[batch_id],
                                 available, rx_slots, tx_slots, limits, link_slots,
                                 span=spans.get(batch_id), carries=route.session_runs)
                if isinstance(option, str):
                    reason = reason or option
                    continue
                found = True
                yield option
        if rejected is not None:
            key = (source.device_id, target.device_id)
            if found:
                rejected.pop(key, None)
            elif reason is not None:
                rejected[key] = reason


def _spans(missing: list[int], target: Device, source: Device, route: Route, sizes: dict[int, int],
           available: dict[str, int], held: frozenset[int]) -> dict[int, _Span]:
    """Map each batch the route can carry to its contiguous run.

    ``missing`` is sorted. One pass with running totals keeps this linear in
    the batch count, and batches of one run share its range. A batch that does
    not fit the lease on its own ends a run, as it does in the controller.
    """
    _, budget_rate = route_rates(route, available)
    if budget_rate <= 0:
        return {}
    verify_ms = target.verify_ms if route.verify_ms is None else route.verify_ms
    fitting = {size for size in set(sizes.values()) if route_fits(route, size, budget_rate, verify_ms)}
    carried = [batch_id for batch_id in missing if batch_id in source.verified_batches and (
        route.eligible_batches is None or batch_id in route.eligible_batches
    ) and sizes[batch_id] in fitting]
    held = held if source.is_origin else frozenset()
    limit = MAX_SESSION_BATCHES if route.session_limit is None else min(route.session_limit, MAX_SESSION_BATCHES)
    spans: dict[int, _Span] = {}
    start = 0
    while start < len(carried):
        end = start
        while end + 1 < len(carried) and carried[end + 1] == carried[end] + 1:
            end += 1
        block = carried[start:end + 1]
        totals, repeats = [0], [0]
        for batch_id in block:
            totals.append(totals[-1] + sizes[batch_id])
            repeats.append(repeats[-1] + (batch_id in held))
        if len(block) <= limit:
            span = _Span(range(block[0], block[-1] + 1), totals[-1], repeats[-1])
            spans.update(dict.fromkeys(block, span))
        else:
            # Same window as the controller: back toward the start, then on. A
            # turn limit goes on from the batch, so runs can differ per target.
            for index, batch_id in enumerate(block):
                first = (max(0, index - limit + 1) if route.session_limit is None
                         else min(index, len(block) - limit))
                last = min(len(block) - 1, first + limit - 1)
                run = range(block[first], block[last] + 1), totals[last + 1] - totals[first]
                spans[batch_id] = _Span(
                    *run, repeats[last + 1] - repeats[first],
                    rank=None if route.session_limit is None else (-(-len(block) // limit), totals[-1]),
                )
        start = end + 1
    return spans


def _option(target: Device, source: Device, route: Route, batch_id: int, size: int,
            available: dict[str, int], rx_slots: dict[str, list[int]],
            tx_slots: dict[str, list[int]], limits: tuple[int | None, int],
            link_slots: dict[str, int], *, span: _Span | None = None,
            carries: bool = False) -> _Option | str:
    """Return the option, or the reason it is not usable.

    Every batch must fit the lease on its own, since a session lease scales
    with the batch count. ``span`` is the run around the batch. A route that
    ``carries`` it grants and times the whole run. Another route grants the
    batch alone but ranks as one session per batch of the same run, so a
    short batch cannot rank a route for data it would move slowly.
    """
    if route.eligible_batches is not None and batch_id not in route.eligible_batches:
        return NO_CANDIDATE
    if route.link and link_slots[route.link] <= 0:
        return WAIT_FOR_SLOT
    goodput, budget_rate = route_rates(route, available)
    if goodput <= 0:
        return NO_BANDWIDTH
    work_ms = route.setup_ms + _transfer_ms(size, goodput)
    budget_ms, margin_ms = limits
    verify_ms = target.verify_ms if route.verify_ms is None else route.verify_ms
    if not route_fits(route, size, budget_rate, verify_ms):
        return LEASE_BUDGET
    if budget_ms is not None and work_ms + verify_ms + margin_ms > budget_ms:
        return LEASE_BUDGET
    span = span or _Span(range(batch_id, batch_id + 1), size)
    granted, payload = (span.run, span.size) if carries else (range(batch_id, batch_id + 1), size)
    wait = max(min(rx_slots[target.device_id]), min(tx_slots[source.device_id]))
    transfer_end = wait + route.setup_ms + _transfer_ms(payload, goodput)
    finish = transfer_end + verify_ms
    sessions, rank_size = span.rank or (1, span.size)
    if not carries:
        sessions = len(span.run)
    rank_ms = wait + sessions * route.setup_ms + _transfer_ms(rank_size, goodput) + verify_ms
    return _Option(
        source_id=source.device_id,
        batch_id=batch_id,
        wait_ms=wait,
        transfer_end_ms=transfer_end,
        finish_ms=finish,
        goodput_bps=max(goodput, budget_rate),
        wan_bytes=payload if route.wan else 0,
        origin_bytes=payload if source.is_origin else 0,
        repeated=span.repeated,
        route=route,
        batch_ids=granted,
        size=payload,
        rate_bps=goodput,
        rank=(rank_ms, rank_size if route.wan else 0, rank_size if source.is_origin else 0),
    )


def route_fits(route: Route, size: int, goodput: int, verify_ms: int = 0) -> bool:
    if route.lease_budget_ms is None:
        return True
    return evaluate_lease_budget(
        batch_bytes=size, min_goodput_bps=goodput,
        remaining_lease_ms=route.lease_budget_ms, remaining_adapter_ms=route.lease_budget_ms,
        remaining_setup_ms=route.setup_ms if route.lease_setup_ms is None else route.lease_setup_ms,
        verify_commit_ms=verify_ms if route.verify_ms is None else route.verify_ms,
        margin_ms=route.lease_margin_ms,
    ).fits


def _delays(held: _Option, grant: _Option, target: Device, held_source: Device,
            sizes: dict[int, int], available: dict[str, int], rx_slots: dict[str, list[int]],
            tx_slots: dict[str, list[int]], limits: tuple[int | None, int],
            link_slots: dict[str, int]) -> bool:
    """Tell whether granting now would make the held faster option finish later."""
    rx = {target.device_id: list(rx_slots[target.device_id])}
    tx = {key: list(tx_slots[key]) for key in {held.source_id, grant.source_id}}
    budget = dict(available)
    slots = dict(link_slots)
    _reserve(grant, target.device_id, rx, tx, budget, slots)
    after = _option(target, held_source, held.route,
                    held.batch_id, sizes[held.batch_id], budget, rx, tx, limits, slots,
                    span=_Span(held.batch_ids, held.size), carries=True)
    return isinstance(after, str) or after.finish_ms > held.finish_ms


def _overlaps(first: range, second: range) -> bool:
    """Tell whether two runs of consecutive batch IDs share a batch."""
    return max(first.start, second.start) < min(first.stop, second.stop)


def _reserve(option: _Option, target_id: str, rx_slots: dict[str, list[int]],
             tx_slots: dict[str, list[int]], available: dict[str, int],
             link_slots: dict[str, int]) -> None:
    _reserve_slot(tx_slots[option.source_id], option.transfer_end_ms)
    _reserve_slot(rx_slots[target_id], option.finish_ms)
    for resource_id in option.route.resources:
        available[resource_id] -= option.goodput_bps
    if option.route.link:
        link_slots[option.route.link] -= 1


def _choose(options: list[_Option], tolerance_ms: int, from_end: bool = False) -> _Option:
    earliest = min(option.rank[0] for option in options)
    tied = (option for option in options if option.rank[0] <= earliest + tolerance_ms)
    return min(tied, key=lambda option: (
        option.rank[1], option.rank[2], option.repeated,
        -option.batch_id if from_end and option.route.session_limit is not None else option.batch_id,
        option.source_id, option.route.link,
    ))


def _reserve_slot(slots: list[int], busy_until_ms: int) -> None:
    slots[slots.index(min(slots))] = busy_until_ms


def route_rates(route: Route, available: dict[str, int]) -> tuple[int, int]:
    """Return the ETA and lease rates under the same remaining resource limits."""
    budget_rate = route.lease_goodput_bps or route.goodput_bps
    capacity = min((available[key] for key in route.resources),
                   default=max(route.goodput_bps, budget_rate))
    return min(route.goodput_bps, capacity), min(budget_rate, capacity)


def transfer_ms(size: int, goodput_bps: int) -> int:
    """Return the ceiling of the time to move size bytes at goodput_bps."""
    return _transfer_ms(size, goodput_bps)


def _transfer_ms(size: int, goodput_bps: int) -> int:
    return (size * 8 * 1000 + goodput_bps - 1) // goodput_bps


def _validate(snapshot: Snapshot) -> None:
    if not isinstance(snapshot, Snapshot):
        raise ValueError("Expected a Snapshot")
    _integer("tolerance_ms", snapshot.tolerance_ms, 0)
    if snapshot.target_order not in TARGET_ORDERS:
        raise ValueError(f"target_order must be one of {sorted(TARGET_ORDERS)}")
    if type(snapshot.seed_first) is not bool:
        raise ValueError("seed_first must be a boolean")
    if snapshot.lease_budget_ms is not None:
        _integer("lease_budget_ms", snapshot.lease_budget_ms, 1)
    _integer("lease_margin_ms", snapshot.lease_margin_ms, 0)
    if snapshot.starvation_ms is not None:
        _integer("starvation_ms", snapshot.starvation_ms, 0)

    batch_ids = set()
    for batch in snapshot.batches:
        _integer("batch_id", batch.batch_id, 0)
        _integer("batch size", batch.size, 1)
        if batch.batch_id in batch_ids:
            raise ValueError(f"Duplicate batch {batch.batch_id}")
        batch_ids.add(batch.batch_id)

    device_ids = set()
    for device in snapshot.devices:
        _identifier("device_id", device.device_id)
        if device.device_id in device_ids:
            raise ValueError(f"Duplicate device {device.device_id}")
        device_ids.add(device.device_id)
        for name in ("online", "reconciled", "is_target", "can_transmit", "is_origin"):
            if type(getattr(device, name)) is not bool:
                raise ValueError(f"{name} must be a boolean")
        _integer("eta_ms", device.eta_ms, 0)
        _integer("verify_ms", device.verify_ms, 0)
        _integer("idle_ms", device.idle_ms, 0)
        if device.failed_ago_ms is not None:
            _integer("failed_ago_ms", device.failed_ago_ms, 0)
        _integer("reach", device.reach, 0)
        for name in ("rx_slot_free_in_ms", "tx_slot_free_in_ms"):
            slots = getattr(device, name)
            if not isinstance(slots, tuple):
                raise ValueError(f"{name} must be a tuple")
            for value in slots:
                _integer(name, value, 0)
        if not isinstance(device.verified_batches, frozenset):
            raise ValueError("verified_batches must be a frozenset")
        if not device.verified_batches <= batch_ids:
            raise ValueError(f"Device {device.device_id} reports an unknown batch")

    resource_ids = set()
    for resource in snapshot.resources:
        _identifier("resource_id", resource.resource_id)
        _integer("available_bps", resource.available_bps, 0)
        if resource.resource_id in resource_ids:
            raise ValueError(f"Duplicate resource {resource.resource_id}")
        resource_ids.add(resource.resource_id)

    link_slots = dict(snapshot.link_slots)
    if len(link_slots) != len(snapshot.link_slots):
        raise ValueError("Duplicate link slot group")
    for link, count in link_slots.items():
        _identifier("link", link)
        _integer("link slots", count, 0)
    if snapshot.opening_batches is not None:
        _integer("opening_batches", snapshot.opening_batches, 1)
    if snapshot.max_selections is not None:
        _integer("max_selections", snapshot.max_selections, 0)

    route_keys = set()
    for route in snapshot.routes:
        key = (route.source_id, route.target_id)
        if not set(key) <= device_ids or route.source_id == route.target_id:
            raise ValueError(f"Invalid route {route.source_id} -> {route.target_id}")
        route_key = (*key, route.link)
        if route_key in route_keys:
            raise ValueError(f"Duplicate route {route.source_id} -> {route.target_id}")
        route_keys.add(route_key)
        _integer("goodput_bps", route.goodput_bps, 1)
        if route.lease_goodput_bps is not None:
            _integer("lease_goodput_bps", route.lease_goodput_bps, 1)
        _integer("setup_ms", route.setup_ms, 0)
        if type(route.wan) is not bool:
            raise ValueError("wan must be a boolean")
        if type(route.session_runs) is not bool:
            raise ValueError("session_runs must be a boolean")
        if route.session_limit is not None:
            _integer("session_limit", route.session_limit, 1)
        if not isinstance(route.resources, tuple) or not set(route.resources) <= resource_ids:
            raise ValueError(f"Route {route.source_id} -> {route.target_id} uses an unknown resource")
        if len(set(route.resources)) != len(route.resources):
            raise ValueError(f"Route {route.source_id} -> {route.target_id} repeats a resource")
        if route.link and route.link not in link_slots:
            raise ValueError(f"Route uses an unknown link: {route.link}")
        if route.eligible_batches is not None and not route.eligible_batches <= batch_ids:
            raise ValueError("Route refers to an unknown batch")

    if not isinstance(snapshot.leased, frozenset):
        raise ValueError("leased must be a frozenset")
    for target_id, batch_id in snapshot.leased:
        if target_id not in device_ids or batch_id not in batch_ids:
            raise ValueError("Lease key refers to an unknown device or batch")


def _integer(name: str, value: object, minimum: int) -> None:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")


def _identifier(name: str, value: object) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
