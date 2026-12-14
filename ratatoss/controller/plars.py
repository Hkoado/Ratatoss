"""Build and dispatch PLARS snapshots inside the controller write transaction."""

from collections import Counter, defaultdict
from dataclasses import replace

from .. import plars_cooldown as cooldown
from ..plars_decision_log import tick_record
from ..plars_selection import (
    LEASE_BUDGET, SHORTEST_ETA_FIRST, Batch, Device, Rejection,
    SelectionRound, SharedResource, Snapshot, select_assignments,
)
from .config import ControllerConfig
from .leases import maintain_dispatchable_leases
from .plars_eta import Hold, target_etas
from .plars_policy import (
    MAX_FORECAST_WORK, Mode, fixed_gateway, gateway_candidates, may_forward, paths_for_mode, projected_makespan,
)
from .registry import Registry, online
from .schedule import PREPARE_LEASE_MS, _RouteChooser, relay_confirmed, reserve_assignment


class PlarsScheduler:
    def __init__(self, config: ControllerConfig):
        self.config = config
        self.policy = config.plars
        self.telemetry = self.policy.telemetry
        self.reservations: dict[str, int] = {}
        self.modes: dict[str, tuple[Mode, int]] = {}
        self.tick = 0
        self.receipt_cursor = 0

    def dispatch(self, registry: Registry, monotonic_ms: int):
        registry.expire_offers()
        maintain_dispatchable_leases(registry)
        capacity = self.policy.bottlenecks
        available = dict(capacity)
        held_links: Counter[str] = Counter()
        live_rows = registry.rows(
            "SELECT * FROM assignments WHERE state IN ('OFFERED','RUNNING') ORDER BY rowid"
        )
        grants, holds = {}, []
        busy_rx, busy_tx, live_by_job = defaultdict(list), defaultdict(list), defaultdict(list)
        for row in live_rows:
            link = row["relay_profile"]
            resources = self.path(row["source_device_id"], row["target_device_id"], link)[1]
            # Existing reservations are retained until the assignment closes.
            # For a lease issued outside this scheduler, hold its entire route.
            rate = self.reservations.get(row["assignment_id"])
            if rate is None:
                rate = min((capacity[key] for key in resources), default=0)
            for key in resources:
                available[key] = max(0, available[key] - rate)
            grants[row["assignment_id"]] = rate
            held_links[link] += 1
            left = row["expires_at_ms"] - registry.now_ms
            holds.append(Hold(link, resources, rate, left))
            busy_rx[row["target_device_id"]].append(left)
            busy_tx[row["source_device_id"]].append(left)
            live_by_job[row["job_id"]].append(row)

        chooser = _RouteChooser(registry, self.config.schedule, self.config.lease_profiles)
        issued, records, modes = [], [], {}
        receipt_cursor = registry.row("SELECT coalesce(max(rowid), 0) AS cursor FROM receipts")["cursor"]
        for job in registry.rows(
            "SELECT job_id, source_device_id, state FROM jobs j WHERE state = 'OPEN' OR EXISTS "
            "(SELECT 1 FROM receipts r WHERE r.job_id = j.job_id AND r.rowid > ?) "
            "ORDER BY created_at_ms, j.rowid", (self.receipt_cursor,),
        ):
            job_id, origin = job["job_id"], job["source_device_id"]
            live = live_by_job[job_id]
            members, devices = self.members(registry, job_id, origin, busy_rx, busy_tx)
            batches = tuple(Batch(row["batch_id"], row["size_bytes"]) for row in registry.rows(
                "SELECT batch_id, size_bytes FROM job_batches WHERE job_id = ? ORDER BY batch_id",
                (job_id,),
            ))
            leased = frozenset((row["target_device_id"], row["batch_id"]) for row in live)
            routes, rejected, samples = self.routes(chooser, job_id, devices, batches, leased)
            deadlines = {(row["target_device_id"], row["batch_id"]): row["expires_at_ms"] - registry.now_ms
                         for row in live}
            snapshot = Snapshot(
                batches=batches, devices=devices, routes=routes,
                resources=tuple(SharedResource(key, value) for key, value in sorted(available.items())),
                leased=leased, tolerance_ms=self.policy.tolerance_ms,
                target_order=SHORTEST_ETA_FIRST, seed_first=True,
                starvation_ms=self.policy.starvation_ms,
                link_slots=tuple((link, max(0, count - held_links[link]))
                                 for link, count in self.config.schedule.link_slots.items()),
                max_selections=max(0, self.config.schedule.max_sessions - len(live_rows) - len(issued))
                if job["state"] == "OPEN" else 0,
            )
            devices, _ = target_etas(snapshot, holds, deadlines)
            snapshot = replace(snapshot, devices=devices)
            mode, adopted, mode_decision = self.mode(
                job_id, monotonic_ms, snapshot, samples, bool(live),
            )
            if job["state"] == "OPEN":
                modes[job_id] = mode, adopted
            relay_links = self.config.schedule.relay_links
            snapshot, overrides = paths_for_mode(
                snapshot, mode, relay_links, allow_relay_fallback=self.policy.mode == "auto",
            )
            devices, unknown_eta = target_etas(snapshot, holds, deadlines)
            snapshot = replace(snapshot, devices=devices)
            result = select_assignments(snapshot)
            result = SelectionRound(result.selections, result.waiting, tuple(dict.fromkeys(
                (*result.rejected, *rejected),
            )))
            cooldowns = self.lease_decisions(registry, job_id, live, result)
            for selection in result.selections:
                source, target, link = selection.source_id, selection.target_id, selection.link
                assignment_id = reserve_assignment(
                    registry, job_id, selection.batch_id, source, target, link,
                    members[source]["connection_epoch"], members[target]["connection_epoch"],
                )
                grants[assignment_id] = selection.goodput_bps
                issued.append(assignment_id)
                held_links[link] += 1
                busy_tx[source].append(PREPARE_LEASE_MS)
                busy_rx[target].append(PREPARE_LEASE_MS)
                resources = self.path(source, target, link)[1]
                holds.append(Hold(link, resources, selection.goodput_bps, PREPARE_LEASE_MS))
                for key in resources:
                    available[key] -= selection.goodput_bps

            record = tick_record(job_id=job_id, tick=self.tick + 1, now_ms=monotonic_ms,
                                 snapshot=snapshot, result=result, cooldown=cooldowns)
            record["controller_wall_time_ms"] = registry.now_ms
            record["job_state"] = job["state"]
            record["policy"]["mode"] = mode.name
            record["policy"]["gateway"] = mode.gateway
            record["policy"]["configured_mode"] = self.policy.mode
            record["policy"]["min_samples"] = self.policy.min_samples
            record["policy"]["cooldown"] = {
                "cooldown_ms": self.policy.cooldown.cooldown_ms,
                "min_gain_ms": self.policy.cooldown.min_gain_ms,
                "min_gain_permille": self.policy.cooldown.min_gain_permille,
            }
            record["mode_decision"] = mode_decision
            mode_decision["direct_path_overrides"] = []
            mode_decision["relay_path_fallbacks"] = []
            for item in result.selections:
                if (item.source_id, item.target_id, item.link) in overrides:
                    field = "relay_path_fallbacks" if item.link in relay_links else "direct_path_overrides"
                    mode_decision[field].append({
                        "source_id": item.source_id, "target_id": item.target_id, "link": item.link,
                        "batch_id": item.batch_id,
                    })
            record["inputs"]["route_samples"] = samples
            record["inputs"]["sample_digest"] = self.policy.sample_digest
            record["inputs"]["bottlenecks_bps"] = dict(capacity)
            record["inputs"]["unknown_eta_targets"] = sorted(unknown_eta)
            record["inputs"]["held_assignments"] = [
                {"assignment_id": row["assignment_id"], "rate_bps": grants[row["assignment_id"]],
                 "link": row["relay_profile"], "state": row["state"],
                 "remaining_ms": row["expires_at_ms"] - registry.now_ms}
                for row in live
            ]
            record["receipts"] = [
                dict(row) for row in registry.rows(
                    "SELECT target_device_id, verified_at_ms FROM receipts WHERE job_id = ? "
                    "ORDER BY target_device_id", (job_id,),
                )
            ]
            records.append(record)
        return issued, records, grants, modes, receipt_cursor

    def path(self, source: str, target: str, link: str) -> tuple[bool, tuple[str, ...]]:
        if self.policy.path_resolver is not None:
            return self.policy.path_resolver(source, target, link)
        return self.policy.paths.get((source, target, link), (False, ()))

    def route_keys(self, devices):
        if self.policy.path_resolver is None:
            yield from self.policy.paths
            return
        schedule = self.config.schedule
        for source in devices:
            if not (source.can_transmit and source.online and source.reconciled):
                continue
            for target in devices:
                if not (target.is_target and target.online and target.reconciled):
                    continue
                for route_link in (schedule.direct_link, schedule.relay_link):
                    if (link := route_link(source.device_id, target.device_id)) is not None:
                        yield source.device_id, target.device_id, link

    def members(self, registry, job_id, origin, busy_rx, busy_tx):
        members = {row["device_id"]: row for row in registry.rows(
            "SELECT d.device_id, d.revoked_at_ms, d.heartbeat_at_ms, d.connection_epoch, d.rx_free, d.tx_free, "
            "m.reconciled_epoch, o.state, o.allow_forward, o.accepted_at_ms "
            "FROM job_members m JOIN devices d USING (device_id) "
            "LEFT JOIN offers o ON o.job_id = m.job_id AND o.target_device_id = d.device_id "
            "WHERE m.job_id = ? ORDER BY d.device_id", (job_id,),
        )}
        inventory = defaultdict(set)
        for row in registry.rows(
            "SELECT device_id, batch_id FROM inventory WHERE job_id = ?", (job_id,),
        ):
            inventory[row["device_id"]].add(row["batch_id"])
        last_grant = {row["target_device_id"]: row["last_grant"] for row in registry.rows(
            "SELECT target_device_id, max(created_at_ms) AS last_grant FROM assignments "
            "WHERE job_id = ? GROUP BY target_device_id", (job_id,),
        )}
        devices = tuple(Device(
            device_id=device,
            online=online(row, registry.now_ms),
            reconciled=row["reconciled_epoch"] == row["connection_epoch"],
            verified_batches=frozenset(inventory[device]),
            rx_slot_free_in_ms=self.slots(row["rx_free"], busy_rx[device]),
            tx_slot_free_in_ms=self.slots(row["tx_free"], busy_tx[device]),
            is_target=row["state"] == "ACCEPTED",
            can_transmit=device == origin or may_forward(row["state"], row["allow_forward"]),
            is_origin=device == origin,
            idle_ms=max(0, registry.now_ms - last_grant.get(device, row["accepted_at_ms"] or registry.now_ms)),
        ) for device, row in members.items())
        return members, devices

    def slots(self, free, held):
        ceiling = self.config.schedule.max_sessions
        held = held[:ceiling]
        return (0,) * min(free, ceiling - len(held)) + tuple(held)

    def routes(self, chooser, job_id, devices, batches, leased):
        devices_by_id = {device.device_id: device for device in devices}
        sizes = {batch.batch_id: batch.size for batch in batches}
        ready_routes, rejected, samples = [], [], []
        for source_id, target_id, link in self.route_keys(devices):
            wan, resources = self.path(source_id, target_id, link)
            source, target = devices_by_id.get(source_id), devices_by_id.get(target_id)
            if (source is None or target is None or not source.can_transmit or not target.is_target
                    or not source.online or not source.reconciled or not target.online or not target.reconciled):
                continue
            schedule = self.config.schedule
            kind = "relay" if link in schedule.relay_links else "direct"
            if kind == "relay" and schedule.relay_link(source_id, target_id) != link:
                continue
            if kind == "direct" and chooser.pause_reason(job_id, source_id, target_id, link):
                rejected.append(Rejection(source_id, target_id, "DIRECT_RETRY_COOLDOWN"))
                continue
            if kind == "relay" and not relay_confirmed(chooser.registry, job_id, target_id, link):
                rejected.append(Rejection(source_id, target_id, "RELAY_CONSENT_REQUIRED"))
                continue
            profile = self.config.lease_profiles[link]
            estimate = self.telemetry.route(source_id, target_id, kind, wan=wan, resources=resources)
            setup_count, goodput_count = self.telemetry.sample_counts(source_id, target_id, kind)
            # A configured link budget only stands in for a route with no learned samples.
            if link_estimate := self.policy.link_estimates.get(link):
                if not setup_count:
                    estimate = replace(estimate, setup_ms=link_estimate.setup_ms)
                if not goodput_count:
                    estimate = replace(estimate, goodput_bps=link_estimate.goodput_bps)
            route = replace(
                estimate, link=link, verify_ms=profile.verify_commit_ms,
                lease_budget_ms=min(profile.lease_ms, profile.adapter_timeout_ms),
                lease_margin_ms=profile.margin_ms, lease_setup_ms=profile.setup_budget_ms,
            )
            eligible = frozenset(batch for batch, size in sizes.items()
                                 if chooser.fits(source_id, target_id, link, size))
            missing = set(sizes) - target.verified_batches - {
                batch for device, batch in leased if device == target_id
            }
            if missing & source.verified_batches - eligible:
                rejected.append(Rejection(source_id, target_id, LEASE_BUDGET))
            if not eligible:
                continue
            ready_routes.append(replace(route, eligible_batches=eligible))
            samples.append({"source_id": source_id, "target_id": target_id, "link": link, "path_kind": kind,
                            "setup_samples": setup_count, "goodput_samples": goodput_count})
        return tuple(ready_routes), rejected, samples

    def mode(self, job_id, now, snapshot, samples, busy):
        configured = self.policy.mode
        forwarders = gateway_candidates(snapshot.devices)
        if configured != "auto":
            gateway = fixed_gateway(snapshot.devices) if configured == "gateway" else None
            return Mode(configured, gateway), now, {"reason": "CONFIGURED"}

        previous = self.modes.get(job_id)
        current, adopted = previous or (Mode("swarm"), now)
        if busy:
            return current, adopted, {"reason": "ACTIVE_RESERVATIONS"}
        threshold = self.policy.min_samples
        if not samples or any(min(item["goodput_samples"], item["setup_samples"]) < threshold for item in samples):
            return current, adopted, {"reason": "INSUFFICIENT_SAMPLES"}

        candidates = [Mode("direct"), *(Mode("gateway", peer) for peer in forwarders), Mode("swarm")]
        missing = sum(len(snapshot.batches) - len(device.verified_batches) for device in snapshot.devices
                      if device.is_target)
        if missing * len(snapshot.batches) * (
            len(snapshot.routes) + len(snapshot.devices)
        ) * len(candidates) > MAX_FORECAST_WORK:
            return current, adopted, {"reason": "FORECAST_LIMIT"}
        scores = {mode: projected_makespan(snapshot, mode, self.config.schedule.relay_links)
                  for mode in candidates}
        feasible = [mode for mode in candidates if scores[mode] is not None]
        gateway_scores = [eta for mode, eta in scores.items() if mode.name == "gateway" and eta is not None]
        decision = {"makespan_ms": {"direct": scores[Mode("direct")], "swarm": scores[Mode("swarm")],
                                    "gateway": min(gateway_scores, default=None)}}
        if not feasible:
            decision["reason"] = "NO_FEASIBLE_MODE"
            return current, adopted, decision
        best = min(feasible, key=lambda mode: scores[mode])
        if previous is None or scores.get(current) is None:
            decision["reason"] = "INITIAL_FORECAST" if previous is None else "MODE_UNAVAILABLE"
            return best, now, decision
        if best == current:
            decision["reason"] = cooldown.SAME_PLAN
            return current, adopted, decision
        option = cooldown.PlanOption(f"{current.name}/{current.gateway}", job_id, 0, scores[current])
        candidate = cooldown.PlanOption(f"{best.name}/{best.gateway}", job_id, 0, scores[best])
        change = cooldown.decide(
            cooldown.CurrentPlan(option, min(adopted, now), cooldown.NOT_STARTED),
            candidate, now_ms=now, config=self.policy.cooldown,
        )
        decision.update(reason=change.reason, gain_ms=change.gain_ms,
                        gain_permille=change.gain_permille, cooldown_left_ms=change.cooldown_left_ms)
        return (best, now, decision) if change.action == cooldown.SWITCH else (current, adopted, decision)

    def lease_decisions(self, registry, job_id, live, result):
        answers = {}
        for row in live:
            running = row["state"] == "RUNNING"
            current = cooldown.CurrentPlan(
                cooldown.PlanOption(row["source_device_id"], row["target_device_id"], row["batch_id"], 0),
                min(row["created_at_ms"], registry.now_ms),
                cooldown.RUNNING if running else cooldown.NOT_STARTED,
            )
            answers[row["target_device_id"]] = cooldown.decide(
                current, None, now_ms=registry.now_ms, config=self.policy.cooldown,
            )
        for selection in result.selections:
            row = registry.row(
                "SELECT * FROM assignments WHERE job_id = ? AND target_device_id = ? AND batch_id = ? "
                "ORDER BY rowid DESC LIMIT 1", (job_id, selection.target_id, selection.batch_id),
            )
            if row is None or row["state"] not in {"FAILED", "EXPIRED", "CANCELED"}:
                continue
            state = {"FAILED": cooldown.FAILED, "EXPIRED": cooldown.LEASE_EXPIRED,
                     "CANCELED": cooldown.NOT_STARTED}[row["state"]]
            current = cooldown.CurrentPlan(
                cooldown.PlanOption(row["source_device_id"], row["target_device_id"], row["batch_id"],
                                    0, route_available=False),
                min(row["created_at_ms"], registry.now_ms), state,
            )
            replacement = cooldown.PlanOption(selection.source_id, selection.target_id,
                                              selection.batch_id, selection.finish_in_ms)
            answers.setdefault(selection.target_id, cooldown.decide(
                current, replacement, now_ms=registry.now_ms, config=self.policy.cooldown,
            ))
        return answers
