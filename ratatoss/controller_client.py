"""HTTPS client the Node agent uses to call the controller's `/v1` API."""

import http.client
import json
import math
import ssl
import time
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

MAX_RESPONSE_BYTES = 16 * 1024**2
DEFAULT_TIMEOUT_S = 10.0
# Proposed, not measured: no server hint may park a job longer than 5 minutes.
MAX_RETRY_AFTER_S = 300


def parse_retry_after(value: str | None) -> int | None:
    """Seconds to wait from a Retry-After header, bounded to 0..MAX_RETRY_AFTER_S, or None.

    Accepts ASCII delta-seconds or an HTTP-date. Anything else (negative, signs, decimals,
    non-ASCII digits, garbage) is ignored so the caller falls back to its own jitter.
    """
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        digits = value.lstrip("0") or "0"
        return min(int(digits), MAX_RETRY_AFTER_S) if len(digits) <= 12 else MAX_RETRY_AFTER_S
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)  # RFC 9110: asctime dates are GMT.
    try:
        delay = when.timestamp() - time.time()
    except (OverflowError, OSError, ValueError):
        return None
    return max(0, min(math.ceil(delay), MAX_RETRY_AFTER_S))


class ControllerUnavailable(RuntimeError):
    """The controller could not be reached or returned an unreadable response."""

    code = "CONTROLLER_UNAVAILABLE"


class ControllerConnectionUnavailable(ControllerUnavailable):
    """The HTTP connection failed before a complete response arrived."""


class DerpUnavailable(ControllerUnavailable):
    """The pinned DERP region could not be reached during a control failure."""

    code = "DERP_UNREACHABLE"


class ControllerError(RuntimeError):
    """The controller answered with an HTTP error."""

    def __init__(self, status: int, code: str, message: str = "", retry_after: int | None = None):
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.status == 429 or self.status >= 500


@dataclass(frozen=True)
class Response:
    status: int
    body: object
    raw: bytes


def parse_controller_url(url: str, *, allow_http: bool = False) -> tuple[str, str, int]:
    """Return scheme, host and port from a base URL without credentials or a path."""
    parts = urlsplit(url)
    schemes = ("https", "http") if allow_http else ("https",)
    if parts.scheme not in schemes or not parts.hostname:
        raise ValueError("Controller URL must use HTTPS with a host name")
    if parts.username is not None or parts.password is not None:
        raise ValueError("Controller URL must not contain credentials")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("Controller URL must not contain a path, query or fragment")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise ValueError("Controller URL has an invalid port") from None
    return parts.scheme, parts.hostname, port


def tls_context(ca_file: Path | None) -> ssl.SSLContext:
    """Verify the chain and host name against a private CA or the system store."""
    context = ssl.create_default_context(cafile=str(ca_file) if ca_file is not None else None)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


class ControllerClient:
    """Blocking calls with bearer authentication and idempotency keys.

    `allow_http` exists for loopback tests. Production code passes an HTTPS URL.
    """

    def __init__(self, url: str, *, token: str | None = None, ca_file: Path | None = None,
                 timeout: float = DEFAULT_TIMEOUT_S, allow_http: bool = False,
                 context: ssl.SSLContext | None = None):
        self.scheme, self.host, self.port = parse_controller_url(url, allow_http=allow_http)
        self.token = token
        self.timeout = timeout
        self._context = None
        if self.scheme == "https":
            self._context = context or tls_context(ca_file)

    def with_token(self, token: str) -> "ControllerClient":
        clone = object.__new__(ControllerClient)
        clone.__dict__.update(self.__dict__, token=token)
        return clone

    def request(self, method: str, path: str, *, body: object = None, key: str | None = None,
                auth: bool = True, job_scope: str | None = None) -> Response:
        headers = {"Accept": "application/json"}
        if path == "/v1/devices/me/heartbeat":
            headers["X-Ratatoss-Batch-Sessions"] = "1"
        if job_scope is not None:
            headers["X-Ratatoss-Job"] = job_scope
        if auth:
            if not self.token:
                raise ControllerError(401, "UNAUTHENTICATED", "The Node is not enrolled")
            headers["Authorization"] = f"Bearer {self.token}"
        if key is not None:
            headers["Idempotency-Key"] = key
        payload = None
        if body is not None:
            payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.scheme == "https":
            connection = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout,
                                                     context=self._context)
        else:
            connection = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            retry_after = response.getheader("Retry-After")
        except (OSError, http.client.HTTPException) as exc:
            raise ControllerConnectionUnavailable(type(exc).__name__) from None
        finally:
            connection.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ControllerUnavailable("RESPONSE_TOO_LARGE")
        try:
            parsed = json.loads(raw) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ControllerUnavailable("INVALID_JSON") from None
        if 200 <= response.status < 300:
            return Response(response.status, parsed, raw)
        error = parsed.get("error") if isinstance(parsed, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        raise ControllerError(
            response.status, code if isinstance(code, str) else "HTTP_ERROR",
            message if isinstance(message, str) else "",
            parse_retry_after(retry_after),
        )

    def get(self, path: str) -> object:
        return self.request("GET", path).body

    def post(self, path: str, body: object = None, *, key: str | None = None) -> object:
        return self.request("POST", path, body=body, key=key).body
