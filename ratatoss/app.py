"""Loopback HTTP surface for the Node: static UI, read-only state and guarded actions."""

import asyncio
import errno
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import sqlite3
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import unquote

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .cache_cleanup import cache_retention_days, close_grace_ms, scan_cache
from .settings import DEFAULT_NODE_PORT, LOOPBACK
from .store import StoreError

LOGGER = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
SESSION_COOKIE = "ratatoss_session"
CSRF_HEADER = "x-ratatoss-csrf"
MAX_SESSIONS = 32
MAX_BODY_BYTES = 64 * 1024
ASSETS = {
    "/theme.css": ("theme.css", "text/css; charset=utf-8"),
    "/elements.css": ("elements.css", "text/css; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/transfer-ui.css": ("transfer-ui.css", "text/css; charset=utf-8"),
    "/transfer-ui.js": ("transfer-ui.js", "text/javascript; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/transfer-flow.js": ("transfer-flow.js", "text/javascript; charset=utf-8"),
    "/transfer-flow.css": ("transfer-flow.css", "text/css; charset=utf-8"),
    "/theme-init.js": ("theme-init.js", "text/javascript; charset=utf-8"),
    "/ratatoss-logo.webp": ("ratatoss-logo.webp", "image/webp"),
    "/ratatoss-favicon.png": ("ratatoss-favicon.png", "image/png"),
}
CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "img-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def _error(status: int, code: str, message: str = "") -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


class LocalSessions:
    """Bind a CSRF token to an HttpOnly cookie that only this Node process issued."""

    def __init__(self):
        self._key = secrets.token_bytes(32)
        self._sessions: OrderedDict[str, None] = OrderedDict()

    def issue(self) -> tuple[str, str]:
        session = secrets.token_urlsafe(32)
        self._sessions[session] = None
        while len(self._sessions) > MAX_SESSIONS:
            self._sessions.popitem(last=False)
        return session, self.token(session)

    def token(self, session: str) -> str:
        return hmac.new(self._key, session.encode("ascii"), hashlib.sha256).hexdigest()

    def valid(self, session: str | None, token: str | None) -> bool:
        if not session or not token or session not in self._sessions:
            return False
        return hmac.compare_digest(self.token(session), token)


def create_app(port: int = DEFAULT_NODE_PORT, agent=None, identity=None, pairing=None) -> FastAPI:
    paired = getattr(agent, "mode", None) == "paired"
    authority = f"{LOOPBACK}:{port}"
    authorities = {authority, LOOPBACK} if port == 80 else {authority}
    loopback_origins = {f"http://{host}" for host in authorities}
    sessions = LocalSessions()
    cache_store = getattr(agent, "store", None)
    try:
        retention_days = cache_retention_days(os.environ.get("RATATOSS_CACHE_RETENTION_DAYS"))
    except ValueError:
        # A malformed value must not start deletion or block startup: automatic cleanup stays off.
        LOGGER.warning("Ignoring invalid RATATOSS_CACHE_RETENTION_DAYS; automatic cache cleanup is off")
        retention_days = None
        cache_config_error = "INVALID_RETENTION_DAYS"
    else:
        cache_config_error = None
    cache_grace_ms = close_grace_ms(os.environ.get("RATATOSS_CACHE_CLOSE_GRACE_SECONDS"))

    def cache_busy(job_id):
        # Read live under the job lock; a worker is listed until its process has really stopped.
        nodes = agent.agents() if paired else (agent,)
        return any(worker.job_id == job_id for node in nodes for worker in list(node.workers.values()))

    async def cache_scan(*, remove: bool = False):
        if cache_store is None:
            return 0, 0, 0
        return await run_in_threadpool(scan_cache, cache_store, retention_days, cache_busy,
                                       remove=remove, grace_ms=cache_grace_ms)

    async def maintain_cache(stopping):
        while not stopping.is_set():
            try:
                await cache_scan(remove=True)
            except (OSError, sqlite3.Error, StoreError):
                LOGGER.warning("Automatic cache cleanup could not complete")
            try:
                await asyncio.wait_for(stopping.wait(), timeout=3_600)
            except TimeoutError:
                pass

    @asynccontextmanager
    async def lifespan(_app):
        if agent is not None:
            await agent.start()
        stopping = asyncio.Event()
        maintenance = (asyncio.create_task(maintain_cache(stopping))
                       if cache_store is not None and retention_days is not None else None)
        try:
            yield
        finally:
            try:
                if maintenance is not None:
                    stopping.set()
                    await maintenance
            finally:
                if agent is not None:
                    await agent.stop()
                if pairing is not None:
                    await run_in_threadpool(pairing.close)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def protect_loopback(request: Request, call_next):
        origins = request.headers.getlist("origin")
        hosts = request.headers.getlist("host")
        if (request.client is None or request.client.host != LOOPBACK
                or len(hosts) != 1 or hosts[0] not in authorities):
            return PlainTextResponse("Forbidden", status_code=403)
        if origins and (len(origins) != 1 or origins[0] not in loopback_origins):
            return PlainTextResponse("Forbidden", status_code=403)
        if request.method not in ("GET", "HEAD"):
            # State changes need the exact loopback origin and the session's CSRF token.
            tokens = request.headers.getlist(CSRF_HEADER)
            if (len(origins) != 1 or len(tokens) != 1
                    or not sessions.valid(request.cookies.get(SESSION_COOKIE), tokens[0])):
                return PlainTextResponse("Forbidden", status_code=403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/")
    async def home():
        return FileResponse(STATIC / "index.html", media_type="text/html; charset=utf-8")

    for route, (name, media_type) in ASSETS.items():
        def asset(name=name, media_type=media_type):
            return FileResponse(STATIC / name, media_type=media_type)

        app.add_api_route(route, asset, methods=["GET"])

    @app.get("/api/health")
    async def health():
        if agent is None:
            return {"status": "ok", "mode": "starter", "transport_enabled": False}
        return {"status": "ok", "mode": "paired" if paired else "node", "transport_enabled": bool(agent.budgets)}

    @app.get("/api/identity")
    async def device_identity():
        # Available in starter mode too: the code is shown before any controller exists.
        if identity is None:
            return _error(503, "IDENTITY_UNAVAILABLE", "Node chưa nạp danh tính thiết bị.")
        return identity.public_view()

    @app.get("/api/session")
    async def session():
        session_id, token = sessions.issue()
        response = JSONResponse({"csrf_token": token})
        response.set_cookie(SESSION_COOKIE, session_id, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/api/state")
    async def state():
        if agent is None:
            return _error(503, "NODE_NOT_CONFIGURED", "Chưa cấu hình controller cho Node.")
        return await agent.snapshot()

    @app.get("/api/cache")
    async def cache_usage():
        if agent is None:
            return _error(503, "NODE_NOT_CONFIGURED", "Chưa cấu hình controller cho Node.")
        try:
            total, reclaimable, _ = await cache_scan()
        except (OSError, sqlite3.Error, StoreError):
            return _error(503, "CACHE_UNAVAILABLE", "Chưa đọc được bộ nhớ đệm của Node.")
        usage = {"total_bytes": total, "reclaimable_bytes": reclaimable, "retention_days": retention_days}
        if cache_config_error:
            usage["config_error"] = cache_config_error
        return usage

    @app.post("/api/cache/cleanup")
    async def cache_cleanup(request: Request):
        if agent is None:
            return _error(503, "NODE_NOT_CONFIGURED", "Chưa cấu hình controller cho Node.")
        if request.query_params:
            return _error(400, "INVALID_REQUEST", "Yêu cầu dọn bộ nhớ đệm không nhận tham số.")
        try:
            async for chunk in request.stream():
                if chunk:
                    return _error(400, "INVALID_REQUEST", "Yêu cầu dọn bộ nhớ đệm không nhận nội dung.")
        except ClientDisconnect:
            return _error(400, "INVALID_REQUEST", "Yêu cầu dọn bộ nhớ đệm bị ngắt.")
        try:
            _, _, removed = await cache_scan(remove=True)
        except (OSError, sqlite3.Error, StoreError):
            return _error(503, "CACHE_UNAVAILABLE", "Chưa dọn được bộ nhớ đệm của Node.")
        return {"freed_bytes": removed}

    async def body_of(request: Request, fields: dict[str, type], optional: dict[str, type] | None = None) -> dict:
        content_types = request.headers.getlist("content-type")
        if len(content_types) != 1 or content_types[0].split(";")[0].strip().lower() != "application/json":
            raise _BadRequest()
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            raise _BadRequest()
        try:
            body = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _BadRequest() from None
        allowed = fields | (optional or {})
        if not isinstance(body, dict) or not fields.keys() <= body.keys() <= allowed.keys() or not all(
            type(value) is allowed[name] for name, value in body.items()
        ):
            raise _BadRequest()
        return body

    def action(route: str, fields: dict[str, type] | None, handler, *, optional: dict[str, type] | None = None):
        async def endpoint(request: Request):
            if agent is None:
                return _error(503, "NODE_NOT_CONFIGURED", "Chưa cấu hình controller cho Node.")
            try:
                body = await body_of(request, fields, optional) if fields is not None else {}
                result = await handler(request.path_params, body)
            except _BadRequest:
                return _error(400, "INVALID_REQUEST")
            except AgentError as exc:
                return _error(exc.status, exc.code, exc.message)
            return JSONResponse(result)

        app.add_api_route(route, endpoint, methods=["POST"])

    from .agent import AgentError, is_uuid4, safe_file_name

    def uuid_param(params, name):
        if not is_uuid4(params[name]):
            raise _BadRequest()
        return params[name]

    async def enroll(_params, body):
        name = body["display_name"].strip()
        if not 1 <= len(name) <= 64:
            raise _BadRequest()
        return await agent.enroll(body["enrollment_code"].strip().lower(), name)

    async def create_job(_params, body):
        targets = body["target_device_ids"]
        path = Path(body["path"])
        if not targets or not all(is_uuid4(target) for target in targets) or not path.is_absolute():
            raise _BadRequest()
        return await agent.create_job(path, targets)

    @app.post("/api/jobs/upload")
    async def upload_job(request: Request):
        if agent is None:
            return _error(503, "NODE_NOT_CONFIGURED", "Chưa cấu hình controller cho Node.")
        if not paired and agent.credentials is None:
            return _error(409, "NOT_ENROLLED", "Ghi danh thiết bị trước.")
        try:
            names = request.headers.getlist("x-ratatoss-file-name")
            target_headers = request.headers.getlist("x-ratatoss-targets")
            lengths = request.headers.getlist("content-length")
            if (len(names) != 1 or len(target_headers) != 1 or len(lengths) != 1
                    or request.headers.getlist("content-type") != ["application/octet-stream"]
                    or not lengths[0].isascii() or not lengths[0].isdecimal()):
                raise _BadRequest()
            try:
                name = unquote(names[0], encoding="utf-8", errors="strict")
                targets = json.loads(target_headers[0])
                size = int(lengths[0])
            except ValueError:
                raise _BadRequest() from None
            if (name in ("", ".", "..") or any(char in name for char in ("/", "\\", "\x00"))
                    or not isinstance(targets, list) or not targets
                    or not all(is_uuid4(target) for target in targets)
                    or len(set(targets)) != len(targets)):
                raise _BadRequest()
            if size > agent.max_source_bytes:
                return _error(413, "SOURCE_TOO_LARGE", "Tệp vượt quá giới hạn dung lượng của Node.")

            if shutil.disk_usage(agent.store.jobs).free < size:
                return _error(507, "NO_SPACE", "Không đủ chỗ để nhập tệp.")
            with agent.store.stage_upload(safe_file_name(name), size) as upload:
                received = 0
                with upload.path.open("xb") as stream:
                    async for chunk in request.stream():
                        received += len(chunk)
                        if received > size:
                            raise _BadRequest()
                        stream.write(chunk)
                if received != size:
                    raise _BadRequest()
                creating = asyncio.create_task(agent.create_job(upload, targets))
                try:
                    return JSONResponse(await asyncio.shield(creating))
                except asyncio.CancelledError:
                    # Keep the temporary file available until the import thread closes it.
                    while not creating.done():
                        with suppress(asyncio.CancelledError):
                            await asyncio.wait({creating})
                    if not creating.cancelled():
                        creating.exception()
                    raise
        except (_BadRequest, ClientDisconnect):
            return _error(400, "INVALID_REQUEST")
        except AgentError as exc:
            return _error(exc.status, exc.code, exc.message)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                return _error(507, "NO_SPACE", "Không đủ chỗ để nhập tệp.")
            return _error(400, "SOURCE_NOT_AVAILABLE", "Không nhập được tệp nguồn.")

    async def decide_pair(params, body):
        if body["decision"] not in ("CONFIRM", "REJECT"):
            raise _BadRequest()
        return await agent.decide_pair(uuid_param(params, "pair_id"), body["decision"])

    async def decide_offer(params, body):
        if body["decision"] not in ("ACCEPT", "DECLINE"):
            raise _BadRequest()
        if body["decision"] == "DECLINE" and "advance_relay" in body:
            raise _BadRequest()
        return await agent.decide_offer(uuid_param(params, "offer_id"), body["decision"],
                                        body["allow_forward"], body.get("advance_relay", False))

    # Direct pairing between Nodes (ADR 0004 §3). Works in starter mode: no controller needed.
    from .pairing import PairingError

    def pairing_route(route: str, method: str, fields: dict[str, type] | None, handler):
        async def endpoint(request: Request):
            if pairing is None:
                return _error(503, "PAIRING_UNAVAILABLE",
                              "Bản cài này chưa có Croc hoặc ratatoss-link nên chưa ghép thiết bị được.")
            try:
                body = await body_of(request, fields) if fields is not None else {}
                result = await run_in_threadpool(handler, request.path_params, body)
            except _BadRequest:
                return _error(400, "INVALID_REQUEST")
            except PairingError as exc:
                return _error(exc.status, exc.code, exc.message)
            return JSONResponse(result)

        app.add_api_route(route, endpoint, methods=[method])

    def revoke_device(params, _body):
        if not is_uuid4(params["device_id"]):
            raise _BadRequest()
        return pairing.revoke(params["device_id"])

    pairing_route("/api/device-pairing", "GET", None, lambda _p, _b: pairing.state())
    pairing_route("/api/device-pairing/open", "POST", {"display_name": str},
                  lambda _p, body: pairing.open(body["display_name"]))
    pairing_route("/api/device-pairing/join", "POST", {"code": str, "display_name": str},
                  lambda _p, body: pairing.join(body["code"], body["display_name"]))
    pairing_route("/api/device-pairing/decision", "POST", {"session": str, "decision": str},
                  lambda _p, body: pairing.decide(body["session"], body["decision"]))
    pairing_route("/api/device-pairing/cancel", "POST", {"session": str},
                  lambda _p, body: pairing.cancel(body["session"]))
    pairing_route("/api/device-pairs/{device_id}/revoke", "POST", None, revoke_device)

    if paired:
        action("/api/device/name", {"display_name": str},
               lambda _p, body: agent.set_display_name(body["display_name"]))
    else:
        action("/api/enroll", {"enrollment_code": str, "display_name": str}, enroll)
        action("/api/pairs", None, lambda _p, _b: agent.open_pair())
        action("/api/pairs/claim", {"pair_code": str},
               lambda _p, body: agent.claim_pair(body["pair_code"].strip().lower()))
        action("/api/pairs/{pair_id}/decision", {"decision": str}, decide_pair)
    action("/api/jobs", {"path": str, "target_device_ids": list}, create_job)
    action("/api/jobs/{job_id}/cancel", None,
           lambda params, _b: agent.cancel_job(uuid_param(params, "job_id")))
    action("/api/jobs/{job_id}/retry-delivery", {"file_name": str},
           lambda params, body: agent.retry_delivery(uuid_param(params, "job_id"), body["file_name"]))
    action("/api/offers/{offer_id}/decision", {"decision": str, "allow_forward": bool}, decide_offer,
           optional={"advance_relay": bool})
    action("/api/offers/{offer_id}/relay", {"relay_profile": str},
           lambda params, body: agent.confirm_relay(uuid_param(params, "offer_id"), body["relay_profile"]))
    action("/api/offers/{offer_id}/withdraw", None,
           lambda params, _b: agent.withdraw_offer(uuid_param(params, "offer_id")))
    return app


class _BadRequest(Exception):
    pass
