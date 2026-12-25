"""What live sessions and recent results say about when the next session may open."""

from collections import defaultdict
from dataclasses import dataclass, field, replace

from ..plars_selection import transfer_ms
from .schedule import DIRECT_FAILURES

# Trial values from #180, chosen in simulation. They still need real machines.
# Open the next session when the current one has about one setup time left.
HANDOVER_MS = 15_000
# After this long a session that is much slower than its sender's other
# receivers no longer keeps them waiting.
SLOW_AFTER_MS = 45_000
SLOW_FACTOR = 2


@dataclass(frozen=True, slots=True)
class Flow:
    """Pairs are (sender, receiver). Rates come from verified direct batches."""

    rates: dict[tuple[str, str], int]
    broken: frozenset[tuple[str, str]]
    slow: frozenset[tuple[str, str]]
    sending: frozenset[str]
    next_tx: frozenset[str]
    next_rx: frozenset[str]
    # Receivers with a live relay session, and measured relay rates by pair.
    relayed: frozenset[str] = frozenset()
    relay_rates: dict[tuple[str, str], int] = field(default_factory=dict)

    def free_slots(self, role: str, device_id: str, free: int, held: int) -> int:
        """Return the slots PLARS may fill now.

        A device works on one session per direction. Its second slot only
        opens the next session while the current one ends, or when waiting
        would leave a fast origin or a receiver without data unused.
        """
        if held == 0:
            return min(free, 1)
        opening = self.next_tx if role == "TX" else self.next_rx
        return min(free, 1) if held == 1 and device_id in opening else 0

    def can_join(self, origin: str) -> bool:
        """Tell whether the origin has capacity to send beside a peer."""
        return origin not in self.sending or origin in self.next_tx


def broken_pairs(registry, direct_link) -> tuple[frozenset[tuple[str, str]], frozenset[str]]:
    """Pairs whose last direct session delivered nothing because of its path.

    Also returns the receivers whose latest result, from any sender, was such a loss.

    ``direct_link`` names the direct profile a pair uses now. Results on another
    profile say nothing about it.

    A verified batch or a new connection epoch clears a pair. Running out of
    space, a lost permission or a wrong hash says nothing about the path.
    """
    codes = ", ".join(f"'{code}'" for code in sorted(DIRECT_FAILURES))
    last, latest = {}, {}
    for row in registry.rows(
        "SELECT a.source_device_id, a.target_device_id, a.relay_profile, "
        "max(a.ack_processed_at_ms IS NOT NULL) AS delivered, "
        "max(a.state = 'EXPIRED' OR (a.state = 'FAILED' AND lost.assignment_id IS NOT NULL)) AS lost, "
        "max(max(coalesce(a.closed_at_ms, 0), coalesce(a.ack_processed_at_ms, 0))) AS ended_at_ms, "
        "max(a.rowid) AS sequence FROM assignments a "
        "JOIN devices s ON s.device_id = a.source_device_id "
        "JOIN devices t ON t.device_id = a.target_device_id "
        f"LEFT JOIN (SELECT DISTINCT assignment_id FROM audit WHERE result_code IN ({codes})) lost "
        "ON lost.assignment_id = a.assignment_id "
        "WHERE a.source_epoch = s.connection_epoch AND a.target_epoch = t.connection_epoch "
        "GROUP BY coalesce(a.session_id, a.assignment_id) ORDER BY ended_at_ms, sequence",
    ):
        pair = row["source_device_id"], row["target_device_id"]
        if row["relay_profile"] == direct_link(*pair) and (row["delivered"] or row["lost"]):
            last[pair] = latest[pair[1]] = not row["delivered"]
    return (frozenset(pair for pair, lost in last.items() if lost),
            frozenset(target for target, lost in latest.items() if lost))


def read_flow(registry, live_rows, measured, direct_link) -> Flow:
    rates = {(source, target): row["goodput_bps"] for (source, target, kind), row in measured.items()
             if kind == "direct"}
    relay_rates = {(source, target): row["goodput_bps"] for (source, target, kind), row in measured.items()
                   if kind == "relay"}
    broken, stuck = broken_pairs(registry, direct_link)

    sizes = {job_id: {row["batch_id"]: row["size_bytes"] for row in registry.rows(
        "SELECT batch_id, size_bytes FROM job_batches WHERE job_id = ?", (job_id,),
    )} for job_id in {row["job_id"] for row in live_rows}}
    left, started, relays = defaultdict(int), {}, set()
    for row in live_rows:
        key = row["source_device_id"], row["target_device_id"], row["session_id"] or row["assignment_id"]
        if row["relay_profile"] != direct_link(*key[:2]):
            relays.add(key)
        left[key] += sizes[row["job_id"]][row["batch_id"]]
        started[key] = min(row["created_at_ms"], started.get(key, row["created_at_ms"]))

    pairs = {(source, target) for source, target, _ in left}
    sending = frozenset(source for source, _ in pairs)
    slow = set()
    next_tx, next_rx = {}, {}
    for (source, target, session), size in left.items():
        if (source, target, session) in relays:
            # The relay is a stopgap. Both ends stay open for a direct session.
            next_rx.setdefault(target, True)
            next_tx.setdefault(source, True)
            continue
        rate = rates.get((source, target))
        ending = rate is not None and transfer_ms(size, rate) <= HANDOVER_MS
        next_rx[target] = next_rx.get(target, True) and ending
        aside = False
        if not ending and registry.now_ms - started[source, target, session] >= SLOW_AFTER_MS:
            others = [other for pair, other in rates.items()
                      if pair[0] == source and pair[1] != target and pair not in broken]
            if others and max(others) >= SLOW_FACTOR * (rate or 0):
                slow.add((source, target))
                aside = True
        next_tx[source] = next_tx.get(source, True) and (ending or aside)
    senders = {device for device, opens in next_tx.items() if opens}
    # A receiver whose last session brought nothing tries two senders at once.
    receivers = {device for device, opens in next_rx.items() if opens} | stuck

    jobs = registry.rows(
        "SELECT j.job_id, j.source_device_id AS origin, NOT EXISTS (SELECT 1 FROM job_batches b "
        "WHERE b.job_id = j.job_id AND NOT EXISTS (SELECT 1 FROM inventory i WHERE i.job_id = b.job_id "
        "AND i.batch_id = b.batch_id AND i.device_id != j.source_device_id)) AS seeded "
        "FROM jobs j WHERE j.state = 'OPEN'",
    )
    for origin in {job["origin"] for job in jobs} & sending:
        # A second session shares the uplink. It only pays when the origin is
        # clearly faster than every peer that could forward instead. While no
        # peer is measured the origin is the only proven sender, so it opens too.
        own = max((rate for (source, _), rate in rates.items() if source == origin), default=0)
        peers = max((rate for (source, _), rate in rates.items() if source != origin), default=0)
        if own and own >= SLOW_FACTOR * peers:
            senders.add(origin)
    flow = Flow(rates, broken, frozenset(slow), sending, frozenset(senders), frozenset(receivers),
                frozenset(target for _, target, _ in relays), relay_rates)
    # With every batch at some receiver, a free origin joins the peers.
    joined = {row["target_device_id"] for job in jobs if job["seeded"] and flow.can_join(job["origin"])
              for row in live_rows
              if row["job_id"] == job["job_id"] and (job["origin"], row["target_device_id"]) not in pairs}
    return replace(flow, next_rx=flow.next_rx | joined)
