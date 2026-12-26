"""HTTP routes for job, consent, and lease operations under /v1."""

import asyncio
import logging
import re
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, FastAPI, Request
from starlette.concurrency import run_in_threadpool

from . import connections, idempotency, leases
from .api import respond
from .common import IDEMPOTENCY_CONFLICT, Reply, decode_body, error, payload_sha256
from .registry import SQLITE_MAX_INTEGER, Registry, RegistryError, is_uuid4, validate_job
from .runtime import ControllerRuntime
from .schedule import confirm_relay, decide_offer

FAIL_CODES = ("NO_SLOT", "NO_SPACE", "TRANSPORT_TIMEOUT", "CORRUPT", "DIRECT_PATH_UNAVAILABLE")

Identify = Callable[[sqlite3.Connection, list[str]], str | None]
IdentifyRequest = Callable[
    [Registry, list[str], list[str], list[str], str, str, str | None, str | None], tuple[str, str | None]
]
ActivePairId = Callable[[sqlite3.Connection, str, str], str | None]
Operation = Callable[[Registry, str, dict | None, bool], dict]
DIGEST = re.compile(r"[0-9a-f]{64}")
UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
LOGGER = logging.getLogger(__name__)

async def _payload(request: Request, *, expected: bool, limit: int) -> dict | None:
    content_types = request.headers.getlist("content-type")
    if expected and (
        len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != "application/json"
    ):
        raise RegistryError(400)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > (limit if expected else 0):
            raise RegistryError(400)
        raw.extend(chunk)
    if not expected:
        return None
    try:
        return decode_body(bytes(raw))
    except (ValueError, RecursionError) as exc:
        raise RegistryError(400) from exc


def _keys(body: dict, *fields: str) -> None:
    if body.keys() != set(fields):
        raise RegistryError(400)


def _count(value: object) -> int:
    if type(value) is not int or not 0 <= value <= SQLITE_MAX_INTEGER:
        raise RegistryError(400)
    return value


def _unique_list(value: object, valid: Callable[[object], bool]) -> list:
    if not isinstance(value, list) or not all(valid(item) for item in value) or len(set(value)) != len(value):
        raise RegistryError(400)
    return value


def _uuid(value: object) -> str:
    if not is_uuid4(value):
        raise RegistryError(400)
    return value


def _digest(value: object) -> str:
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise RegistryError(400)
    return value


def _route_measurement(value: object) -> leases.RouteMeasurement:
    if not isinstance(value, dict):
        raise RegistryError(400)
    required = {"kind", "elapsed_ns", "measured_at"}
    if value.keys() not in (required, required | {"setup_ms"}):
        raise RegistryError(400)
    setup_ms = _count(value["setup_ms"]) if "setup_ms" in value else None
    if setup_ms is not None and not 0 < setup_ms < 2**31:
        raise RegistryError(400)
    kind, elapsed_ns, stamp = value["kind"], _count(value["elapsed_ns"]), value["measured_at"]
    if (kind not in ("lan", "wan", "relay") or not elapsed_ns
            or not isinstance(stamp, str) or not UTC_TIMESTAMP.fullmatch(stamp)):
        raise RegistryError(400)
    try:
        elapsed = datetime.fromisoformat(stamp) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    except ValueError as exc:
        raise RegistryError(400) from exc
    if elapsed.days < 0:
        raise RegistryError(400)
    return leases.RouteMeasurement(kind, elapsed_ns, elapsed // timedelta(milliseconds=1), setup_ms)


def create_control_app(runtime: ControllerRuntime, *, identify: Identify | None = None,
                       active_pair_id: ActivePairId, tick_seconds: float = 1,
                       identify_request: IdentifyRequest | None = None) -> FastAPI:
    """Start one controller runtime and drive periodic assignment maintenance."""
    if tick_seconds <= 0:
        raise ValueError("Scheduler interval must be positive")

    @asynccontextmanager
    async def lifespan(_app):
        await run_in_threadpool(runtime.startup)
        stopped = asyncio.Event()

        async def schedule():
            while True:
                try:
                    await asyncio.wait_for(stopped.wait(), timeout=tick_seconds)
                except TimeoutError:
                    try:
                        await run_in_threadpool(runtime.tick)
                    except sqlite3.OperationalError:
                        LOGGER.warning("Controller scheduler could not update SQLite. Retrying on the next tick.")
                    except Exception as error:
                        LOGGER.warning("Controller scheduler tick failed (%s). Retrying on the next tick.",
                                       type(error).__name__)
                else:
                    return

        task = asyncio.create_task(schedule())
        try:
            yield
        finally:
            stopped.set()
            await task

    app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)
    app.include_router(create_control_router(runtime, identify=identify, active_pair_id=active_pair_id,
                                             identify_request=identify_request))
    return app


def create_control_router(runtime: ControllerRuntime, *, identify: Identify | None = None,
                          active_pair_id: ActivePairId,
                          identify_request: IdentifyRequest | None = None) -> APIRouter:
    """Build the control routes. The mounted app supplies identity lookup."""
    if (identify is None) == (identify_request is None):
        raise ValueError("Provide exactly one controller identity lookup")
    router = APIRouter(prefix="/v1")

    async def run(request: Request, operation: Operation, *, resource_id: str | None = None,
                  json_body: bool = False, durable: bool = False, recheck_on_replay: bool = False,
                  status: int = 200, resource: str | None = None, refresh: bool = False):
        headers = request.headers.getlist("authorization")
        keys = request.headers.getlist("idempotency-key")
        method, route = request.method, request.url.path
        payload, parse_error = None, None
        if method != "GET":
            try:
                payload = await _payload(request, expected=json_body, limit=runtime.config.max_manifest_bytes)
            except RegistryError as exc:
                parse_error = exc

        def work() -> Reply:
            # Identify under the same lock used to authorize and record mutations.
            with runtime.transaction(write=method != "GET" or refresh) as registry:
                try:
                    if identify_request is None:
                        device_id = identify(registry.db, headers)
                    else:
                        device_id, request.state.control_job_id = identify_request(
                            registry, headers, request.headers.getlist("x-ratatoss-job"), keys,
                            method, request.scope["route"].path, resource_id, resource,
                        )
                    if device_id is None:
                        raise RegistryError(401)
                    if resource_id is not None and not is_uuid4(resource_id):
                        raise RegistryError(404)
                    if parse_error is not None:
                        raise parse_error
                    if durable and (len(keys) != 1 or not is_uuid4(keys[0])):
                        raise RegistryError(400)

                    scope = None
                    previous = None
                    if durable:
                        scope = idempotency.Scope(device_id, method, route, keys[0])
                        try:
                            digest = payload_sha256(payload)
                        except (ValueError, RecursionError) as exc:
                            raise RegistryError(400) from exc
                        previous = idempotency.find(registry.db, scope, digest)
                    if previous is not None and not recheck_on_replay:
                        return Reply(previous.status, previous.result)
                    result = operation(registry, device_id, payload, previous is not None)
                    if scope is not None and previous is None:
                        if resource == "offer":
                            linked_row = registry.row("SELECT job_id FROM offers WHERE offer_id = ?", (resource_id,))
                        elif resource == "assignment":
                            linked_row = registry.row("SELECT job_id FROM assignments WHERE assignment_id = ?",
                                                 (resource_id,))
                        else:
                            linked_row = result
                        job_id = linked_row["job_id"] if "job_id" in linked_row.keys() else None
                        safe_result = {field: value for field, value in result.items() if field != "croc_code"}
                        idempotency.record(
                            registry.db, scope, digest, status=status, result=safe_result, job_id=job_id,
                            pair_id=result.get("pair_id"), now_ms=registry.now_ms,
                        )
                    return Reply(status, result)
                except idempotency.KeyReuseConflict:
                    return error(409, IDEMPOTENCY_CONFLICT)
                except RegistryError as exc:
                    return error(exc.status, exc.message)

        return respond(await run_in_threadpool(work))

    @router.delete("/pairs/{pair_id}")
    async def revoke_pair(pair_id: str, request: Request):
        return await run(request, lambda r, d, _, _replay: r.revoke_pair(d, pair_id),
                         resource_id=pair_id, durable=True)

    @router.post("/jobs")
    async def create_job(request: Request):
        def apply(registry, device_id, body, _replay):
            manifest, targets, job_id = validate_job(body, max_targets=runtime.config.max_targets)
            return registry.create_job(device_id, manifest, targets, active_pair_id, job_id)
        return await run(request, apply, json_body=True, durable=True, status=201)

    @router.get("/offers")
    async def list_offers(request: Request):
        return await run(request, lambda r, d, _, _replay: r.list_offers(d))

    @router.get("/offers/{offer_id}")
    async def get_offer(offer_id: str, request: Request):
        return await run(request, lambda r, d, _, _replay: r.get_offer(d, offer_id),
                         resource_id=offer_id, resource="offer")

    @router.post("/offers/{offer_id}/decision")
    async def offer_decision(offer_id: str, request: Request):
        def apply(registry, device_id, body, _replay):
            return decide_offer(registry, runtime.config.schedule, runtime.config.lease_profiles,
                                device_id, offer_id, body)
        return await run(request, apply, resource_id=offer_id, json_body=True, durable=True, resource="offer")

    @router.post("/offers/{offer_id}/withdraw")
    async def withdraw_offer(offer_id: str, request: Request):
        return await run(request, lambda r, d, _, _replay: r.withdraw_offer(d, offer_id),
                         resource_id=offer_id, durable=True, resource="offer")

    @router.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, request: Request):
        return await run(request, lambda r, d, _, _replay: r.cancel_job(d, job_id),
                         resource_id=job_id, durable=True)

    @router.get("/jobs/{job_id}/status")
    async def job_status(job_id: str, request: Request):
        return await run(request, lambda r, d, _, _replay: runtime.job_status(r, d, job_id),
                         resource_id=job_id)

    @router.post("/offers/{offer_id}/relay-consent")
    async def relay_consent(offer_id: str, request: Request):
        def apply(registry, device_id, body, _replay):
            _keys(body, "relay_profile")
            return confirm_relay(registry, runtime.config.schedule, runtime.config.lease_profiles,
                                 device_id, offer_id, body["relay_profile"])
        return await run(request, apply, resource_id=offer_id, json_body=True, durable=True, resource="offer")

    @router.post("/devices/me/heartbeat")
    async def heartbeat(request: Request):
        def apply(registry, device_id, body, _replay):
            _keys(body, "boot_id", "free_rx_slots", "free_tx_slots", "active_assignment_ids")
            return connections.heartbeat(
                registry, device_id, _uuid(body["boot_id"]), _count(body["free_rx_slots"]),
                _count(body["free_tx_slots"]), _unique_list(body["active_assignment_ids"], is_uuid4),
                batch_sessions=request.headers.get("x-ratatoss-batch-sessions") == "1",
            )
        return await run(request, apply, json_body=True)

    @router.post("/jobs/{job_id}/reconcile")
    async def reconcile(job_id: str, request: Request):
        def apply(registry, device_id, body, replay):
            _keys(body, "boot_id", "verified_batch_ids")
            return runtime.reconcile(
                registry, device_id, job_id, _uuid(body["boot_id"]),
                _unique_list(body["verified_batch_ids"],
                             lambda value: type(value) is int and 0 <= value <= SQLITE_MAX_INTEGER),
                replay=replay,
            )
        return await run(request, apply, resource_id=job_id, json_body=True, durable=True,
                         recheck_on_replay=True)

    @router.get("/devices/me/assignments")
    async def list_assignments(request: Request):
        def apply(registry, device_id, _body, _replay):
            snapshot = leases.list_assignments(registry, device_id, runtime.codes,
                                               job_id=getattr(request.state, "control_job_id", None))
            # Hide relay leases the target never confirmed, e.g. from an older scheduler.
            snapshot["assignments"] = [item for item in snapshot["assignments"]
                                       if runtime.relay_authorized(registry, item)]
            return snapshot
        return await run(request, apply, refresh=True)

    @router.post("/assignments/{assignment_id}/ready")
    async def ready(assignment_id: str, request: Request):
        def apply(registry, device_id, _body, replay):
            assignment = registry.row(
                "SELECT job_id, target_device_id, relay_profile FROM assignments "
                "WHERE assignment_id = ? AND target_device_id = ?", (assignment_id, device_id),
            )
            if assignment is not None and not runtime.relay_authorized(registry, assignment):
                raise RegistryError(409, "The target has not confirmed this relay.")
            result = leases.ready(registry, device_id, assignment_id, runtime.codes,
                                  runtime.config.lease_profiles, replay=replay)
            result["accepts_measurement"] = True
            result["accepts_setup_measurement"] = True
            return result

        return await run(
            request, apply,
            resource_id=assignment_id, durable=True, recheck_on_replay=True, resource="assignment",
        )

    @router.post("/assignments/{assignment_id}/ack")
    async def ack(assignment_id: str, request: Request):
        def apply(registry, device_id, body, _replay):
            if body.keys() not in ({"batch_sha256"}, {"batch_sha256", "measurement"}):
                raise RegistryError(400)
            measurement = _route_measurement(body["measurement"]) if "measurement" in body else None
            return leases.ack(registry, device_id, assignment_id, _digest(body["batch_sha256"]),
                              measurement=measurement, relay_links=runtime.config.schedule.relay_links)
        return await run(request, apply, resource_id=assignment_id, json_body=True, durable=True,
                         recheck_on_replay=True, resource="assignment")

    @router.post("/assignments/{assignment_id}/fail")
    async def fail(assignment_id: str, request: Request):
        def apply(registry, device_id, body, _replay):
            _keys(body, "code")
            if body["code"] not in FAIL_CODES:
                raise RegistryError(400)
            return leases.fail(registry, device_id, assignment_id, body["code"])
        return await run(request, apply, resource_id=assignment_id, json_body=True, durable=True,
                         resource="assignment")

    @router.post("/jobs/{job_id}/receipt")
    async def receipt(job_id: str, request: Request):
        def apply(registry, device_id, body, _replay):
            _keys(body, "manifest_sha256", "file_sha256", "size")
            _digest(body["manifest_sha256"])
            _digest(body["file_sha256"])
            _count(body["size"])
            return runtime.receipt(registry, device_id, job_id, body)
        return await run(request, apply, resource_id=job_id, json_body=True, durable=True)

    return router
