"""Build and dispatch PLARS snapshots inside the controller write transaction."""

from collections import Counter, defaultdict
from dataclasses import replace

from .. import plars_cooldown as cooldown
from ..plars_decision_log import tick_record
from ..lease_profile import MAX_SESSION_BATCHES, evaluate_lease_budget, session_budget_ms
from ..plars_selection import (
    LEASE_BUDGET, SHORTEST_ETA_FIRST, Batch, Device, Rejection,
    SelectionRound, SharedResource, Snapshot, route_fits, route_rates, select_assignments, transfer_ms,
)
from .config import ControllerConfig
from .leases import ROUTE_SAMPLE_CLOCK_SKEW_MS, ROUTE_SAMPLE_MAX_AGE_MS, maintain_dispatchable_leases
from .plars_eta import Hold, target_etas
from .plars_flow import Flow, read_flow
from .plars_policy import (
    MAX_FORECAST_WORK, Mode, fixed_gateway, gateway_candidates, may_forward, paths_for_mode, projected_makespan,
)
from .registry import Registry, online
from .schedule import PREPARE_LEASE_MS, _RouteChooser, relay_confirmed, reserve_session

# Trial values from #180. They still need a comparison on real machines.
# A receiver without a batch gets this many first, so its paths are known
# before the origin spends a long session on another one.
OPENING_BATCHES = 4
RELAY_SESSION_MS = 30_000
RELAY_SESSION_BATCHES = 16
# An unanswered offer keeps sessions short only this long after the job starts.
OPENING_OFFER_MS = 60_000
# The origin leaves batches to a peer that needs at most this many times as long.
CROSSING_FACTOR = 2


class PlarsScheduler:
    def __init__(self, config: ControllerConfig):
        self.config = config
        self.policy = config.plars
        self.telemetry = self.policy.telemetry
        self.reservations: dict[str, int] = {}
        self.modes: dict[str, tuple[Mode, int]] = {}
        self.tick = 0
        self.receipt_cursor = 0
        self.flow: Flow | None = None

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
        live_sessions = set()
        measured = self.measurements(registry) if self.policy.adaptive_sessions else {}
        self.flow = (read_flow(registry, live_rows, measured, self.config.schedule.direct_link)
                     if self.policy.adaptive_sessions else None)
        for row in live_rows:
            live_by_job[row["job_id"]].append(row)
            session_id = row["session_id"] or row["assignment_id"]
            if session_id in live_sessions:
                continue
            live_sessions.add(session_id)
            link = row["relay_profile"]
            resources = self.path(row["source_device_id"], row["target_device_id"], link)[1]
            # Existing reservations are retained until the assignment closes.
            # For a lease issued outside this scheduler, hold its entire route.
            rate = self.reservations.get(session_id)
            if rate is None:
                rate = min((capacity[key] for key in resources), default=0)
            for key in resources:
                available[key] = max(0, available[key] - rate)
            grants[session_id] = rate
            held_links[link] += 1
            left = row["expires_at_ms"] - registry.now_ms
            holds.append(Hold(link, resources, rate, left))
            busy_rx[row["target_device_id"]].append(left)
            busy_tx[row["source_device_id"]].append(left)

        chooser = _RouteChooser(registry, self.config.schedule, self.config.lease_profiles)
        issued, records, modes = [], [], {}
        receipt_cursor = registry.row("SELECT coalesce(max(rowid), 0) AS cursor FROM receipts")["cursor"]
        # The job that waited longest since its last grant, or since it was
        # created, goes first. A grant released at a batch boundary can then
        # reach another job's receiver, and new jobs cannot starve older ones.
        jobs = registry.rows(
            "SELECT job_id, source_device_id, state FROM jobs j WHERE state = 'OPEN' OR EXISTS "
            "(SELECT 1 FROM receipts r WHERE r.job_id = j.job_id AND r.rowid > ?) "
            "ORDER BY coalesce((SELECT max(a.created_at_ms) FROM assignments a WHERE a.job_id = j.job_id), "
            "created_at_ms), EXISTS (SELECT 1 FROM assignments a WHERE a.job_id = j.job_id), "
            "created_at_ms, j.rowid", (self.receipt_cursor,),
        )
        demand = {job["job_id"]: self.job_view(registry, chooser, job, live_by_job[job["job_id"]],
                                               busy_rx, busy_tx, measured)
                  for job in jobs if self.policy.adaptive_sessions and job["state"] == "OPEN"}
        granted_this_tick = defaultdict(set)
        for job in jobs:
            job_id, origin = job["job_id"], job["source_device_id"]
            live = live_by_job[job_id]
            if job_id in demand:
                # Routes do not depend on slots. Only grants made this tick changed.
                members, devices, batches, leased, routes, rejected, samples = demand[job_id]
                devices = self.current_slots(registry, job_id, devices, busy_rx, busy_tx)
            else:
                members, devices, batches, leased, routes, rejected, samples = self.job_view(
                    registry, chooser, job, live, busy_rx, busy_tx, measured,
                )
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
                max_selections=max(0, self.config.schedule.max_sessions - len(live_sessions) - len(issued))
                if job["state"] == "OPEN" else 0,
            )
            if self.policy.adaptive_sessions:
                snapshot = self.probe_broken(snapshot)
                snapshot = replace(snapshot, routes=self.prefer_measured_forwarding(snapshot, live))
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
                broken=self.flow.broken if self.flow is not None else frozenset(),
            )
            devices, unknown_eta = target_etas(snapshot, holds, deadlines)
            snapshot = replace(snapshot, devices=devices)
            external = self.external_demand(registry, job_id, demand, busy_rx, busy_tx,
                                            granted_this_tick) if len(demand) > 1 and any(
                route.session_runs for route in snapshot.routes
            ) else ()
            if self.flow is not None:
                snapshot = self.keep_crossing(self.one_relay(snapshot))
                snapshot = self.open_receivers(snapshot, self.unanswered(registry, job_id), external)
            snapshot, result = self.yield_broken(snapshot)
            result = SelectionRound(result.selections, result.waiting, tuple(dict.fromkeys(
                (*result.rejected, *rejected),
            )))
            cooldowns = self.lease_decisions(registry, job_id, live, result)
            selected = snapshot.leased | {(item.target_id, batch_id) for item in result.selections
                                          for batch_id in item.batch_ids or (item.batch_id,)}
            route_map = {(route.source_id, route.target_id, route.link): route for route in snapshot.routes}
            granted_runs = {}
            # A target can still get more than one grant in a round, such as a
            # seeding batch and a run. A grouped session takes the others over,
            # so the receiver gets one Croc session instead of several.
            pending = {(item.target_id, item.batch_id): item for item in result.selections}
            kept = []
            for selection in result.selections:
                source, target, link = selection.source_id, selection.target_id, selection.link
                if (target, selection.batch_id) not in pending:
                    continue
                del pending[target, selection.batch_id]
                if (target, selection.batch_id) in granted_this_tick[job_id]:
                    # An earlier session of this tick already carries it.
                    continue
                kept.append(selection)
                batch_ids = (selection.batch_id,)
                route = route_map[source, target, link]
                if route.session_runs:
                    absorbable = {(target, batch_id) for (device, _), item in pending.items() if device == target
                                  for batch_id in item.batch_ids or (item.batch_id,)}
                    batch_ids = self.session_batches(snapshot, route, selection, selected - absorbable,
                                                     granted=granted_this_tick[job_id])
                    selected |= {(target, batch_id) for batch_id in batch_ids}
                    for key in [key for key in pending if key[0] == target and key[1] in batch_ids]:
                        del pending[key]
                granted_this_tick[job_id].update((target, batch_id) for batch_id in batch_ids)
                assignment_id = reserve_session(
                    registry, job_id, batch_ids, source, target, link,
                    members[source]["connection_epoch"], members[target]["connection_epoch"],
                )
                granted_runs[(target, selection.batch_id)] = (batch_ids, selection)
                grants[assignment_id] = selection.goodput_bps
                issued.append(assignment_id)
                held_links[link] += 1
                if self.flow is not None and link in self.config.schedule.relay_links:
                    self.flow = replace(self.flow, relayed=self.flow.relayed | {target})
                busy_tx[source].append(PREPARE_LEASE_MS)
                busy_rx[target].append(PREPARE_LEASE_MS)
                resources = self.path(source, target, link)[1]
                holds.append(Hold(link, resources, selection.goodput_bps, PREPARE_LEASE_MS))
                for key in resources:
                    available[key] -= selection.goodput_bps

            logged = replace(result, selections=tuple(kept))
            record = tick_record(job_id=job_id, tick=self.tick + 1, now_ms=monotonic_ms,
                                 snapshot=snapshot, result=logged, cooldown=cooldowns)
            sizes = {batch.batch_id: batch.size for batch in snapshot.batches}
            for item in record["selections"]:
                batch_ids, selection = granted_runs[(item["target_id"], item["batch_id"])]
                estimated = selection.batch_ids or (selection.batch_id,)
                if tuple(batch_ids) == tuple(estimated) and len(batch_ids) == 1:
                    continue
                # The selection estimated its run. Describe the session granted.
                payload = sum(sizes[batch_id] for batch_id in batch_ids)
                estimate = sum(sizes[batch_id] for batch_id in estimated)
                if len(batch_ids) > 1:
                    item["batch_ids"] = list(batch_ids)
                item["batch_id"] = batch_ids[0]
                if selection.rate_bps:
                    item["finish_in_ms"] += (transfer_ms(payload, selection.rate_bps)
                                             - transfer_ms(estimate, selection.rate_bps))
                for field in ("wan_bytes", "origin_bytes"):
                    if item[field]:
                        record["totals"][field] += payload - item[field]
                        item[field] = payload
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
                {"assignment_id": session_id, "rate_bps": grants[session_id],
                 "link": row["relay_profile"], "state": row["state"],
                 "remaining_ms": row["expires_at_ms"] - registry.now_ms}
                for session_id, row in {(r["session_id"] or r["assignment_id"]): r for r in live}.items()
            ]
            record["receipts"] = [
                dict(row) for row in registry.rows(
                    "SELECT target_device_id, verified_at_ms FROM receipts WHERE job_id = ? "
                    "ORDER BY target_device_id", (job_id,),
                )
            ]
            records.append(record)
        return issued, records, grants, modes, receipt_cursor

    def job_view(self, registry, chooser, job, live, busy_rx, busy_tx, measured):
        """Read one job's members, batches and usable routes for this tick."""
        job_id, origin = job["job_id"], job["source_device_id"]
        members, devices = self.members(registry, job_id, origin, busy_rx, busy_tx)
        batches = tuple(Batch(row["batch_id"], row["size_bytes"]) for row in registry.rows(
            "SELECT batch_id, size_bytes FROM job_batches WHERE job_id = ? ORDER BY batch_id",
            (job_id,),
        ))
        leased = frozenset((row["target_device_id"], row["batch_id"]) for row in live)
        routes, rejected, samples = self.routes(chooser, job_id, devices, batches, leased, measured)
        if self.policy.adaptive_sessions:
            # A pair that ran out of staging space for a group falls back to single leases.
            staging_limited = {
                (row["source_device_id"], row["target_device_id"], row["relay_profile"])
                for row in registry.rows(
                    "SELECT DISTINCT a.source_device_id, a.target_device_id, a.relay_profile "
                    "FROM audit u JOIN assignments a USING (assignment_id) "
                    "WHERE u.job_id = ? AND u.result_code = 'NO_SPACE' AND a.session_id IS NOT NULL",
                    (job_id,),
                )
            }
            routes = tuple(
                replace(route, session_runs=True)
                if ((route.source_id, route.target_id, route.link) not in staging_limited
                    and registry.slot_report(route.source_id).batch_sessions
                    and registry.slot_report(route.target_id).batch_sessions) else route
                for route in routes
            )
        return members, devices, batches, leased, routes, rejected, samples

    def current_slots(self, registry, job_id, devices, busy_rx, busy_tx):
        """Return the devices with slots that count the grants made so far this tick.

        ``reserve_session`` takes free slots off the device rows, so read them again.
        """
        free = {row["device_id"]: row for row in registry.rows(
            "SELECT d.device_id, d.rx_free, d.tx_free FROM job_members m JOIN devices d USING (device_id) "
            "WHERE m.job_id = ?", (job_id,),
        )}
        return tuple(replace(
            device,
            rx_slot_free_in_ms=self.slots("RX", device.device_id, free[device.device_id]["rx_free"], busy_rx),
            tx_slot_free_in_ms=self.slots("TX", device.device_id, free[device.device_id]["tx_free"], busy_tx),
        ) for device in devices)

    def external_demand(self, registry, job_id, demand, busy_rx, busy_tx, granted_this_tick):
        """List routes of other open jobs whose receivers still miss batches.

        Slots and batches granted earlier this tick are taken into account.
        Routes are taken before mode and forwarding preferences, which can
        only make a session yield more often than it has to.
        """
        found = []
        for other_job, (members, devices, batches, leased, routes, _, _) in demand.items():
            if other_job == job_id:
                continue
            current = {device.device_id: device
                       for device in self.current_slots(registry, other_job, devices, busy_rx, busy_tx)}
            sizes = {batch.batch_id: batch.size for batch in batches}
            taken = leased | granted_this_tick[other_job]
            for route in routes:
                sender, receiver = current[route.source_id], current[route.target_id]
                missing = ((route.eligible_batches & sender.verified_batches) - receiver.verified_batches
                           - {batch for device, batch in taken if device == receiver.device_id})
                if missing:
                    found.append((sender, receiver, route, frozenset(missing), sizes))
        return tuple(found)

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
        # Only a batch the inventory did not have yet counts as progress. A
        # grant, a failed session, a repeated ACK or a reconcile does not.
        gained = {row["target_device_id"]: row["at_ms"] for row in registry.rows(
            "SELECT target_device_id, max(occurred_at_ms) AS at_ms FROM audit "
            "WHERE job_id = ? AND result_code IN ('ACKED', 'LATE_ACKNOWLEDGED') GROUP BY target_device_id",
            (job_id,),
        )}
        failed = {row["target_device_id"]: row["at_ms"] for row in registry.rows(
            "SELECT target_device_id, max(closed_at_ms) AS at_ms FROM assignments "
            "WHERE job_id = ? AND state IN ('FAILED', 'EXPIRED') GROUP BY target_device_id", (job_id,),
        )}

        granted = {row["target_device_id"]: row["at_ms"] for row in registry.rows(
            "SELECT target_device_id, max(created_at_ms) AS at_ms FROM assignments "
            "WHERE job_id = ? GROUP BY target_device_id", (job_id,),
        )}

        def failed_ago(device, row):
            # The target steps back once. A later grant to another one ends that.
            at_ms = failed.get(device, 0)
            if at_ms <= progress(device, row) or any(
                other != device and granted_ms >= at_ms for other, granted_ms in granted.items()
            ):
                return None
            return max(0, registry.now_ms - at_ms)

        def progress(device, row):
            return max(gained.get(device, 0), row["accepted_at_ms"] or 0) or registry.now_ms

        total = registry.row("SELECT count(*) AS n FROM job_batches WHERE job_id = ?", (job_id,))["n"]
        unfinished = {device for device, row in members.items()
                      if row["state"] == "ACCEPTED" and len(inventory[device]) < total}

        def reach(device):
            return 0 if self.flow is None else sum(
                other != device and (device, other) not in self.flow.broken for other in unfinished
            )

        devices = tuple(Device(
            device_id=device,
            online=online(row, registry.now_ms),
            reconciled=row["reconciled_epoch"] == row["connection_epoch"],
            verified_batches=frozenset(inventory[device]),
            rx_slot_free_in_ms=self.slots("RX", device, row["rx_free"], busy_rx),
            tx_slot_free_in_ms=self.slots("TX", device, row["tx_free"], busy_tx),
            is_target=row["state"] == "ACCEPTED",
            can_transmit=device == origin or may_forward(row["state"], row["allow_forward"]),
            is_origin=device == origin,
            idle_ms=max(0, registry.now_ms - progress(device, row)),
            failed_ago_ms=failed_ago(device, row),
            reach=reach(device),
        ) for device, row in members.items())
        return members, devices

    def slots(self, role, device, free, busy):
        ceiling = self.config.schedule.max_sessions
        held = busy[device][:ceiling]
        if self.flow is not None:
            free = self.flow.free_slots(role, device, free, len(held))
        return (0,) * min(free, ceiling - len(held)) + tuple(held)

    def stranded(self, chooser, job_id, devices, batches, leased):
        """Receivers with nothing in flight whose every usable source is paused after failures."""
        relay_links = self.config.schedule.relay_links
        receiving = {device for device, _ in leased}
        paused, open_ = set(), set()
        for source_id, target_id, link in self.route_keys(tuple(devices.values())):
            source, target = devices.get(source_id), devices.get(target_id)
            if (source is None or target is None or target_id in receiving or not target.is_target
                    or not target.online or not target.reconciled or not source.can_transmit
                    or not source.online or not source.reconciled
                    or not (missing := (set(batches) - target.verified_batches) & source.verified_batches)):
                continue
            if not any(chooser.fits(source_id, target_id, link, batches[batch]) for batch in missing):
                continue
            if link in relay_links:
                if (self.config.schedule.relay_link(source_id, target_id) == link
                        and relay_confirmed(chooser.registry, job_id, target_id, link)):
                    open_.add(target_id)
            elif chooser.pause_reason(job_id, source_id, target_id, link):
                paused.add(target_id)
            else:
                open_.add(target_id)
        return paused - open_

    def routes(self, chooser, job_id, devices, batches, leased, measured=None):
        devices_by_id = {device.device_id: device for device in devices}
        sizes = {batch.batch_id: batch.size for batch in batches}
        ready_routes, rejected, samples = [], [], []
        stranded = self.stranded(chooser, job_id, devices_by_id, sizes, leased)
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
            if kind == "direct" and chooser.pause_reason(
                    job_id, source_id, target_id, link, stranded=target_id in stranded):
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
            setup_budget = max(estimate.setup_ms, profile.setup_budget_ms)
            observation = (measured or {}).get((source_id, target_id, kind))
            if observation is not None:
                estimate = replace(estimate, goodput_bps=observation["goodput_bps"],
                                   wan=observation["kind"] != "lan")
                goodput_count += 1
                if observation["setup_ms"] is not None:
                    estimate = replace(estimate, setup_ms=observation["setup_ms"])
                    setup_count += 1
            route = replace(
                estimate, link=link, verify_ms=profile.verify_commit_ms,
                lease_budget_ms=min(profile.lease_ms, profile.adapter_timeout_ms),
                lease_margin_ms=profile.margin_ms, lease_setup_ms=setup_budget,
                # Legacy elapsed time starts at the file request. It can rank
                # paths, but request overhead must not shrink the locked budget.
                lease_goodput_bps=profile.min_goodput_bps if observation is not None else None,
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
            samples.append({
                "source_id": source_id, "target_id": target_id, "link": link, "path_kind": kind,
                "setup_samples": setup_count, "goodput_samples": goodput_count,
                **({"measured_path_kind": observation["kind"]} if observation is not None else {}),
            })
        return tuple(ready_routes), rejected, samples

    @staticmethod
    def measurements(registry):
        # Drop stale observations after devices may have changed network. Leave
        # some clock skew for the peer that stamped the verified payload.
        measurements = {}
        fresh = (registry.now_ms - ROUTE_SAMPLE_MAX_AGE_MS, registry.now_ms + ROUTE_SAMPLE_CLOCK_SKEW_MS)
        for row in registry.rows(
            "SELECT r.*, CASE WHEN s.measured_at_ms BETWEEN ? AND ? THEN s.setup_ms END AS setup_ms "
            "FROM route_measurements r LEFT JOIN route_setup_measurements s "
            "USING (source_device_id, target_device_id, kind) "
            "WHERE r.measured_at_ms BETWEEN ? AND ? ORDER BY r.measured_at_ms DESC",
            (*fresh, *fresh),
        ):
            kind = "relay" if row["kind"] == "relay" else "direct"
            measurements.setdefault((row["source_device_id"], row["target_device_id"], kind), row)
        return measurements

    def prefer_measured_forwarding(self, snapshot, live):
        routes, devices = snapshot.routes, snapshot.devices
        devices_by_id = {device.device_id: device for device in devices}
        origin = next(device for device in devices if device.is_origin)
        external = {route.target_id: route for route in routes
                    if route.source_id == origin.device_id and route.link == "direct" and route.wan}
        transmitting = {row["source_device_id"] for row in live}
        incoming = defaultdict(set)
        for row in live:
            incoming[row["target_device_id"]].add(row["batch_id"])
        available = {resource.resource_id: resource.available_bps for resource in snapshot.resources}
        sizes = {batch.batch_id: batch.size for batch in snapshot.batches}
        verified_paths = defaultdict(set)
        for route in routes:
            if route.source_id != origin.device_id:
                verified_paths[route.target_id].update(
                    devices_by_id[route.source_id].verified_batches & route.eligible_batches,
                )

        # Use fast measured LAN hops to decide where to seed future work.
        # Verified candidates compete with each other in the regular ETA choice.
        local = defaultdict(list)
        for route in routes:
            source = devices_by_id[route.source_id]
            external_route = external.get(route.target_id)
            if (not route.wan and route.link == "direct" and not source.is_origin
                    and (0 in source.tx_slot_free_in_ms or route.source_id in transmitting)
                    and external_route is not None and not self.is_broken(route)):
                rate, budget_rate = route_rates(route, available)
                origin_rate, _ = route_rates(external_route, available)
                if not rate or rate <= origin_rate:
                    continue
                eligible = frozenset(batch for batch in route.eligible_batches & external_route.eligible_batches
                    if route_fits(route, sizes[batch], budget_rate)
                                     and route.setup_ms + (sizes[batch] * 8000 + rate - 1) // rate
                                     <= external_route.setup_ms
                                     + (sizes[batch] * 8000 + max(1, origin_rate) - 1) // max(1, origin_rate))
                if not eligible:
                    continue
                local[route.target_id].append(replace(route, eligible_batches=eligible))

        def downstream(seed):
            found = {seed}
            pending = [seed]
            while pending:
                current = pending.pop()
                for target, candidates in local.items():
                    if target not in found and any(route.source_id == current for route in candidates):
                        found.add(target)
                        pending.append(target)
            return found - {seed}

        reached = {device.device_id: downstream(device.device_id) for device in devices if device.is_target}
        rank = {peer: (-len(targets), peer) for peer, targets in reached.items()}
        deferred = defaultdict(set)
        local_work = set()
        for target, candidates in local.items():
            receiver = devices_by_id[target]
            for route in candidates:
                verified = devices_by_id[route.source_id].verified_batches
                shareable = (verified | incoming[route.source_id]) & route.eligible_batches
                deferred[target].update(shareable - verified_paths[target])
                if (0 in receiver.rx_slot_free_in_ms
                        and 0 in devices_by_id[route.source_id].tx_slot_free_in_ms
                        and verified & shareable - receiver.verified_batches - incoming[target]):
                    local_work.add(route.source_id)

        # Seed an eligible receiver that can serve more of the measured
        # network before sending duplicate batches over the external link.
        # The strict ordering leaves at least one seed even with mutual links.
        for seed, targets in reached.items():
            seed_route = external.get(seed)
            if seed_route is None or 0 not in devices_by_id[seed].rx_slot_free_in_ms:
                continue
            seedable = (seed_route.eligible_batches & origin.verified_batches) - devices_by_id[seed].verified_batches
            for target, candidates in local.items():
                if target in targets and rank[seed] < rank[target]:
                    for candidate in candidates:
                        if candidate.source_id == seed:
                            deferred[target].update(seedable & candidate.eligible_batches - verified_paths[target])
        preferred = []
        for route in routes:
            if route.link in self.config.schedule.relay_links:
                # Seeding only defers a usable direct path. It must not make
                # an earlier relay confirmation take effect while direct works.
                route = replace(route, eligible_batches=route.eligible_batches - (
                    deferred[route.target_id] & origin.verified_batches
                ))
            elif route.wan and route.link == "direct":
                eligible = route.eligible_batches
                if route.source_id == origin.device_id:
                    eligible -= deferred[route.target_id]
                origin_route = external.get(route.target_id)
                # Keep a forwarder's slot for verified work on a faster path
                # when the origin can serve the same WAN work at the same rate.
                if (route.source_id in local_work and origin_route is not None
                        and not self.is_broken(origin_route)
                        and 0 in origin.tx_slot_free_in_ms):
                    peer_rate, _ = route_rates(route, available)
                    origin_rate, budget_rate = route_rates(origin_route, available)
                    if origin_rate >= peer_rate > 0 and origin_route.setup_ms <= route.setup_ms:
                        eligible -= {batch for batch in origin_route.eligible_batches & origin.verified_batches
                                     if route_fits(origin_route, sizes[batch], budget_rate)}
                route = replace(route, eligible_batches=eligible)
            preferred.append(route)
        return tuple(preferred)

    @staticmethod
    def unanswered(registry, job_id):
        """Return the targets whose offer is still fresh enough to expect an answer."""
        return frozenset(row["target_device_id"] for row in registry.rows(
            "SELECT o.target_device_id FROM offers o JOIN jobs j USING (job_id) "
            "WHERE o.job_id = ? AND o.state = 'PENDING' AND j.created_at_ms > ?",
            (job_id, registry.now_ms - OPENING_OFFER_MS),
        ))

    def open_receivers(self, snapshot, unanswered, external=()):
        """Keep origin sessions short until every receiver has had a first one.

        The limit is part of the snapshot, so ranking, reservations and the
        granted session all use the same run. A receiver the origin could not
        reach does not count, and receivers of the sender's other jobs do.
        """
        origin = next(device.device_id for device in snapshot.devices if device.is_origin)
        served = {target for target, _ in snapshot.leased}
        reachable = {route.target_id for route in snapshot.routes if route.source_id == origin}
        waiting = set(unanswered)
        waiting.update(
            device.device_id for device in snapshot.devices
            if device.is_target and device.online and device.reconciled and not device.verified_batches
            and device.device_id in reachable - served and (origin, device.device_id) not in self.flow.broken
        )
        waiting.update(
            (receiver.device_id, "other job") for sender, receiver, _, missing, _ in external
            if sender.device_id == origin and missing and not receiver.verified_batches
            and 0 in receiver.rx_slot_free_in_ms
            and (origin, receiver.device_id) not in self.flow.broken
        )

        largest = max((batch.size for batch in snapshot.batches), default=1)

        def limited(route):
            if not route.session_runs:
                return route
            if route.link in self.config.schedule.relay_links:
                # Short relay sessions let a direct path that works again take over.
                rate = self.flow.relay_rates.get((route.source_id, route.target_id), 0)
                limit = max(OPENING_BATCHES, rate * RELAY_SESSION_MS // (8_000 * largest))
                # Leave batches for the direct path to prove itself with.
                limit = min(limit, RELAY_SESSION_BATCHES)
                return replace(route, session_limit=min(limit, route.session_limit or limit))
            if route.source_id != origin or not waiting - {route.target_id}:
                return route
            limit = OPENING_BATCHES if route.session_limit is None else min(route.session_limit, OPENING_BATCHES)
            return replace(route, session_limit=limit)

        return replace(snapshot, routes=tuple(map(limited, snapshot.routes)), opening_batches=OPENING_BATCHES)

    def one_relay(self, snapshot):
        """Leave a receiver's other slot to its direct paths while a relay serves it."""
        return replace(snapshot, routes=tuple(
            route for route in snapshot.routes
            if route.target_id not in self.flow.relayed or route.link not in self.config.schedule.relay_links
        ))

    def is_broken(self, route):
        return (self.flow is not None and route.link not in self.config.schedule.relay_links
                and (route.source_id, route.target_id) in self.flow.broken)

    def probe_broken(self, snapshot):
        """Try a pair again with one batch. A verified batch lifts the limit."""
        return replace(snapshot, routes=tuple(
            replace(route, session_limit=1) if route.session_runs and self.is_broken(route) else route
            for route in snapshot.routes
        ))

    def yield_broken(self, snapshot):
        """Select without broken pairs first. They serve receivers left with nothing.

        A receiver with a broken pair tries its healthy direct pairs, then a
        relay it allowed, then the broken pairs. Its relay only waits for a
        healthy pair that can start now. Each later selection only gets
        what the earlier ones left over, so a retry never takes a slot, batch
        or bandwidth from a healthy pair.
        """
        broken = {route.target_id for route in snapshot.routes if self.is_broken(route)}
        if not broken:
            return snapshot, select_assignments(snapshot)
        relay_links = self.config.schedule.relay_links

        devices = {device.device_id: device for device in snapshot.devices}
        direct = {
            route.target_id for route in snapshot.routes
            if route.link not in relay_links and not self.is_broken(route)
            and 0 in devices[route.source_id].tx_slot_free_in_ms
            and any((route.target_id, batch) not in snapshot.leased for batch in
                    route.eligible_batches & devices[route.source_id].verified_batches
                    - devices[route.target_id].verified_batches)
        }

        def rank(route):
            if self.is_broken(route):
                return 2
            return int(route.link in relay_links and route.target_id in broken & direct)

        ranks = {(route.source_id, route.target_id, route.link): rank(route) for route in snapshot.routes}
        idle, result = None, SelectionRound((), (), ())
        for level in sorted(set(ranks.values()) | {0}):
            taken = {(item.source_id, item.target_id, item.link) for item in result.selections}
            tried = replace(snapshot, routes=tuple(
                route for route in snapshot.routes
                if ranks[key := (route.source_id, route.target_id, route.link)] == 0 or key in taken
                or ranks[key] <= level and route.target_id in (idle or ())
            ))
            if idle is None:
                result = select_assignments(tried)
            else:
                extra = select_assignments(replace(
                    self.after(tried, result.selections),
                    routes=tuple(route for route in tried.routes if route.target_id in idle),
                ))
                result = SelectionRound(
                    (*result.selections, *extra.selections),
                    (*(item for item in result.waiting if item.target_id not in idle),
                     *(item for item in extra.waiting if item.target_id in idle)),
                    tuple(dict.fromkeys((*result.rejected, *extra.rejected))),
                )
            served = {selection.target_id for selection in result.selections}
            idle = {device.device_id for device in snapshot.devices
                    if device.device_id in broken - served and 0 in device.rx_slot_free_in_ms}
            if not idle:
                break
        return tried, result

    @staticmethod
    def after(snapshot, selections):
        """Return the snapshot as it stands once the selections are granted."""
        paths = {(route.source_id, route.target_id, route.link): route.resources for route in snapshot.routes}
        tx = {device.device_id: list(device.tx_slot_free_in_ms) for device in snapshot.devices}
        rx = {device.device_id: list(device.rx_slot_free_in_ms) for device in snapshot.devices}
        free = {resource.resource_id: resource.available_bps for resource in snapshot.resources}
        links, leased = dict(snapshot.link_slots), set(snapshot.leased)
        for item in selections:
            for slots in (tx[item.source_id], rx[item.target_id]):
                slots[slots.index(0)] = item.finish_in_ms
            for key in paths[item.source_id, item.target_id, item.link]:
                free[key] -= item.goodput_bps
            if item.link:
                links[item.link] -= 1
            leased.update((item.target_id, batch_id) for batch_id in item.batch_ids or (item.batch_id,))
        limit = snapshot.max_selections
        return replace(
            snapshot,
            devices=tuple(replace(device, tx_slot_free_in_ms=tuple(tx[device.device_id]),
                                  rx_slot_free_in_ms=tuple(rx[device.device_id])) for device in snapshot.devices),
            resources=tuple(replace(resource, available_bps=free[resource.resource_id])
                            for resource in snapshot.resources),
            link_slots=tuple(links.items()), leased=frozenset(leased),
            max_selections=None if limit is None else limit - len(selections),
        )

    def keep_crossing(self, snapshot):
        """Leave to a proven peer what it holds or is receiving, so the origin sends it once.

        Once receivers hold every batch, an origin with free capacity has
        nothing else to send. It then competes with the peers.
        """
        devices = {device.device_id: device for device in snapshot.devices}
        origin = next(device.device_id for device in snapshot.devices if device.is_origin)
        held = frozenset().union(*(device.verified_batches for device in snapshot.devices if not device.is_origin))
        if len(held) == len(snapshot.batches) and self.flow.can_join(origin):
            return snapshot
        incoming = defaultdict(set)
        for target, batch in snapshot.leased:
            incoming[target].add(batch)
        rates, relay_links = self.flow.rates, self.config.schedule.relay_links
        sizes = {batch.batch_id: batch.size for batch in snapshot.batches}
        # Until the origin has reached a receiver, its best other pair is the estimate.
        best = max((rate for (source, _), rate in rates.items() if source == origin), default=None)
        direct = {route.target_id: route for route in snapshot.routes
                  if route.source_id == origin and route.link not in relay_links}
        crossing = defaultdict(set)
        for route in snapshot.routes:
            peer, pair = devices[route.source_id], (route.source_id, route.target_id)
            if peer.is_origin or route.link in relay_links or pair in self.flow.broken or pair not in rates:
                continue
            supply = set(peer.verified_batches)
            if (origin, peer.device_id) not in self.flow.slow:
                supply |= incoming[peer.device_id]
            missing = sizes.keys() - devices[route.target_id].verified_batches
            supply &= route.eligible_batches & missing
            own = direct.get(route.target_id)
            # The peer keeps gaining batches, so compare all that is missing.
            payload = sum(sizes[batch] for batch in missing)
            # A peer much slower than the origin, setup included, saves nothing.
            direct_rate = rates.get((origin, route.target_id), best)
            # A broken origin path is only a probe, and yields to the peer by itself.
            if supply and own is not None and not self.is_broken(own) and (
                direct_rate is None or route.setup_ms + transfer_ms(payload, rates[pair])
                <= CROSSING_FACTOR * (own.setup_ms + transfer_ms(payload, direct_rate))
            ):
                crossing[route.target_id] |= supply
        return replace(snapshot, routes=tuple(
            replace(route, eligible_batches=route.eligible_batches - crossing[route.target_id])
            if route.source_id == origin and route.link not in relay_links else route
            for route in snapshot.routes
        ))

    def session_batches(self, snapshot, route, selection, reserved, granted=frozenset()):
        """Extend a grant to contiguous missing batches without taking another slot."""
        devices = {device.device_id: device for device in snapshot.devices}
        source = devices[selection.source_id]
        target = devices[selection.target_id]
        profile = self.config.lease_profiles[route.link]
        eligible = (route.eligible_batches & source.verified_batches) - target.verified_batches
        run = frozenset(selection.batch_ids or (selection.batch_id,))
        limit = MAX_SESSION_BATCHES if route.session_limit is None else min(route.session_limit, MAX_SESSION_BATCHES)
        if len(run) > 1 or route.session_limit is not None:
            # The selection ranked and reserved this run. Stay within it.
            eligible &= run
        # A seeding grant names one batch and may still take its free neighbors.
        eligible -= {batch for device, batch in reserved if device == target.device_id} - run
        # Runs of two grants can overlap. A batch already granted this tick
        # never goes out twice, even inside this grant's own run.
        eligible -= {batch for device, batch in granted if device == target.device_id}
        sizes = {batch.batch_id: batch.size for batch in snapshot.batches}
        first = last = selection.batch_id

        def fits(payload, count):
            return evaluate_lease_budget(
                batch_bytes=payload, min_goodput_bps=min(selection.goodput_bps, profile.min_goodput_bps),
                remaining_lease_ms=session_budget_ms(profile.lease_ms, count),
                remaining_adapter_ms=session_budget_ms(profile.adapter_timeout_ms, count),
                remaining_setup_ms=route.lease_setup_ms,
                verify_commit_ms=profile.verify_commit_ms * count,
                margin_ms=profile.margin_ms,
            ).fits

        total = sizes[first]
        # The quickest individual batch can be the short tail. Extend toward
        # the start of its run before adding later batches.
        while first - 1 in eligible and last - first + 1 < limit:
            payload = total + sizes[first - 1]
            if not fits(payload, last - first + 2):
                break
            first -= 1
            total = payload
        while last + 1 in eligible and last - first + 1 < limit:
            payload = total + sizes[last + 1]
            if not fits(payload, last - first + 2):
                break
            last += 1
            total = payload
        return tuple(range(first, last + 1))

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
