"""What live sessions and recent results say about when the next session may open."""

from collections import defaultdict
from dataclasses import dataclass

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
    probing: frozenset[str]
    next_tx: frozenset[str]
    next_rx: frozenset[str]

    def free_slots(self, role: str, device_id: str, free: int, held: int) -> int:
        """Return the slots PLARS may fill now.

        A device works on one session per direction. Its second slot only
        opens the next session while the current one ends, or lets others
        continue beside a slow receiver.
        """
        if held == 0:
            return min(free, 1)
        opening = self.next_tx if role == "TX" else self.next_rx
        return min(free, 1) if held == 1 and device_id in opening else 0


def broken_pairs(registry, relay_links) -> frozenset[tuple[str, str]]:
    """Pairs whose last direct session delivered nothing because of its path.

    A verified batch or a new connection epoch clears a pair. Running out of
    space, a lost permission or a wrong hash says nothing about the path.
    """
    codes = ", ".join(f"'{code}'" for code in sorted(DIRECT_FAILURES))
    last = {}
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
        if row["relay_profile"] not in relay_links and (row["delivered"] or row["lost"]):
            last[row["source_device_id"], row["target_device_id"]] = not row["delivered"]
    return frozenset(pair for pair, lost in last.items() if lost)


def read_flow(registry, live_rows, measured, relay_links=frozenset()) -> Flow:
    rates = {(source, target): row["goodput_bps"] for (source, target, kind), row in measured.items()
             if kind == "direct"}
    broken = broken_pairs(registry, relay_links)

    sizes = {job_id: {row["batch_id"]: row["size_bytes"] for row in registry.rows(
        "SELECT batch_id, size_bytes FROM job_batches WHERE job_id = ?", (job_id,),
    )} for job_id in {row["job_id"] for row in live_rows}}
    left, started = defaultdict(int), {}
    for row in live_rows:
        key = row["source_device_id"], row["target_device_id"], row["session_id"] or row["assignment_id"]
        left[key] += sizes[row["job_id"]][row["batch_id"]]
        started[key] = min(row["created_at_ms"], started.get(key, row["created_at_ms"]))

    slow, probing = set(), set()
    next_tx, next_rx = {}, {}
    for (source, target, session), size in left.items():
        rate = rates.get((source, target))
        ending = rate is not None and transfer_ms(size, rate) <= HANDOVER_MS
        next_rx[target] = next_rx.get(target, True) and ending
        aside = False
        if not ending and registry.now_ms - started[source, target, session] >= SLOW_AFTER_MS:
            others = [other for pair, other in rates.items()
                      if pair[0] == source and pair[1] != target and pair not in broken]
            if not others:
                # Nothing to compare with yet. One short session tells.
                probing.add(source)
                aside = True
            elif max(others) >= SLOW_FACTOR * (rate or 0):
                slow.add((source, target))
                aside = True
        next_tx[source] = next_tx.get(source, True) and (ending or aside)
    return Flow(rates, broken, frozenset(slow), frozenset(probing),
                frozenset(device for device, opens in next_tx.items() if opens),
                frozenset(device for device, opens in next_rx.items() if opens))
