"""Fixed, topology-aware scheduling of missing verified batches."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from uuid import uuid4

from .leases import LeaseProfile, maintain_dispatchable_leases
from .registry import HEARTBEAT_TIMEOUT_MS, Registry, RegistryError, utc

PREPARE_LEASE_MS = 30_000
# After this many consecutive direct failures for a target, pause direct attempts
# for DIRECT_RETRY_MS and offer the target a relay if one is configured.
DIRECT_ATTEMPTS = 3
DIRECT_RETRY_MS = 60_000


@dataclass(frozen=True)
class FixedSchedule:
    # A route maps its device pair to a configured relay or link budget.
    routes: Mapping[tuple[str, str], str]
    link_slots: Mapping[str, int]
    max_sessions: int
    # Optional (B, C) demo peers on a measured LAN.
    lan_peers: tuple[str, str] | None = None
    # Per-target alternatives in order of preference, after the primary path.
    fallbacks: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # Links whose payload may traverse a relay. They need the target's confirmation.
    relay_links: frozenset[str] = frozenset()
    # Optional relay link per device pair, used after direct paths are exhausted.
    relay_routes: Mapping[tuple[str, str], str] = field(default_factory=dict)

    def direct_link(self, source: str, target: str) -> str | None:
        link = self.routes.get((source, target))
        return link if link is not None and link not in self.relay_links else None

    def relay_link(self, source: str, target: str) -> str | None:
        link = self.relay_routes.get((source, target))
        if link is None:
            primary = self.routes.get((source, target))
            link = primary if primary in self.relay_links else None
        return link

    def sources(self, origin: str, target: str, batch_id: int) -> tuple[str, ...]:
        preferred = origin
        if self.lan_peers and origin not in self.lan_peers and target in self.lan_peers:
            first = self.lan_peers[batch_id % 2]
            if first != target:
                preferred = first
        choices = (preferred, *self.fallbacks.get(target, ()), origin)
        return tuple(source for source in dict.fromkeys(choices) if source != target)


def issue_assignments(registry: Registry, schedule: FixedSchedule,
                      profiles: Mapping[str, LeaseProfile]) -> list[str]:
    """Reserve available slots and create leases in the caller's write transaction."""
    registry.expire_offers()
    maintain_dispatchable_leases(registry)
    live = registry.rows(
        "SELECT relay_profile FROM assignments WHERE state IN ('OFFERED', 'RUNNING')"
    )
    remaining = schedule.max_sessions - len(live)
    if remaining <= 0:
        return []
    link_usage = Counter(row["relay_profile"] for row in live)
    online_devices = registry.rows(
        "SELECT device_id, connection_epoch, rx_free, tx_free FROM devices WHERE revoked_at_ms IS NULL "
        "AND heartbeat_at_ms > ? AND heartbeat_at_ms <= ?",
        (registry.now_ms - HEARTBEAT_TIMEOUT_MS, registry.now_ms),
    )
    devices = {row["device_id"]: dict(row) for row in online_devices}
    targets = registry.rows(
        "SELECT j.job_id, j.source_device_id AS origin, o.target_device_id AS target, b.batch_id, b.size_bytes "
        "FROM jobs j JOIN offers o USING (job_id) JOIN job_batches b USING (job_id) "
        "JOIN job_members m ON m.job_id = j.job_id AND m.device_id = o.target_device_id "
        "JOIN devices d ON d.device_id = m.device_id "
        "WHERE j.state = 'OPEN' AND o.state = 'ACCEPTED' "
        "AND m.reconciled_epoch = d.connection_epoch AND d.rx_free > 0 "
        "AND NOT EXISTS (SELECT 1 FROM inventory i WHERE i.job_id = j.job_id "
        "AND i.device_id = o.target_device_id AND i.batch_id = b.batch_id) "
        "AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.job_id = j.job_id "
        "AND a.target_device_id = o.target_device_id AND a.batch_id = b.batch_id "
        "AND a.state IN ('OFFERED', 'RUNNING')) "
        "ORDER BY j.created_at_ms, j.job_id, b.batch_id, o.rowid"
    )
    chooser = _RouteChooser(registry, schedule, profiles)
    issued = []
    for target in targets:
        receiver = devices.get(target["target"])
        if receiver is None or receiver["rx_free"] == 0:
            continue
        job_id, batch_id = target["job_id"], target["batch_id"]
        choices = schedule.sources(target["origin"], target["target"], batch_id)
        if choices and _wait_for_forwarder(
            registry, schedule, chooser, devices, link_usage, target, choices[0],
        ):
            continue
        previous = registry.row(
            "SELECT source_device_id FROM assignments WHERE job_id = ? AND target_device_id = ? "
            "AND batch_id = ? ORDER BY rowid DESC LIMIT 1", (job_id, target["target"], batch_id),
        )
        if previous and previous["source_device_id"] in choices:
            previous_source = previous["source_device_id"]
            choices = tuple(source for source in choices if source != previous_source) + (previous_source,)
        for source in choices:
            route = chooser.choose(job_id, source, target["target"], target["size_bytes"])
            sender = devices.get(source)
            if (
                sender is None or sender["tx_free"] == 0 or route is None
                or link_usage[route] >= schedule.link_slots.get(route, 0)
                or not _can_send(registry, job_id, source, batch_id, sender["connection_epoch"])
            ):
                continue
            assignment_id = str(uuid4())
            registry.db.execute(
                "INSERT INTO assignments (assignment_id, job_id, batch_id, source_device_id, "
                "target_device_id, source_epoch, target_epoch, relay_profile, created_at_ms, "
                "expires_at_ms, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OFFERED')",
                (assignment_id, job_id, batch_id, source, target["target"], sender["connection_epoch"],
                 receiver["connection_epoch"], route, registry.now_ms, registry.now_ms + PREPARE_LEASE_MS),
            )
            registry.db.execute("UPDATE devices SET rx_free = rx_free - 1 WHERE device_id = ?",
                                (target["target"],))
            registry.db.execute("UPDATE devices SET tx_free = tx_free - 1 WHERE device_id = ?", (source,))
            receiver["rx_free"] -= 1
            sender["tx_free"] -= 1
            link_usage[route] += 1
            issued.append(assignment_id)
            remaining -= 1
            break
        if remaining == 0:
            break
    return issued


def _fits(schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile], link: str | None,
          batch_bytes: int) -> bool:
    if link is None or not schedule.link_slots.get(link, 0):
        return False
    profile = profiles.get(link)
    return profile is not None and profile.fits(batch_bytes)


def direct_state(registry: Registry, schedule: FixedSchedule, job_id: str,
                 target: str) -> tuple[int, int | None, str | None]:
    """Count consecutive failed direct leases for a target since its last direct ACK.

    Return the count, when the latest failure closed, and its observed reason.
    """
    rows = registry.rows(
        "SELECT a.relay_profile, a.state, a.closed_at_ms, a.ack_processed_at_ms, "
        "(SELECT u.result_code FROM audit u WHERE u.assignment_id = a.assignment_id "
        "ORDER BY u.event_id DESC LIMIT 1) AS code "
        "FROM assignments a WHERE a.job_id = ? AND a.target_device_id = ? "
        "AND a.state IN ('ACKED', 'FAILED', 'EXPIRED') ORDER BY a.rowid DESC LIMIT 64",
        (job_id, target),
    )
    failures, last, reason = 0, None, None
    for row in rows:
        if row["relay_profile"] in schedule.relay_links:
            continue
        if row["ack_processed_at_ms"] is not None:
            break
        failures += 1
        if last is None:
            last = row["closed_at_ms"]
            reason = row["code"] if row["state"] == "FAILED" and row["code"] else "LEASE_EXPIRED"
    return failures, last, reason


def relay_confirmed(registry: Registry, job_id: str, target: str, link: str) -> bool:
    return registry.row(
        "SELECT 1 FROM relay_consents c JOIN offers o USING (offer_id) WHERE o.job_id = ? "
        "AND o.target_device_id = ? AND o.state = 'ACCEPTED' AND c.relay_profile = ?",
        (job_id, target, link),
    ) is not None


class _RouteChooser:
    """Pick the link for one hop: direct first, relay only after the target confirmed it."""

    def __init__(self, registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile]):
        self.registry = registry
        self.schedule = schedule
        self.profiles = profiles
        self._direct: dict[tuple[str, str], tuple[int, int | None, str | None]] = {}

    def direct_paused(self, job_id: str, target: str) -> bool:
        key = (job_id, target)
        if key not in self._direct:
            self._direct[key] = direct_state(self.registry, self.schedule, job_id, target)
        failures, last, _ = self._direct[key]
        return (failures >= DIRECT_ATTEMPTS and last is not None
                and self.registry.now_ms - last < DIRECT_RETRY_MS)

    def choose(self, job_id: str, source: str, target: str, batch_bytes: int) -> str | None:
        direct = self.schedule.direct_link(source, target)
        if _fits(self.schedule, self.profiles, direct, batch_bytes) and not self.direct_paused(job_id, target):
            return direct
        relay = self.schedule.relay_link(source, target)
        if _fits(self.schedule, self.profiles, relay, batch_bytes) and relay_confirmed(
            self.registry, job_id, target, relay,
        ):
            return relay
        return None


def _senders(registry: Registry, job_id: str, target: str) -> list[str]:
    rows = registry.rows(
        "SELECT j.source_device_id AS device_id FROM jobs j WHERE j.job_id = ? UNION "
        "SELECT o.target_device_id FROM offers o WHERE o.job_id = ? AND o.allow_forward = 1 "
        "AND o.state IN ('ACCEPTED', 'VERIFIED') AND o.target_device_id <> ?",
        (job_id, job_id, target),
    )
    return [row["device_id"] for row in rows]


def relay_proposal(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                   job_id: str, target: str) -> dict | None:
    """Return the relay offer shown only to an affected target, or None.

    A target sees it when it still misses batches, a relay link can reach it
    and no direct path is usable or the latest direct attempts all failed.
    """
    offer = registry.row(
        "SELECT o.offer_id, o.state, j.state AS job_state FROM offers o JOIN jobs j USING (job_id) "
        "WHERE o.job_id = ? AND o.target_device_id = ?", (job_id, target),
    )
    if offer is None or offer["state"] != "ACCEPTED" or offer["job_state"] != "OPEN":
        return None
    missing = registry.row(
        "SELECT count(*) AS count, max(b.size_bytes) AS size FROM job_batches b WHERE b.job_id = ? "
        "AND NOT EXISTS (SELECT 1 FROM inventory i WHERE i.job_id = b.job_id "
        "AND i.batch_id = b.batch_id AND i.device_id = ?)", (job_id, target),
    )
    if not missing["count"]:
        return None
    senders = _senders(registry, job_id, target)
    relays = sorted({link for source in senders
                     if _fits(schedule, profiles, link := schedule.relay_link(source, target), missing["size"])})
    if not relays:
        return None
    direct = any(_fits(schedule, profiles, schedule.direct_link(source, target), missing["size"])
                 for source in senders)
    failures, _, reason = direct_state(registry, schedule, job_id, target)
    if direct and failures < DIRECT_ATTEMPTS:
        return None
    confirmed = {row["relay_profile"] for row in registry.rows(
        "SELECT relay_profile FROM relay_consents WHERE offer_id = ?", (offer["offer_id"],))}
    profile = next((link for link in relays if link not in confirmed), relays[0])
    return {"relay_profile": profile, "reason": reason if direct else "NO_DIRECT_ROUTE",
            "confirmed": profile in confirmed}


def confirm_relay(registry: Registry, schedule: FixedSchedule, device_id: str, offer_id: str,
                  relay_profile: object) -> dict:
    """Record the target's own confirmation for one relay link of an accepted offer."""
    offer = registry.row(
        "SELECT o.offer_id, o.job_id, o.state, j.state AS job_state FROM offers o JOIN jobs j USING (job_id) "
        "WHERE o.offer_id = ? AND o.target_device_id = ?", (offer_id, device_id),
    )
    if offer is None:
        raise RegistryError(404)
    if offer["state"] != "ACCEPTED" or offer["job_state"] != "OPEN":
        raise RegistryError(409)
    if not isinstance(relay_profile, str) or relay_profile not in schedule.relay_links or not any(
        schedule.relay_link(source, target) == relay_profile
        for source, target in schedule.routes if target == device_id
    ):
        raise RegistryError(409, "The relay profile is not offered to this device.")
    registry.db.execute("INSERT INTO relay_consents VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                        (offer_id, relay_profile, registry.now_ms))
    confirmed = registry.row("SELECT confirmed_at_ms FROM relay_consents WHERE offer_id = ? "
                             "AND relay_profile = ?", (offer_id, relay_profile))["confirmed_at_ms"]
    return {"offer_id": offer_id, "job_id": offer["job_id"], "relay_profile": relay_profile,
            "state": "CONFIRMED", "confirmed_at": utc(confirmed)}


def with_relay_state(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                     status: dict) -> dict:
    """Add relay proposals to a job status: details for the target, a flag for the source."""
    job_id = status["job_id"]
    if status["view"] == "TARGET":
        target = status["target"]
        confirmations = sorted(row["relay_profile"] for row in registry.rows(
            "SELECT relay_profile FROM relay_consents WHERE offer_id = ?", (target["offer_id"],)))
        target.update(relay_proposal=relay_proposal(registry, schedule, profiles, job_id, target["device_id"]),
                      relay_confirmations=confirmations)
        return status
    for target in status["targets"]:
        proposal = relay_proposal(registry, schedule, profiles, job_id, target["device_id"])
        target["relay"] = None if proposal is None else (
            "CONFIRMED" if proposal["confirmed"] else "WAITING_CONFIRMATION")
    return status


def _wait_for_forwarder(registry: Registry, schedule: FixedSchedule,
                        chooser: _RouteChooser, devices: dict,
                        link_usage: Counter, target, preferred: str) -> bool:
    """Wait for a viable first hop that is already live or can be offered now."""
    origin = target["origin"]
    if preferred == origin or origin not in devices or preferred not in devices:
        return False
    job_id, batch_id = target["job_id"], target["batch_id"]
    batch_bytes = target["size_bytes"]
    first_link = chooser.choose(job_id, origin, preferred, batch_bytes)
    if first_link is None or chooser.choose(job_id, preferred, target["target"], batch_bytes) is None:
        return False
    if not _can_send(registry, job_id, origin, batch_id, devices[origin]["connection_epoch"]):
        return False
    first_hop = registry.row(
        "SELECT EXISTS (SELECT 1 FROM assignments a WHERE a.job_id = o.job_id "
        "AND a.target_device_id = o.target_device_id AND a.batch_id = ? "
        "AND a.state IN ('OFFERED', 'RUNNING')) AS live "
        "FROM offers o JOIN job_members m ON m.job_id = o.job_id "
        "AND m.device_id = o.target_device_id "
        "WHERE o.job_id = ? AND o.target_device_id = ? AND o.state = 'ACCEPTED' "
        "AND o.allow_forward = 1 AND m.reconciled_epoch = ? "
        "AND NOT EXISTS (SELECT 1 FROM inventory i WHERE i.job_id = o.job_id "
        "AND i.device_id = o.target_device_id AND i.batch_id = ?) "
        "AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.job_id = o.job_id "
        "AND a.target_device_id = o.target_device_id AND a.batch_id = ? "
        "AND a.state IN ('FAILED', 'EXPIRED', 'CANCELED'))",
        (batch_id, job_id, preferred, devices[preferred]["connection_epoch"], batch_id, batch_id),
    )
    return first_hop is not None and (
        first_hop["live"] or (
            devices[preferred]["rx_free"] > 0 and devices[origin]["tx_free"] > 0
            and link_usage[first_link] < schedule.link_slots[first_link]
        )
    )


def _can_send(registry: Registry, job_id: str, source: str, batch_id: int, epoch: int) -> bool:
    return registry.row(
        "SELECT 1 FROM inventory i JOIN job_members m USING (job_id, device_id) "
        "JOIN jobs j USING (job_id) LEFT JOIN offers o ON o.job_id = i.job_id "
        "AND o.target_device_id = i.device_id "
        "WHERE i.job_id = ? AND i.device_id = ? AND i.batch_id = ? AND m.reconciled_epoch = ? "
        "AND (j.source_device_id = i.device_id OR "
        "(o.state IN ('ACCEPTED', 'VERIFIED') AND o.allow_forward = 1))",
        (job_id, source, batch_id, epoch),
    ) is not None
