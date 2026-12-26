"""Fixed, topology-aware scheduling of missing verified batches."""

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from itertools import groupby, takewhile
from types import SimpleNamespace
from uuid import uuid4

from .leases import LeaseProfile, maintain_dispatchable_leases, maintain_leases
from .plars_policy import fixed_gateway, may_forward
from .registry import HEARTBEAT_TIMEOUT_MS, Registry, RegistryError, online, utc

PREPARE_LEASE_MS = 30_000
DIRECT_ATTEMPTS = 3
DIRECT_RETRY_MS = 60_000
DIRECT_PATH_RETRY_MS = (5_000, 15_000, DIRECT_RETRY_MS)
# A receiver that no other source can serve does not sit out the full cap.
STRANDED_RETRY_MS = 15_000
DIRECT_FAILURES = {"DIRECT_PATH_UNAVAILABLE", "TRANSPORT_TIMEOUT", "LEASE_EXPIRED"}
RELAY_INVITE_AFTER_MS = 30_000
RELAY_AUTO_AFTER_MS = 30_000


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
    plars_mode: str | None = None
    plars_route_budgets: Mapping[tuple[str, str, str], LeaseProfile] = field(default_factory=dict)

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

    def job_sources(self, registry: Registry, job_id: str, origin: str, target: str,
                    batch_id: int) -> tuple[str, ...]:
        return self.sources(origin, target, batch_id)

    def route_budget(self, source: str, target: str, link: str, profile: LeaseProfile) -> LeaseProfile:
        return self.plars_route_budgets.get((source, target, link), profile)

def issue_assignments(registry: Registry, schedule: FixedSchedule,
                      profiles: Mapping[str, LeaseProfile]) -> list[str]:
    """Reserve available slots and create leases in the caller's write transaction."""
    registry.expire_offers()
    maintain_dispatchable_leases(registry)
    live = registry.rows(
        "SELECT DISTINCT coalesce(session_id, assignment_id), relay_profile FROM assignments "
        "WHERE state IN ('OFFERED', 'RUNNING')"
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
        choices = schedule.job_sources(registry, job_id, target["origin"], target["target"], batch_id)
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
        routes = [(source, chooser.choose(job_id, source, target["target"], target["size_bytes"]))
                  for source in choices]
        for source, route in sorted(routes, key=lambda pair: pair[1] in schedule.relay_links):
            sender = devices.get(source)
            if (
                sender is None or sender["tx_free"] == 0 or route is None
                or link_usage[route] >= schedule.link_slots.get(route, 0)
                or not _can_send(registry, job_id, source, batch_id)
            ):
                continue
            assignment_id = reserve_assignment(
                registry, job_id, batch_id, source, target["target"], route,
                sender["connection_epoch"], receiver["connection_epoch"],
            )
            receiver["rx_free"] -= 1
            sender["tx_free"] -= 1
            link_usage[route] += 1
            issued.append(assignment_id)
            remaining -= 1
            break
        if remaining == 0:
            break
    return issued


def reserve_assignment(registry: Registry, job_id: str, batch_id: int, source: str, target: str,
                       link: str, source_epoch: int, target_epoch: int) -> str:
    return reserve_session(registry, job_id, (batch_id,), source, target, link, source_epoch, target_epoch)


def reserve_session(registry: Registry, job_id: str, batch_ids: tuple[int, ...], source: str,
                    target: str, link: str, source_epoch: int, target_epoch: int) -> str:
    # Croc walks the staging directory in filename order. Files are named
    # after their assignments, so assign the UUIDs in the same order as batches.
    assignment_ids = sorted(str(uuid4()) for _ in batch_ids)
    assignment_id = assignment_ids[0]
    session_id = assignment_id if len(batch_ids) > 1 else None
    registry.db.executemany(
        "INSERT INTO assignments (assignment_id, job_id, batch_id, source_device_id, "
        "target_device_id, source_epoch, target_epoch, relay_profile, created_at_ms, "
        "expires_at_ms, session_id, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OFFERED')",
        ((member_id, job_id, batch_id, source, target, source_epoch, target_epoch, link,
          registry.now_ms, registry.now_ms + PREPARE_LEASE_MS, session_id)
         for member_id, batch_id in zip(assignment_ids, batch_ids, strict=True)),
    )
    registry.db.execute("UPDATE devices SET rx_free = rx_free - 1 WHERE device_id = ?", (target,))
    registry.db.execute("UPDATE devices SET tx_free = tx_free - 1 WHERE device_id = ?", (source,))
    return assignment_id


def relay_confirmed(registry: Registry, job_id: str, target: str, link: str) -> bool:
    return registry.row(
        "SELECT 1 FROM relay_consents c JOIN offers o USING (offer_id) JOIN jobs j USING (job_id) "
        "JOIN devices d ON d.device_id = o.target_device_id WHERE o.job_id = ? AND o.target_device_id = ? "
        "AND o.state = 'ACCEPTED' AND j.state = 'OPEN' AND d.revoked_at_ms IS NULL AND c.relay_profile = ?",
        (job_id, target, link),
    ) is not None


class _RouteChooser:
    """Pick the link for one hop: direct first, relay only after the target confirmed it."""

    def __init__(self, registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile]):
        self.registry = registry
        self.schedule = schedule
        self.profiles = profiles
        self._failures: dict[tuple[str, str, str, str], tuple[int, str, int] | None] = {}

    def fits(self, source: str, target: str, link: str | None, batch_bytes: int) -> bool:
        if link is None or not self.schedule.link_slots.get(link, 0):
            return False
        profile = self.profiles.get(link)
        return profile is not None and self.schedule.route_budget(source, target, link, profile).fits(batch_bytes)

    def pause_reason(self, job_id: str, source: str, target: str, link: str, *,
                     for_relay: bool = False, stranded: bool = False) -> str | None:
        key = (job_id, source, target, link)
        if key not in self._failures:
            rows = self.registry.rows(
                "WITH attempts AS (SELECT a.closed_at_ms, a.rowid AS sequence, "
                "max(a.closed_at_ms, coalesce(a.ack_processed_at_ms, 0)) AS last_activity, "
                "row_number() OVER (PARTITION BY coalesce(a.session_id, a.assignment_id) "
                "ORDER BY max(a.closed_at_ms, coalesce(a.ack_processed_at_ms, 0)) DESC, a.rowid DESC) AS member, "
                "CASE WHEN a.ack_processed_at_ms IS NOT NULL THEN 'ACKED' "
                "WHEN a.state = 'EXPIRED' THEN 'LEASE_EXPIRED' ELSE "
                "(SELECT u.result_code FROM audit u WHERE u.assignment_id = a.assignment_id "
                "ORDER BY u.event_id DESC LIMIT 1) END AS code "
                "FROM assignments a JOIN devices s ON s.device_id = a.source_device_id "
                "JOIN devices t ON t.device_id = a.target_device_id "
                "WHERE a.job_id = ? AND a.source_device_id = ? "
                "AND a.target_device_id = ? AND a.relay_profile = ? "
                "AND a.source_epoch = s.connection_epoch AND a.target_epoch = t.connection_epoch "
                "AND a.state IN ('ACKED', 'FAILED', 'EXPIRED')) "
                "SELECT closed_at_ms, code FROM attempts WHERE member=1 "
                "ORDER BY last_activity DESC, sequence DESC LIMIT ?",
                (*key, DIRECT_ATTEMPTS),
            )
            count = sum(1 for _ in takewhile(lambda row: row["code"] in DIRECT_FAILURES, rows))
            self._failures[key] = (rows[0]["closed_at_ms"], rows[0]["code"], count) if count else None
        failure = self._failures[key]
        if failure is None:
            return None
        closed_at, code, count = failure
        delay = DIRECT_RETRY_MS
        if code == "DIRECT_PATH_UNAVAILABLE":
            # Let direct retry earlier while keeping time for the recipient to decide about relay.
            if not for_relay:
                delay = DIRECT_PATH_RETRY_MS[count - 1]
                if stranded:
                    delay = min(delay, STRANDED_RETRY_MS)
        elif count < DIRECT_ATTEMPTS:
            return None
        return code if self.registry.now_ms - closed_at < delay else None

    def choose(self, job_id: str, source: str, target: str, batch_bytes: int) -> str | None:
        direct = self.schedule.direct_link(source, target)
        if self.fits(source, target, direct, batch_bytes) and not self.pause_reason(
            job_id, source, target, direct,
        ):
            return direct
        relay = self.schedule.relay_link(source, target)
        if self.fits(source, target, relay, batch_bytes) and relay_confirmed(
            self.registry, job_id, target, relay,
        ):
            return relay
        return None


# Both assignment and proposal selection require a verified batch on an online,
# reconciled origin or a peer that still has permission to forward it.
_SENDABLE_INVENTORY = """
    FROM inventory i JOIN job_members m USING (job_id, device_id)
    JOIN devices d ON d.device_id = i.device_id JOIN jobs j USING (job_id)
    JOIN job_batches b ON b.job_id = i.job_id AND b.batch_id = i.batch_id
    LEFT JOIN offers o ON o.job_id = i.job_id AND o.target_device_id = i.device_id
    WHERE i.job_id = ? AND d.revoked_at_ms IS NULL AND m.reconciled_epoch = d.connection_epoch
    AND d.heartbeat_at_ms > ? AND d.heartbeat_at_ms <= ?
    AND (j.source_device_id = i.device_id OR (o.state IN ('ACCEPTED','VERIFIED') AND o.allow_forward = 1))
"""


def plars_gateway(registry: Registry, job_id: str, origin: str) -> str | None:
    """The forwarder a fixed PLARS ``gateway`` mode sends through, by ``fixed_gateway``."""
    return fixed_gateway(SimpleNamespace(
        device_id=row["device_id"],
        is_origin=row["device_id"] == origin,
        can_transmit=row["device_id"] == origin or may_forward(row["state"], row["allow_forward"]),
        online=online(row, registry.now_ms),
        reconciled=row["reconciled_epoch"] == row["connection_epoch"],
    ) for row in registry.rows(
        "SELECT d.device_id, d.revoked_at_ms, d.heartbeat_at_ms, d.connection_epoch, m.reconciled_epoch, "
        "o.state, o.allow_forward FROM job_members m JOIN devices d USING (device_id) "
        "LEFT JOIN offers o ON o.job_id = m.job_id AND o.target_device_id = d.device_id "
        "WHERE m.job_id = ?", (job_id,),
    ))


def plars_mode_senders(registry: Registry, schedule: FixedSchedule, job_id: str, origin: str) -> set[str] | None:
    """Devices a fixed PLARS mode may send relay traffic from, or None for any device.

    A fixed Direct or Gateway mode never grants a relay outside these senders, so a
    relay must not be proposed to, or confirmed by, a target from anywhere else.
    """
    if schedule.plars_mode == "direct":
        return {origin}
    if schedule.plars_mode == "gateway":
        gateway = plars_gateway(registry, job_id, origin)
        return {origin} if gateway is None else {origin, gateway}
    return None


def relay_proposal(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                   job_id: str, target: str) -> dict | None:
    """Return the relay offer shown only to an affected target, or None.

    A target sees it when it still misses batches, a relay link can reach it
    and its direct paths are unavailable or have recent path failures.
    """
    offer = registry.row(
        "SELECT o.offer_id, o.state, j.state AS job_state FROM offers o JOIN jobs j USING (job_id) "
        "WHERE o.job_id = ? AND o.target_device_id = ?", (job_id, target),
    )
    if offer is None or offer["state"] != "ACCEPTED" or offer["job_state"] != "OPEN":
        return None
    holders = registry.rows(
        "SELECT i.device_id, j.source_device_id AS origin, i.batch_id, b.size_bytes " + _SENDABLE_INVENTORY +
        " AND NOT EXISTS (SELECT 1 FROM inventory t WHERE t.job_id = i.job_id "
        "AND t.batch_id = i.batch_id AND t.device_id = ?) ORDER BY i.batch_id, i.device_id",
        (job_id, registry.now_ms - HEARTBEAT_TIMEOUT_MS, registry.now_ms, target),
    )
    confirmed = {row["relay_profile"] for row in registry.rows(
        "SELECT relay_profile FROM relay_consents WHERE offer_id = ?", (offer["offer_id"],))}
    chooser = _RouteChooser(registry, schedule, profiles)
    proposals = {}
    relay_senders = None if not holders else plars_mode_senders(registry, schedule, job_id, holders[0]["origin"])
    for batch_id, group in groupby(holders, key=lambda row: row["batch_id"]):
        batch = list(group)
        sources = schedule.job_sources(registry, job_id, batch[0]["origin"], target, batch_id)
        reason = "NO_DIRECT_ROUTE"
        relays = set()
        for row in batch:
            source = row["device_id"]
            if schedule.plars_mode is None and source not in sources:
                continue
            direct = schedule.direct_link(source, target)
            if chooser.fits(source, target, direct, row["size_bytes"]):
                reason = chooser.pause_reason(job_id, source, target, direct, for_relay=True)
                if reason is None:
                    break
            relay = schedule.relay_link(source, target)
            if (relay_senders is None or source in relay_senders) and chooser.fits(
                source, target, relay, row["size_bytes"],
            ):
                relays.add(relay)
        else:
            # One existing consent suffices for this batch.
            for relay in relays & confirmed or relays:
                proposals.setdefault(relay, reason)
    if not proposals:
        return None
    profile = min(proposals, key=lambda link: (link in confirmed, link))
    return {"relay_profile": profile, "reason": proposals[profile], "confirmed": profile in confirmed}


# Holders that may still send a batch to the target, online or not (permission only).
_PERMITTED_INVENTORY = """
    FROM inventory i JOIN devices d ON d.device_id = i.device_id JOIN jobs j USING (job_id)
    JOIN job_batches b ON b.job_id = i.job_id AND b.batch_id = i.batch_id
    LEFT JOIN offers o ON o.job_id = i.job_id AND o.target_device_id = i.device_id
    WHERE i.job_id = ? AND d.revoked_at_ms IS NULL
    AND (j.source_device_id = i.device_id OR (o.state IN ('ACCEPTED','VERIFIED') AND o.allow_forward = 1))
"""


def _relay_reach(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                 job_id: str, target: str, *, online_only: bool) -> set[str]:
    """Relay links that could carry a batch the target misses, ignoring direct routes."""
    inventory, params = (
        (_SENDABLE_INVENTORY, (job_id, registry.now_ms - HEARTBEAT_TIMEOUT_MS, registry.now_ms))
        if online_only else (_PERMITTED_INVENTORY, (job_id,))
    )
    holders = registry.rows(
        "SELECT i.device_id, j.source_device_id AS origin, i.batch_id, b.size_bytes " + inventory +
        " AND NOT EXISTS (SELECT 1 FROM inventory t WHERE t.job_id = i.job_id "
        "AND t.batch_id = i.batch_id AND t.device_id = ?) ORDER BY i.batch_id, i.device_id",
        (*params, target),
    )
    if not holders:
        return set()
    chooser = _RouteChooser(registry, schedule, profiles)
    # An offline gateway can be eligible again after reconnecting.
    senders = (None if not online_only and schedule.plars_mode == "gateway"
               else plars_mode_senders(registry, schedule, job_id, holders[0]["origin"]))
    relays = set()
    for row in holders:
        source = row["device_id"]
        if schedule.plars_mode is None and source not in schedule.job_sources(
                registry, job_id, row["origin"], target, row["batch_id"]):
            continue
        relay = schedule.relay_link(source, target)
        if (senders is None or source in senders) and chooser.fits(source, target, relay, row["size_bytes"]):
            relays.add(relay)
    return relays


def _advance_relay_profiles(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                            job_id: str, target: str) -> set[str]:
    relays = _relay_reach(registry, schedule, profiles, job_id, target, online_only=False)
    origin = registry.row(
        "SELECT j.source_device_id, (SELECT min(size_bytes) FROM job_batches WHERE job_id = j.job_id) AS size "
        "FROM jobs j JOIN job_members m ON m.job_id = j.job_id AND m.device_id = j.source_device_id "
        "JOIN devices d ON d.device_id = m.device_id WHERE j.job_id = ? AND m.reconciled_epoch IS NULL "
        "AND d.revoked_at_ms IS NULL", (job_id,),
    )
    if origin is not None and origin["size"] is not None:
        # An offer can be accepted before the origin reports its source snapshot.
        source = origin["source_device_id"]
        link = schedule.relay_link(source, target)
        if _RouteChooser(registry, schedule, profiles).fits(source, target, link, origin["size"]):
            relays.add(link)
    return relays & schedule.relay_links


def decide_offer(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                 device_id: str, offer_id: str, body: dict) -> dict:
    payload = dict(body)
    advance = payload.pop("advance_relay", False)
    if "advance_relay" in body and (payload.get("decision") != "ACCEPT" or type(advance) is not bool):
        raise RegistryError(400)
    result = registry.offer_decision(device_id, offer_id, payload)
    if advance:
        job_id = registry.row("SELECT job_id FROM offers WHERE offer_id = ?", (offer_id,))["job_id"]
        relays = _advance_relay_profiles(registry, schedule, profiles, job_id, device_id)
        if relays:
            proposal = relay_proposal(registry, schedule, profiles, job_id, device_id)
            profile = proposal["relay_profile"] if proposal is not None else min(relays)
            registry.db.execute("INSERT INTO advance_relay_consents VALUES (?, ?)", (offer_id, profile))
            _audit_relay(registry, job_id, device_id, "RELAY_CONSENT_ADVANCE")
    return result


def _audit_relay(registry: Registry, job_id: str, target: str, result: str) -> None:
    registry.db.execute(
        "INSERT INTO audit (job_id, target_device_id, result_code, occurred_at_ms) VALUES (?, ?, ?, ?)",
        (job_id, target, result, registry.now_ms),
    )


def _open_invitation(registry: Registry, offer_id: str):
    return registry.row(
        "SELECT invitation_id, relay_profile, reason, opened_at_ms FROM relay_invitations "
        "WHERE offer_id = ? AND closed_at_ms IS NULL", (offer_id,),
    )


def _close_invitation(registry: Registry, invitation_id: int, reason: str) -> None:
    registry.db.execute(
        "UPDATE relay_invitations SET closed_at_ms = max(opened_at_ms, ?), close_reason = ? "
        "WHERE invitation_id = ? AND closed_at_ms IS NULL", (registry.now_ms, reason, invitation_id),
    )


def _direct_ack_since(registry: Registry, schedule: FixedSchedule, job_id: str, target: str,
                      since_ms: int) -> bool:
    links = registry.rows(
        "SELECT DISTINCT relay_profile FROM audit u JOIN assignments a USING (assignment_id) "
        "WHERE u.job_id = ? AND u.target_device_id = ? AND u.occurred_at_ms >= ? "
        "AND u.result_code IN ('ACKED', 'LATE_ACKNOWLEDGED')", (job_id, target, since_ms),
    )
    return any(row["relay_profile"] not in schedule.relay_links for row in links)


def _last_verified_at(registry: Registry, job_id: str, target: str) -> int:
    return registry.row(
        "SELECT max(coalesce((SELECT max(occurred_at_ms) FROM audit WHERE job_id = ? AND target_device_id = ? "
        "AND result_code IN ('ACKED','LATE_ACKNOWLEDGED')), 0), "
        "coalesce((SELECT max(verified_at_ms) FROM inventory WHERE job_id = ? AND device_id = ?), 0)) AS at",
        (job_id, target, job_id, target),
    )["at"]


def _discard_advance_relay(registry: Registry, offer_id: str, job_id: str, target: str, profile: str) -> None:
    registry.db.execute("DELETE FROM advance_relay_consents WHERE offer_id = ?", (offer_id,))
    registry.db.execute("DELETE FROM relay_consents WHERE offer_id = ? AND relay_profile = ?", (offer_id, profile))
    registry.db.execute(
        "UPDATE assignments SET state = 'CANCELED', closed_at_ms = max(created_at_ms, ?) "
        "WHERE job_id = ? AND target_device_id = ? AND relay_profile = ? AND state IN ('OFFERED','RUNNING')",
        (registry.now_ms, job_id, target, profile),
    )


def _invalidate_advance_relay(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                              job_id: str | None) -> None:
    for row in registry.rows(
        "SELECT c.*, o.job_id, o.target_device_id, o.state, j.state AS job_state, d.revoked_at_ms "
        "FROM advance_relay_consents c JOIN offers o USING (offer_id) JOIN jobs j USING (job_id) "
        "JOIN devices d ON d.device_id = o.target_device_id WHERE (? IS NULL OR o.job_id = ?)",
        (job_id, job_id),
    ):
        offer_id, profile = row["offer_id"], row["relay_profile"]
        target, offer_job = row["target_device_id"], row["job_id"]
        if (row["state"] == "ACCEPTED" and row["job_state"] == "OPEN" and row["revoked_at_ms"] is None
                and profile in _advance_relay_profiles(registry, schedule, profiles, offer_job, target)):
            continue
        _discard_advance_relay(registry, offer_id, offer_job, target, profile)


def sync_relay_invitations(registry: Registry, schedule: FixedSchedule,
                           profiles: Mapping[str, LeaseProfile], job_id: str | None = None) -> None:
    """Apply the target's relay choice when a permitted holder can send missing batches."""
    if schedule.relay_links:
        maintain_leases(registry)
    _invalidate_advance_relay(registry, schedule, profiles, job_id)
    open_rows = registry.rows(
        "SELECT r.invitation_id, r.relay_profile, r.opened_at_ms, o.state, o.job_id, o.target_device_id, "
        "j.state AS job_state, d.revoked_at_ms FROM relay_invitations r JOIN offers o USING (offer_id) "
        "JOIN jobs j USING (job_id) JOIN devices d ON d.device_id = o.target_device_id WHERE r.closed_at_ms IS NULL"
        + (" AND o.job_id = ?" if job_id is not None else ""),
        (job_id,) if job_id is not None else (),
    )
    for row in open_rows:
        if row["state"] != "ACCEPTED" or row["job_state"] != "OPEN" or row["revoked_at_ms"] is not None:
            _close_invitation(registry, row["invitation_id"], "ENDED")
        elif _direct_ack_since(registry, schedule, row["job_id"], row["target_device_id"], row["opened_at_ms"]):
            _close_invitation(registry, row["invitation_id"], "DIRECT_PROGRESS")
        elif row["relay_profile"] not in _relay_reach(
            registry, schedule, profiles, row["job_id"], row["target_device_id"], online_only=False,
        ):
            _close_invitation(registry, row["invitation_id"], "ENDED")
    if not schedule.relay_links:
        return
    offers = registry.rows(
        "SELECT o.offer_id, o.job_id, o.target_device_id, o.accepted_at_ms, c.relay_profile AS advance_profile "
        "FROM offers o JOIN jobs j USING (job_id) JOIN devices d ON d.device_id = o.target_device_id "
        "LEFT JOIN advance_relay_consents c USING (offer_id) "
        "WHERE o.state = 'ACCEPTED' AND j.state = 'OPEN' AND d.revoked_at_ms IS NULL"
        + (" AND o.job_id = ?" if job_id is not None else ""),
        (job_id,) if job_id is not None else (),
    )
    for offer in offers:
        offer_id = offer["offer_id"]
        target, offer_job = offer["target_device_id"], offer["job_id"]
        relays = _relay_reach(registry, schedule, profiles, offer_job, target, online_only=True)
        if not relays:
            continue
        invitation = _open_invitation(registry, offer_id)
        advance = offer["advance_profile"]
        if advance in relays and invitation is not None:
            _close_invitation(registry, invitation["invitation_id"], "ENDED")
            invitation = None
        if invitation is not None or any(relay_confirmed(registry, offer_job, target, link) for link in relays):
            continue
        idle = registry.now_ms - max(offer["accepted_at_ms"], _last_verified_at(registry, offer_job, target))
        if advance in relays:
            if idle >= RELAY_AUTO_AFTER_MS:
                registry.db.execute("INSERT INTO relay_consents VALUES (?, ?, ?)",
                                    (offer_id, advance, registry.now_ms))
                _audit_relay(registry, offer_job, target, "RELAY_CONSENT_AUTO_ACTIVATED")
            continue
        proposal = relay_proposal(registry, schedule, profiles, offer_job, target)
        if proposal is not None and not proposal["confirmed"]:
            profile, reason = proposal["relay_profile"], proposal["reason"]
        else:
            if idle < RELAY_INVITE_AFTER_MS:
                continue
            profile, reason = min(relays), "NO_PROGRESS"
        registry.db.execute(
            "INSERT INTO relay_invitations (offer_id, relay_profile, reason, opened_at_ms) VALUES (?, ?, ?, ?)",
            (offer_id, profile, reason, registry.now_ms),
        )


def confirm_relay(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                  device_id: str, offer_id: str, relay_profile: object) -> dict:
    """Record the target's own confirmation for the relay link of its open invitation."""
    offer = registry.row(
        "SELECT o.job_id, o.state, j.state AS job_state, d.revoked_at_ms "
        "FROM offers o JOIN jobs j USING (job_id) JOIN devices d ON d.device_id = o.target_device_id "
        "WHERE o.offer_id = ? AND o.target_device_id = ?", (offer_id, device_id),
    )
    if offer is None:
        raise RegistryError(404)
    if offer["state"] != "ACCEPTED" or offer["job_state"] != "OPEN" or offer["revoked_at_ms"] is not None:
        raise RegistryError(409)
    if not isinstance(relay_profile, str):
        raise RegistryError(409)
    # Recheck under the write lock so a new batch or lost permission wins a concurrent confirmation.
    sync_relay_invitations(registry, schedule, profiles, offer["job_id"])
    previous = registry.row("SELECT confirmed_at_ms FROM relay_consents WHERE offer_id = ? AND relay_profile = ?",
                            (offer_id, relay_profile))
    if previous is None:
        invitation = _open_invitation(registry, offer_id)
        if invitation is None or invitation["relay_profile"] != relay_profile:
            raise RegistryError(409, "The relay profile is not currently proposed to this device.")
        advance = registry.row("SELECT relay_profile FROM advance_relay_consents WHERE offer_id = ?", (offer_id,))
        if advance is not None:
            _discard_advance_relay(registry, offer_id, offer["job_id"], device_id, advance["relay_profile"])
        confirmed = registry.now_ms
        registry.db.execute("INSERT INTO relay_consents VALUES (?, ?, ?)", (offer_id, relay_profile, confirmed))
        _close_invitation(registry, invitation["invitation_id"], "CONFIRMED")
    else:
        confirmed = previous["confirmed_at_ms"]
    return {"offer_id": offer_id, "job_id": offer["job_id"], "relay_profile": relay_profile,
            "state": "CONFIRMED", "confirmed_at": utc(confirmed)}


def _target_relay_view(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                       job_id: str, offer_id: str, target: str) -> tuple[dict | None, int | None]:
    """The relay proposal a target sees and the invitation behind it, from stored state only."""
    invitation = _open_invitation(registry, offer_id)
    if invitation is not None:
        return ({"relay_profile": invitation["relay_profile"], "reason": invitation["reason"],
                 "confirmed": False}, invitation["invitation_id"])
    consented = {row["relay_profile"] for row in registry.rows(
        "SELECT relay_profile FROM relay_consents WHERE offer_id = ?", (offer_id,))}
    usable = consented & _relay_reach(registry, schedule, profiles, job_id, target, online_only=False)
    if not usable:
        return None, None
    profile = min(usable)
    if registry.row("SELECT 1 FROM advance_relay_consents WHERE offer_id = ? AND relay_profile = ?",
                    (offer_id, profile)):
        return {"relay_profile": profile, "reason": "NO_PROGRESS", "confirmed": True}, None
    latest = registry.row(
        "SELECT reason FROM relay_invitations WHERE offer_id = ? AND close_reason = 'CONFIRMED' "
        "ORDER BY invitation_id DESC LIMIT 1", (offer_id,),
    )
    if latest is None:
        # A consent recorded before schema 6 has no invitation; keep the live reason then.
        proposal = relay_proposal(registry, schedule, profiles, job_id, target)
        reason = proposal["reason"] if proposal is not None else "NO_DIRECT_ROUTE"
    else:
        reason = latest["reason"]
    return {"relay_profile": profile, "reason": reason, "confirmed": True}, None


def with_relay_state(registry: Registry, schedule: FixedSchedule, profiles: Mapping[str, LeaseProfile],
                     status: dict) -> dict:
    """Add relay proposals to a job status: details for the target, a flag for the source."""
    job_id = status["job_id"]
    if status["view"] == "TARGET":
        target = status["target"]
        confirmations = sorted(row["relay_profile"] for row in registry.rows(
            "SELECT relay_profile FROM relay_consents WHERE offer_id = ?", (target["offer_id"],)))
        proposal, invitation = _target_relay_view(registry, schedule, profiles, job_id,
                                                  target["offer_id"], target["device_id"])
        target.update(relay_proposal=proposal, relay_invitation_id=invitation, relay_confirmations=confirmations)
        return status
    for target in status["targets"]:
        proposal, _ = _target_relay_view(registry, schedule, profiles, job_id,
                                         target["offer_id"], target["device_id"])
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
    if not _can_send(registry, job_id, origin, batch_id):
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


def _can_send(registry: Registry, job_id: str, source: str, batch_id: int) -> bool:
    return registry.row(
        "SELECT 1 " + _SENDABLE_INVENTORY + " AND i.device_id = ? AND i.batch_id = ?",
        (job_id, registry.now_ms - HEARTBEAT_TIMEOUT_MS, registry.now_ms, source, batch_id),
    ) is not None
