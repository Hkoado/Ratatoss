"""What live sessions and recent results say about when the next session may open."""

from collections import defaultdict
from dataclasses import dataclass

from ..plars_selection import transfer_ms
from .leases import ROUTE_SAMPLE_MAX_AGE_MS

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


def read_flow(registry, live_rows, measured) -> Flow:
    rates = {(source, target): row["goodput_bps"] for (source, target, kind), row in measured.items()
             if kind == "direct"}
    # The bare state column belongs to the row that max() picked.
    broken = frozenset((row["source_device_id"], row["target_device_id"]) for row in registry.rows(
        "SELECT source_device_id, target_device_id, state, max(closed_at_ms) FROM assignments "
        "WHERE closed_at_ms > ? GROUP BY source_device_id, target_device_id",
        (registry.now_ms - ROUTE_SAMPLE_MAX_AGE_MS,),
    ) if row["state"] in ("FAILED", "EXPIRED"))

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
