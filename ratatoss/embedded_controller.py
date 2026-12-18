"""The sender's loopback controller and paired-mode authorization."""

import json
import logging
import os
import secrets
import tempfile
import threading
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from fastapi import Request
from starlette.concurrency import run_in_threadpool

from ._store_files import check_path, sync_directory
from .controller.api import respond
from .controller.common import HEARTBEAT_TIMEOUT_MS, Reply, error
from .controller.config import ControllerConfig, PlarsConfig, default_embedded_plars, load_embedded_plars
from .controller.control_api import create_control_app
from .controller.leases import LeaseProfile
from .controller.registry import Registry, RegistryError, is_uuid4
from .controller.runtime import ControllerRuntime
from .controller.schedule import FixedSchedule
from .controller_client import ControllerClient
from .database import NODE_DATABASE_NAME, open_database
from .job_roster import CredentialPackage, Member, Roster, digest_of, secret_digest
from .pair_store import list_pairs, pair_for_token
from .transfer_flow import record_connections, record_event, transfer_flow

CONTROL_PORT = 7101
PLARS_PROFILE = "embedded-plars.toml"
LOGGER = logging.getLogger(__name__)
RECEIPT_REQUEST = ("POST", "/v1/jobs/{job_id}/receipt")
PAIR_REQUESTS = {
    ("GET", "/v1/offers"),
    ("GET", "/v1/offers/{offer_id}"),
    ("POST", "/v1/offers/{offer_id}/decision"),
}
JOB_REQUESTS = {
    ("POST", "/v1/devices/me/heartbeat"),
    ("GET", "/v1/devices/me/assignments"),
    ("GET", "/v1/jobs/{job_id}/status"),
    ("POST", "/v1/jobs/{job_id}/reconcile"),
    ("POST", "/v1/assignments/{assignment_id}/fail"),
}
RX_REQUESTS = {
    ("GET", "/v1/offers/{offer_id}"),
    ("POST", "/v1/offers/{offer_id}/relay-consent"),
    ("POST", "/v1/offers/{offer_id}/withdraw"),
    ("POST", "/v1/assignments/{assignment_id}/ready"),
    ("POST", "/v1/assignments/{assignment_id}/ack"),
    RECEIPT_REQUEST,
}


def write_private_json(path: Path, value: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_path(path.parent, directory=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".writing-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, separators=(",", ":"), sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True)
class PairedSchedule(FixedSchedule):
    """Croc negotiates its own direct path between connected job members."""

    plars: PlarsConfig | None = None

    def direct_link(self, source: str, target: str) -> str | None:
        return "direct" if source != target and "direct" in self.link_slots else None

    def relay_link(self, source: str, target: str) -> str | None:
        return "relay" if source != target and "relay" in self.relay_links else None

    def route_budget(self, source, target, link, profile):
        if self.plars is None:
            return profile
        _, resources = self.plars.path_resolver(source, target, link)
        rate = min([profile.min_goodput_bps, *(self.plars.bottlenecks[name] for name in resources)])
        return replace(profile, min_goodput_bps=rate)

    def job_sources(self, registry, job_id, origin, target, batch_id):
        peers = registry.rows(
            "SELECT target_device_id FROM offers WHERE job_id = ? AND target_device_id <> ? "
            "AND state IN ('ACCEPTED','VERIFIED') AND allow_forward = 1 ORDER BY target_device_id",
            (job_id, target),
        )
        return origin, *(peer["target_device_id"] for peer in peers)


class EmbeddedRuntime(ControllerRuntime):
    def __init__(self, root, pairing, display_name, profiles):
        note = None
        try:
            configured = load_embedded_plars(root / PLARS_PROFILE, profiles, pairing.identity.device_id)
            if configured is None:
                configured = default_embedded_plars(root, profiles)
            if configured is not None:
                # The loader keeps the log inside the data directory; create its folder once.
                configured[2].decision_log.parent.mkdir(parents=True, exist_ok=True)
        except ValueError as error:
            # Our own and tomllib's messages name fields and positions, never values or paths.
            LOGGER.warning("Embedded PLARS profile ignored (%s: %s); using the fixed schedule",
                           type(error).__name__, error)
            configured, note = None, "PLARS_CONFIG_INVALID"
        except OSError as error:
            LOGGER.warning("Embedded PLARS profile unreadable (%s); using the fixed schedule",
                           type(error).__name__)
            configured, note = None, "PLARS_CONFIG_UNREADABLE"
        max_sessions, slots, plars = configured or (4, {name: 4 for name in profiles}, None)
        schedule = PairedSchedule(routes={}, link_slots=slots, max_sessions=max_sessions,
                                  relay_links=frozenset(slots) - {"direct"},
                                  plars_mode=plars.mode if plars is not None else None, plars=plars)
        super().__init__(root / "embedded-controller.sqlite3", ControllerConfig(schedule, profiles, plars=plars))
        # A code, never a path or a configured value: why the schedule is fixed although a profile exists.
        self.scheduler_note = note
        self._roster_cleanup_failed = False
        self.root = root
        self.pairing = pairing
        self.display_name = display_name
        self.local_bearer = secrets.token_hex(32)
        # Windows requires reader handles to close before replacing or removing these files.
        # The same lock makes concurrent first reads mint only one cancel commitment.
        self._authority_lock = threading.Lock()

    def _node_pairs(self):
        return closing(open_database(self.root / NODE_DATABASE_NAME, "node"))

    @contextmanager
    def transaction(self, *, write=True):
        # A pair revocation and a request bearing that pair's token must not
        # interleave across the Node and controller SQLite databases.
        with self.pairing.pair_write_lock if write else nullcontext():
            with super().transaction(write=write) as registry:
                yield registry

    def active_pair_id(self, connection, source_id, target_id):
        pair = connection.execute(
            "SELECT pair_id FROM pairs WHERE opener_device_id = ? AND claimant_device_id = ? AND state = 'ACTIVE'",
            (source_id, target_id),
        ).fetchone()
        return pair[0] if pair else None

    def sync_pairs(self, registry: Registry) -> None:
        own = self.pairing.identity.device_id
        registry.db.execute(
            "INSERT INTO devices(device_id, display_name, token_sha256, enrolled_at_ms) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET display_name = excluded.display_name, "
            "token_sha256 = excluded.token_sha256",
            (own, self.display_name(), bytes.fromhex(secret_digest(self.local_bearer)), registry.now_ms),
        )
        with self._node_pairs() as node_db:
            with node_db:
                node_db.execute("BEGIN")
                pairs = list_pairs(node_db)
                digests = dict(node_db.execute("SELECT device_id, token_sha256 FROM pair_tokens"))
        active = {pair.device_id for pair in pairs if pair.state == "ACTIVE" and pair.device_id in digests}
        for row in registry.rows("SELECT pair_id, claimant_device_id, code_sha256 FROM pairs WHERE state = 'ACTIVE'"):
            device = row["claimant_device_id"]
            if device not in active or digests[device] != row["code_sha256"]:
                registry.revoke_pair(own, row["pair_id"])
        for pair in pairs:
            if pair.device_id not in active:
                continue
            registry.db.execute(
                "INSERT INTO devices(device_id, display_name, token_sha256, enrolled_at_ms) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(device_id) DO UPDATE SET display_name = excluded.display_name",
                (pair.device_id, pair.display_name, secrets.token_bytes(32), registry.now_ms),
            )
            if registry.row("SELECT 1 FROM pairs WHERE claimant_device_id = ? AND state = 'ACTIVE'", (pair.device_id,)):
                continue
            registry.db.execute(
                "INSERT INTO pairs(pair_id, opener_device_id, claimant_device_id, code_sha256, comparison_code, "
                "opener_confirmed_at_ms, claimant_confirmed_at_ms, created_at_ms, expires_at_ms, state) "
                "VALUES (?, ?, ?, ?, '000000', ?, ?, ?, ?, 'ACTIVE')",
                (str(uuid4()), own, pair.device_id, digests[pair.device_id], registry.now_ms, registry.now_ms,
                 registry.now_ms, registry.now_ms + 1),
            )

    def tick(self):
        with self.transaction() as registry:
            self.sync_pairs(registry)
            record_connections(registry)
            cleanup_failed = False
            for row in registry.rows("SELECT job_id FROM jobs WHERE state <> 'OPEN'"):
                try:
                    with self._authority_lock:
                        self.authority_path(row["job_id"]).unlink(missing_ok=True)
                except OSError as error:
                    # Cleanup is retried on the next tick; it must never block scheduling.
                    if not self._roster_cleanup_failed and not cleanup_failed:
                        LOGGER.warning("Roster cleanup failed (%s); retrying on the next tick",
                                       type(error).__name__)
                    cleanup_failed = True
            self._roster_cleanup_failed = cleanup_failed
        return super().tick()

    def job_status(self, registry, device_id, job_id):
        status = super().job_status(registry, device_id, job_id)
        if self.scheduler_note is not None:
            status["scheduler_note"] = self.scheduler_note
        member_ids = set()
        if status["view"] == "TARGET":
            authority = self.authority(registry, job_id)
            member_ids = {member.device_id for member in Roster.parse(authority["published"]).members}
        status["transfer_flow"] = transfer_flow(registry, status, device_id, member_ids)
        return status

    def reconcile(self, registry, device_id, job_id, boot_id, batch_ids, *, replay):
        before = {row["batch_id"] for row in registry.rows(
            "SELECT batch_id FROM inventory WHERE job_id = ? AND device_id = ?", (job_id, device_id),
        )}
        result = super().reconcile(registry, device_id, job_id, boot_id, batch_ids, replay=replay)
        if not replay:
            record_event(registry, job_id, device_id, "INVENTORY_RECONCILED")
            for removed in sorted(before - set(batch_ids)):
                record_event(registry, job_id, device_id, "BATCH_INVALIDATED", removed)
        return result

    def receipt(self, registry, device_id, job_id, payload):
        receipt = super().receipt(registry, device_id, job_id, payload)
        member = self._receipt_member(job_id, device_id)
        if member is not None:
            self._write_authority_json(self._receipt_member_path(job_id, device_id), member)
        return receipt

    def _receipt_member_path(self, job_id, device_id):
        return self.root / "embedded-receipts" / job_id / f"{device_id}.json"

    def _receipt_member(self, job_id, device_id):
        with self._authority_lock:
            try:
                return json.loads(self._receipt_member_path(job_id, device_id).read_text(encoding="utf-8"))
            except FileNotFoundError:
                try:
                    authority = json.loads(self.authority_path(job_id).read_text(encoding="utf-8"))
                except FileNotFoundError:
                    return None
        for member in Roster.parse(authority["published"]).members:
            if member.device_id == device_id:
                return {"token_sha256": member.token_sha256, "dial_public_key": member.dial_public_key}
        return None

    def _receipt_replay_device(self, registry, job_id, token, keys):
        if len(keys) != 1 or not is_uuid4(keys[0]):
            return None
        digest = secret_digest(token)
        for row in registry.rows(
            "SELECT i.device_id FROM idempotency i JOIN receipts r "
            "ON r.job_id = i.job_id AND r.target_device_id = i.device_id "
            "WHERE i.job_id = ? AND i.method = 'POST' AND i.route = ? AND i.request_key = ?",
            (job_id, f"/v1/jobs/{job_id}/receipt", keys[0]),
        ):
            member = self._receipt_member(job_id, row["device_id"])
            if member is not None and secrets.compare_digest(member["token_sha256"], digest):
                return row["device_id"]
        return None

    @staticmethod
    def _recent_receipts(registry):
        return registry.db.execute(
            "SELECT job_id, target_device_id FROM receipts WHERE verified_at_ms >= ?",
            (registry.now_ms - HEARTBEAT_TIMEOUT_MS,),
        )

    def has_recent_receipts(self):
        if not self.database.is_file():
            return False
        with self.transaction(write=False) as registry:
            return self._recent_receipts(registry).fetchone() is not None

    def dial_keys(self):
        with self.transaction(write=False) as registry:
            keys = set()
            for row in registry.rows("SELECT job_id FROM jobs WHERE state = 'OPEN'"):
                authority = self.authority(registry, row["job_id"], create=False)
                if authority is None:
                    continue
                roster = Roster.parse(authority["published"])
                allowed = {target["target_device_id"] for target in registry.rows(
                    "SELECT target_device_id FROM offers WHERE job_id = ? "
                    "AND (state = 'ACCEPTED' OR (state = 'VERIFIED' AND allow_forward = 1))",
                    (row["job_id"],),
                )}
                keys.update(member.dial_public_key for member in roster.members if member.device_id in allowed)
                keys.update(CredentialPackage.parse(data).member.dial_public_key
                            for device, data in authority["pending"].items() if device in allowed)
            # A recently verified peer may already have unpaired. Keep its path
            # available briefly for the receipt response, even after the job closes.
            for job_id, target_id in self._recent_receipts(registry):
                member = self._receipt_member(job_id, target_id)
                if member is not None:
                    keys.add(member["dial_public_key"])
            return keys

    def _pair(self, headers):
        token = bearer(headers)
        with self._node_pairs() as db:
            pair = pair_for_token(db, bytes.fromhex(secret_digest(token)))
            if pair is None:
                raise RegistryError(401)
            return pair

    def identify(self, registry, headers, scope, request_keys, method, path, resource_id, resource):
        token = bearer(headers)
        own = self.pairing.identity.device_id
        if secrets.compare_digest(self.local_bearer, token) and not scope:
            if method != "GET":
                self.sync_pairs(registry)
            return own, None

        route = method, path
        if not scope:
            pair = self._pair(headers)
            if route not in PAIR_REQUESTS:
                raise RegistryError(404)
            return pair.device_id, None

        if len(scope) != 1 or not is_uuid4(job_id := scope[0]):
            raise RegistryError(401)
        if resource in ("offer", "assignment"):
            table = "offers" if resource == "offer" else "assignments"
            row = registry.row(f"SELECT job_id FROM {table} WHERE {resource}_id = ?", (resource_id,))
            if row is None or row["job_id"] != job_id:
                raise RegistryError(404)
        elif resource_id is not None and resource_id != job_id:
            raise RegistryError(404)
        if route == RECEIPT_REQUEST:
            # The router still verifies the payload digest before replaying the
            # committed result. This does not grant any other job operation.
            device = self._receipt_replay_device(registry, job_id, token, request_keys)
            if device is not None:
                return device, job_id
        device, offer = self.job_principal(registry, job_id, token)
        if route not in JOB_REQUESTS and (offer["state"] != "ACCEPTED" or route not in RX_REQUESTS):
            raise RegistryError(404)
        return device, job_id

    def job_principal(self, registry, job_id, token):
        authority = self.authority(registry, job_id)
        digest = secret_digest(token)
        for member in Roster.parse(authority["published"]).members:
            if member.device_id != self.pairing.identity.device_id and secrets.compare_digest(member.token_sha256, digest):
                offer = registry.row(
                    "SELECT o.*, j.state AS job_state FROM offers o JOIN jobs j USING(job_id) "
                    "WHERE o.job_id = ? AND o.target_device_id = ?", (job_id, member.device_id),
                )
                if offer["job_state"] == "OPEN" and (offer["state"] == "ACCEPTED"
                                                     or offer["state"] == "VERIFIED" and offer["allow_forward"]):
                    return member.device_id, offer
                raise RegistryError(404)
        raise RegistryError(401)

    def authority_path(self, job_id):
        return self.root / "embedded-rosters" / f"{job_id}.json"

    def _write_authority_json(self, path, value):
        with self._authority_lock:
            write_private_json(path, value)

    def authority(self, registry, job_id, *, create=True):
        if not is_uuid4(job_id):
            raise RegistryError(404)
        job = registry.row("SELECT state, manifest_sha256 FROM jobs WHERE job_id = ?", (job_id,))
        if job is None or job["state"] != "OPEN":
            raise RegistryError(404)
        path = self.authority_path(job_id)
        with self._authority_lock:
            if not create and not path.is_file():
                return None
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                if not create:
                    return None
            # The source's cancel commitment covers the whole job (ADR 0004 §5), so it is
            # minted and stored once, on first use, and every later read returns the same one.
            own = self.pairing.identity
            source_token, cancel_secret = secrets.token_hex(32), secrets.token_hex(32)
            source = Member(own.device_id, own.listen_public, own.dial_public, own.derp_home_region,
                            secret_digest(source_token))
            roster = Roster(job_id, job["manifest_sha256"].hex(), secret_digest(cancel_secret),
                            own.device_id, 1, (source,))
            authority = dict(source_token=source_token, cancel_secret=cancel_secret, published=roster.to_dict(),
                             keys={}, pending={})
            write_private_json(path, authority)
            return authority

    def get_package(self, registry, job_id, headers):
        pair = self._pair(headers)
        offer = registry.row(
            "SELECT o.state FROM offers o JOIN jobs j USING(job_id) WHERE o.job_id = ? "
            "AND o.target_device_id = ? AND j.state = 'OPEN'", (job_id, pair.device_id),
        )
        if offer is None or offer["state"] != "ACCEPTED":
            raise RegistryError(404)
        authority = self.authority(registry, job_id)
        if pair.device_id in authority["keys"]:
            raise RegistryError(409)
        if pair.device_id not in authority["pending"]:
            token, key = secrets.token_hex(32), secrets.token_hex(32)
            member = Member(pair.device_id, pair.listen_public_key, pair.dial_public_key,
                            pair.derp_home_region, secret_digest(token))
            package = CredentialPackage(token, key, Roster.parse(authority["published"]), member)
            authority["pending"][pair.device_id] = package.to_dict()
            self._write_authority_json(self.authority_path(job_id), authority)
        return authority["pending"][pair.device_id]

    def acknowledge_package(self, registry, job_id, headers):
        token = bearer(headers)
        authority = self.authority(registry, job_id)
        roster = Roster.parse(authority["published"])
        digest = secret_digest(token)
        if any(member.device_id in authority["keys"] and secrets.compare_digest(member.token_sha256, digest)
               for member in roster.members):
            self.job_principal(registry, job_id, token)
            return roster.tagged(authority["keys"])
        for device, data in authority["pending"].items():
            if not secrets.compare_digest(data["token"], token):
                continue
            allowed = registry.row(
                "SELECT 1 FROM offers o JOIN jobs j USING(job_id) WHERE o.job_id = ? "
                "AND o.target_device_id = ? AND o.state = 'ACCEPTED' AND j.state = 'OPEN'", (job_id, device),
            )
            if allowed is None:
                raise RegistryError(404)
            package = CredentialPackage.parse(data)
            roster = roster.add(package.member)
            authority["keys"][device] = package.roster_key
            authority["published"] = roster.to_dict()
            del authority["pending"][device]
            self._write_authority_json(self.authority_path(job_id), authority)
            return roster.tagged(authority["keys"])
        raise RegistryError(401)

    def app(self):
        app = create_control_app(self, active_pair_id=self.active_pair_id, identify_request=self.identify)

        async def roster_request(request: Request, job_id: str, operation):
            def work():
                try:
                    with self.transaction() as registry:
                        if not is_uuid4(job_id):
                            raise RegistryError(404)
                        return Reply(200, operation(registry, job_id, request.headers.getlist("authorization")))
                except RegistryError as exc:
                    return error(exc.status, exc.message)
            return respond(await run_in_threadpool(work))

        @app.post("/v1/jobs/{job_id}/credentials")
        async def credentials(request: Request, job_id: str):
            return await roster_request(request, job_id, self.get_package)

        @app.post("/v1/jobs/{job_id}/roster")
        async def roster(request: Request, job_id: str):
            return await roster_request(request, job_id, self.acknowledge_package)

        return app


def bearer(headers):
    if len(headers) == 1:
        prefix, _, token = headers[0].partition(" ")
        if prefix == "Bearer" and digest_of(token):
            return token
    raise RegistryError(401)


def profiles_for(budgets):
    return {name: LeaseProfile(budget.min_goodput_bps, budget.setup_ms, budget.verify_commit_ms,
                               budget.margin_ms, budget.adapter_timeout_ms, budget.adapter_timeout_ms)
            for name, budget in budgets.items()}
