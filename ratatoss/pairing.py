"""Pair two Nodes directly with a one-time code (ADR 0004 §3).

The opening Node shows a one-time code for 10 minutes. Both Nodes trade
pairing cards through Croc's PAKE rendezvous: the joiner receives the opener's
card with the code, then sends its own card back under a second code derived
from the random pairing secret in the opener's card, so the user types only
one code. Croc authenticates both ends with the code; one failed PAKE ends the
session and the next session gets a new code.

Both screens then show the other device's name and identity code and the same
six-digit comparison string. The decisions travel over the Tailcat tunnel of
the ratatoss-link sidecar: the joiner dials the opener's pinned listen key and
every message carries an HMAC under the pairing secret. The pair becomes ACTIVE
on a Node only once both people confirmed within the TTL. The secret, the codes
and the cards never reach the UI, logs or metrics.
"""

import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .database import NODE_DATABASE_NAME, open_database
from .identity import DeviceIdentity, identity_code_for
from .link import LinkError
from .pair_credentials import PairCredentials, PendingRevocation
from .pair_store import (
    PairStoreError, PeerCard, _validate, activate_pair, get_pair, list_pairs, pair_for_token, revoke_pair,
)
from .transport import COMMON_FLAGS, CROC_VERSION, WINDOWS_X64_SHA256, child_environment, sha256_file

PAIRING_TTL_MS = 10 * 60 * 1000
# Tunnel port of the pairing endpoint on the opener's ratatoss-link listener.
PAIRING_PORT = 7100
DEFAULT_RELAY = "1.getcroc.com:9009"
CARD_FORMAT = 1
CARD_NAME = "card.json"
MAX_CARD_BYTES = 4096
CODE_LENGTH = 12
POLL_INTERVAL_S = 1.0
RETURN_RETRY_S = 1.0
# The return card follows the first one within seconds; do not hold Croc for the whole TTL.
RETURN_TIMEOUT_S = 60.0
PEER_REQUEST_TIMEOUT_S = 10.0
# Unpair notices that did not reach the other device are sent again this often.
REVOCATION_RETRY_S = 60.0
_TOKEN = re.compile(r"[0-9a-f]{64}")
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CODE_ALIASES = str.maketrans({"O": "0", "I": "1", "L": "1"})
_DECISIONS = ("PENDING", "CONFIRM", "REJECT")
# What the opener reports back: its own pending decision, or the session's outcome.
# ACTIVE means the opener has stored the pair.
_OPENER_STATES = ("PENDING", "CONFIRM", "REJECT", "ACTIVE", "EXPIRED", "FAILED")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TERMINAL = frozenset({"ACTIVE", "REJECTED", "EXPIRED", "FAILED", "CANCELED"})

# User-facing messages. A wrong and an expired code get the same answer.
MESSAGES = {
    "PAIRING_CODE_FAILED": "Mã ghép không đúng, đã dùng hoặc đã hết hạn. Hãy tạo mã mới trên máy kia.",
    "PAIRING_INVALID_CODE": "Mã ghép gồm 12 ký tự chữ và số, ví dụ ABCD-EFGH-JKMN.",
    "PAIRING_BUSY": "Đang có một phiên ghép khác. Hãy hoàn tất hoặc hủy phiên đó trước.",
    "PAIRING_NOT_FOUND": "Không có phiên ghép nào đang chờ xác nhận.",
    "PAIRING_UNAVAILABLE": "Chưa ghép được lúc này: không mở được kênh điều khiển hoặc Croc. Kiểm tra mạng rồi thử lại.",
    "DERP_UNREACHABLE": "Không tới được máy chủ trung gian DERP. Kiểm tra kết nối rồi thử lại.",
    "SELF_PAIR": "Không thể ghép thiết bị với chính nó.",
    "ALREADY_PAIRED": "Hai thiết bị này đã được ghép.",
    "KEY_CONFLICT": "Khóa của thiết bị kia đã gắn với một thiết bị khác.",
    "INVALID_CARD": "Thiết bị kia gửi thông tin ghép không hợp lệ.",
    "NOT_FOUND": "Không có cặp ghép này.",
    "NOT_ACTIVE": "Cặp ghép này không còn hiệu lực.",
    "INVALID_NAME": "Tên thiết bị cần 1–64 ký tự in được.",
    "PAIRING_INVALID_DECISION": "Quyết định phải là xác nhận hoặc từ chối.",
    "PAIRING_PEER_FAILED": "Máy kia không lưu được cặp ghép. Hãy thử ghép lại.",
    "PAIRING_STORAGE_FAILED": "Không lưu được thông tin ghép. Kiểm tra thư mục dữ liệu rồi thử lại.",
}


class PairingError(Exception):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status
        self.message = MESSAGES.get(code, "")


# --- codes, secrets and cards --------------------------------------------------------------

def new_code() -> str:
    symbols = "".join(secrets.choice(_ALPHABET) for _ in range(CODE_LENGTH))
    return "-".join(symbols[i:i + 4] for i in range(0, CODE_LENGTH, 4))


def normalize_code(text: object) -> str:
    """Canonical ``XXXX-XXXX-XXXX``; tolerates case, spaces, dashes and O/I/L look-alikes."""
    if not isinstance(text, str):
        raise PairingError("PAIRING_INVALID_CODE", 400)
    symbols = re.sub(r"[\s-]", "", text).upper().translate(_CODE_ALIASES)
    if len(symbols) != CODE_LENGTH or any(char not in _ALPHABET for char in symbols):
        raise PairingError("PAIRING_INVALID_CODE", 400)
    return "-".join(symbols[i:i + 4] for i in range(0, CODE_LENGTH, 4))


def _mac(secret: bytes, *parts: str) -> str:
    return hmac.new(secret, "|".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()


def return_code(secret: bytes) -> str:
    """Code of the joiner's card, derived from the opener's secret; never shown to anyone."""
    digest = _mac(secret, "ratatoss-pair-return-v1")
    return f"{digest[:4]}-{digest[4:36]}"


def session_id(secret: bytes) -> str:
    return _mac(secret, "ratatoss-pair-session-v1")[:32]


def comparison_digits(secret: bytes, listen_a: str, listen_b: str) -> str:
    """The six digits both people compare, bound to the secret and both listen keys."""
    digest = hmac.new(secret, "|".join(("ratatoss-pair-verify-v1", *sorted((listen_a, listen_b)))).encode(),
                      hashlib.sha256).digest()
    value = int.from_bytes(digest[:8], "big") % 1_000_000
    return f"{value // 1000:03d} {value % 1000:03d}"


def display_name_of(value: object) -> str:
    try:
        return _validate(PeerCard(value, "nodekey:" + "1" * 64, "nodekey:" + "2" * 64, 1)).display_name
    except PairStoreError:
        raise PairingError("INVALID_NAME", 400) from None


def card_bytes(identity: DeviceIdentity, display_name: str, secret: bytes | None) -> bytes:
    card = {"format": CARD_FORMAT, "display_name": display_name, "listen_public_key": identity.listen_public,
            "dial_public_key": identity.dial_public, "derp_home_region": identity.derp_home_region}
    if secret is not None:
        card["pairing_secret"] = secret.hex()
    return json.dumps(card, separators=(",", ":")).encode("utf-8")


def parse_card(raw: bytes, *, with_secret: bool) -> tuple[PeerCard, bytes | None]:
    fields = {"format", "display_name", "listen_public_key", "dial_public_key", "derp_home_region"}
    if with_secret:
        fields.add("pairing_secret")
    try:
        if len(raw) > MAX_CARD_BYTES:
            raise ValueError
        card = json.loads(raw.decode("utf-8"))
        if not isinstance(card, dict) or card.keys() != fields or card["format"] != CARD_FORMAT:
            raise ValueError
        secret = None
        if with_secret:
            if not isinstance(card["pairing_secret"], str) or not re.fullmatch(r"[0-9a-f]{64}", card["pairing_secret"]):
                raise ValueError
            secret = bytes.fromhex(card["pairing_secret"])
        peer = _validate(PeerCard(card["display_name"], card["listen_public_key"], card["dial_public_key"],
                                  card["derp_home_region"]))
    except (ValueError, UnicodeDecodeError, PairStoreError, TypeError):
        raise PairingError("INVALID_CARD") from None
    return peer, secret


# --- card transport over Croc --------------------------------------------------------------

class CardChannel:
    """Moves one small card between two Nodes under a code. Raises PairingError."""

    def send(self, card: bytes, code: str, deadline: float, cancel: threading.Event) -> None:
        raise NotImplementedError

    def receive(self, code: str, deadline: float, cancel: threading.Event) -> bytes:
        raise NotImplementedError


class CrocCardChannel(CardChannel):
    """Croc ``send``/receive of one ``card.json`` through an explicit relay.

    The code goes in ``CROC_SECRET``, never on the command line, and Croc's
    output (which echoes the code) is discarded.
    """

    def __init__(self, executable: Path, relay: str = DEFAULT_RELAY, *, work_root: Path,
                 expected_sha256: str | None = None, extra_env: dict[str, str] | None = None):
        self.executable = Path(executable)
        self.relay = relay
        self.work_root = Path(work_root)
        self.expected_sha256 = expected_sha256
        self.extra_env = dict(extra_env or {})

    def verify(self) -> None:
        expected = WINDOWS_X64_SHA256 if os.name == "nt" else self.expected_sha256
        try:
            if expected is not None and sha256_file(self.executable) != expected:
                raise PairingError("PAIRING_UNAVAILABLE", 503)
            result = subprocess.run([str(self.executable), "--version"], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    creationflags=_NO_WINDOW, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            raise PairingError("PAIRING_UNAVAILABLE", 503) from None
        if result.returncode or result.stdout.decode("utf-8", "replace").strip() != f"croc version {CROC_VERSION}":
            raise PairingError("PAIRING_UNAVAILABLE", 503)

    def _run(self, argv: list[str], cwd: Path, code: str, deadline: float, cancel: threading.Event) -> int:
        private = cwd / ".croc"
        private.mkdir(mode=0o700, exist_ok=True)
        env = child_environment(private) | self.extra_env | {"CROC_SECRET": code}
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        try:
            while process.poll() is None:
                if cancel.is_set() or time.monotonic() >= deadline:
                    process.kill()
                    process.wait()
                    raise PairingError("PAIRING_CODE_FAILED")
                time.sleep(0.1)
            return process.returncode
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def _workdir(self) -> Path:
        self.work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="pair-", dir=self.work_root))

    def send(self, card: bytes, code: str, deadline: float, cancel: threading.Event) -> None:
        work = self._workdir()
        try:
            (work / CARD_NAME).write_bytes(card)
            argv = [str(self.executable), *COMMON_FLAGS, "--relay", self.relay,
                    "send", "--no-local", "--transport", "relay", CARD_NAME]
            if self._run(argv, work, code, deadline, cancel) != 0:
                raise PairingError("PAIRING_CODE_FAILED")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def receive(self, code: str, deadline: float, cancel: threading.Event) -> bytes:
        work = self._workdir()
        try:
            argv = [str(self.executable), *COMMON_FLAGS, "--relay", self.relay, "--yes"]
            if self._run(argv, work, code, deadline, cancel) != 0:
                raise PairingError("PAIRING_CODE_FAILED")
            received = [path for path in work.iterdir() if path.name != ".croc"]
            if [path.name for path in received] != [CARD_NAME] or not received[0].is_file() or (
                received[0].stat().st_size > MAX_CARD_BYTES
            ):
                raise PairingError("INVALID_CARD")
            return received[0].read_bytes()
        finally:
            shutil.rmtree(work, ignore_errors=True)


# --- sessions --------------------------------------------------------------------------------

@dataclass
class Session:
    role: str  # "opener" or "joiner"
    display_name: str
    expires_at_ms: int
    code: str | None = field(default=None, repr=False)
    secret: bytes | None = field(default=None, repr=False)
    status: str = "WAITING_PEER"
    # Public handle the UI sends back with a decision or cancel, so a late click from an
    # old tab never lands on a newer session with another peer and other digits.
    handle: str = field(default_factory=lambda: secrets.token_hex(8))
    error: str | None = None
    peer: PeerCard | None = None
    digits: str | None = None
    # Pair token this Node issues to the other device and the one it receives
    # (ADR 0004 §5). They travel only inside the HMAC-protected tunnel messages.
    issued_token: str = field(default_factory=lambda: secrets.token_hex(32), repr=False)
    peer_token: str | None = field(default=None, repr=False)
    local_decision: str = "PENDING"
    peer_decision: str = "PENDING"
    cancel: threading.Event = field(default_factory=threading.Event, repr=False)

    @property
    def sid(self) -> str | None:
        return None if self.secret is None else session_id(self.secret)

    def view(self) -> dict:
        view = {"id": self.handle, "role": self.role, "status": self.status, "expires_at_ms": self.expires_at_ms,
                "local_decision": self.local_decision, "peer_decision": self.peer_decision}
        if self.status == "WAITING_PEER" and self.role == "opener":
            view["code"] = self.code
        if self.error is not None:
            view["error"] = {"code": self.error, "message": MESSAGES.get(self.error, "")}
        if self.peer is not None and self.status not in ("FAILED",):
            view["peer"] = {"display_name": self.peer.display_name, "device_id": self.peer.device_id,
                            "identity_code": identity_code_for(self.peer.listen_public_key)}
            view["digits"] = self.digits
        return view


class LinkHost:
    """Starts the ratatoss-link sidecar on first use, after pinning the DERP region."""

    def __init__(self, executable: Path, data_dir: Path, identity: DeviceIdentity, *,
                 expected_sha256: str | None = None):
        self.executable = Path(executable)
        self.data_dir = Path(data_dir)
        self.identity = identity
        self.expected_sha256 = expected_sha256
        self._sidecar = None
        self._lock = threading.Lock()
        self._derp_retry_at = 0.0

    def get(self):
        from .link import LinkSidecar, ensure_derp_home_region

        with self._lock:
            if self._sidecar is not None and self._sidecar.process is not None \
                    and self._sidecar.process.poll() is None:
                return self._sidecar
            if time.monotonic() < self._derp_retry_at:
                raise PairingError("DERP_UNREACHABLE", 503)
            sidecar = None
            try:
                self.identity = ensure_derp_home_region(self.data_dir, self.identity, self.executable,
                                                        expected_sha256=self.expected_sha256)
                sidecar = LinkSidecar(self.executable, self.identity, self.data_dir,
                                      expected_sha256=self.expected_sha256)
                sidecar.start()
            except LinkError as exc:
                if str(exc) == "LINK_REGION_UNAVAILABLE" or (
                    sidecar is not None and str(exc) in ("LINK_START_FAILED", "LINK_START_TIMEOUT")
                    and sidecar.derp_unreachable(self.identity.derp_home_region)
                ):
                    self._derp_retry_at = time.monotonic() + 5
                    raise PairingError("DERP_UNREACHABLE", 503) from None
                raise PairingError("PAIRING_UNAVAILABLE", 503) from None
            except (OSError, TimeoutError):
                raise PairingError("PAIRING_UNAVAILABLE", 503) from None
            self._sidecar = sidecar
            return sidecar

    def stop(self) -> None:
        with self._lock:
            if self._sidecar is not None:
                self._sidecar.stop()
                self._sidecar = None


class PairingManager:
    """One pairing session at a time, plus the local pair list (ADR 0004 §3)."""

    def __init__(self, data_dir: Path, channel: CardChannel, link_host, *,
                 clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
                 on_change: Callable[[], None] | None = None):
        self.data_dir = Path(data_dir)
        self.channel = channel
        self.link_host = link_host
        self.clock_ms = clock_ms
        self.on_change = on_change
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._current: Session | None = None
        # Finished opener sessions keep answering the joiner's last poll until they expire.
        self._recent: dict[str, Session] = {}
        self._operation = threading.Lock()
        self.pair_write_lock = threading.Lock()
        self.credentials = PairCredentials(self.data_dir)
        self._retry_wake = threading.Event()
        self._configured_link = None
        # Snapshot and write of the allow-list happen together, so an older snapshot
        # can never overwrite a newer one (for example after an unpair).
        self._allow_lock = threading.RLock()
        self._job_service: tuple[int, int] | None = None
        self._job_dial_keys: frozenset[str] = frozenset()
        self._server = _PeerServer(self)
        self._closed = False

    # -- lifecycle --
    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._current is not None:
                self._current.cancel.set()
            self._changed.notify_all()
        self._retry_wake.set()
        self._server.close()
        self.link_host.stop()

    @property
    def identity(self) -> DeviceIdentity:
        return self.link_host.identity

    def _db(self):
        return open_database(self.data_dir / NODE_DATABASE_NAME, "node")

    def _link(self):
        """The running sidecar, configured for pairing. A restarted sidecar is configured again."""
        with self._allow_lock:
            link = self.link_host.get()
            if link is not self._configured_link:
                self._set_services(link)
                self._sync_allowed(link)
                self._configured_link = link
            return link

    def _set_services(self, link) -> None:
        services = {PAIRING_PORT: self._server.port}
        if self._job_service is not None:
            port, local_port = self._job_service
            services[port] = local_port
        link.set_services(services)

    def set_job_service(self, service: tuple[int, int] | None) -> None:
        with self._allow_lock:
            if service is None and self._configured_link is None:
                return
            self._job_service = service
            self._set_services(self._link())

    def set_job_dial_keys(self, keys: frozenset[str]) -> None:
        with self._allow_lock:
            if self._job_dial_keys != keys:
                previous = self._job_dial_keys
                self._job_dial_keys = keys
                try:
                    self._sync_allowed(self._link() if keys else None)
                except (PairingError, LinkError, OSError):
                    self._job_dial_keys = previous
                    raise

    def _sync_allowed(self, link=None) -> None:
        """Admit dial keys of ACTIVE pairs and of peers in an unexpired opener session here.

        A finished opener session stays reachable until it expires so the joiner can
        still learn the outcome; the pairing endpoint is the only service it reaches.
        """
        with self._allow_lock:
            if link is None:
                if self._configured_link is None:
                    return
                link = self._link()
            connection = self._db()
            try:
                keys = {pair.dial_public_key for pair in list_pairs(connection) if pair.state == "ACTIVE"}
            finally:
                connection.close()
            keys.update(self._job_dial_keys)
            with self._lock:
                now = self.clock_ms()
                for session in (self._current, *self._recent.values()):
                    # An ACTIVE pair is admitted through the pair table, so unpairing removes it.
                    if (session is not None and session.role == "opener" and session.peer is not None
                            and now < session.expires_at_ms and session.status != "ACTIVE"
                            and session.status in ("CONFIRM", *TERMINAL)):
                        keys.add(session.peer.dial_public_key)
            link.set_allowed(keys)

    # -- local API --
    def state(self) -> dict:
        with self._lock:
            self._expire_locked()
            return {"session": None if self._current is None else self._current.view(),
                    "pairs": self._pairs_view()}

    def open(self, display_name: object) -> dict:
        name = display_name_of(display_name)
        with self._operation:
            return self._open(name)

    def _open(self, name: str) -> dict:
        with self._lock:
            self._expire_locked()
            current = self._current
            if current is not None and current.status not in TERMINAL:
                if current.role == "opener" and current.status == "WAITING_PEER":
                    return self.state()  # the unused, unexpired code is shown again
                raise PairingError("PAIRING_BUSY")
        self._link()
        with self._lock:
            session = Session("opener", name, self.clock_ms() + PAIRING_TTL_MS, code=new_code(),
                              secret=secrets.token_bytes(32))
            self._current = session
        threading.Thread(target=self._run_opener, args=(session,), daemon=True).start()
        return self.state()

    def join(self, code: object, display_name: object) -> dict:
        code = normalize_code(code)
        name = display_name_of(display_name)
        with self._operation:
            return self._join(code, name)

    def _join(self, code: str, name: str) -> dict:
        with self._lock:
            self._expire_locked()
            if self._current is not None and self._current.status not in TERMINAL:
                raise PairingError("PAIRING_BUSY")
        self._link()
        with self._lock:
            session = Session("joiner", name, self.clock_ms() + PAIRING_TTL_MS, code=code, status="EXCHANGING")
            self._current = session
        threading.Thread(target=self._run_joiner, args=(session,), daemon=True).start()
        return self.state()

    def decide(self, handle: str, decision: str) -> dict:
        if decision not in ("CONFIRM", "REJECT"):
            raise PairingError("PAIRING_INVALID_DECISION", 400)
        with self._lock:
            self._expire_locked()
            session = self._current
            # The handle is public; a plain comparison also copes with any text the API passes.
            if (session is None or handle != session.handle
                    or session.status != "CONFIRM" or session.local_decision != "PENDING"):
                raise PairingError("PAIRING_NOT_FOUND")
            session.local_decision = decision
            if session.role == "opener":
                self._settle_opener_locked(session)
            self._changed.notify_all()
        return self.state()

    def cancel(self, handle: str) -> dict:
        with self._lock:
            session = self._current
            if session is None or handle != session.handle:
                raise PairingError("PAIRING_NOT_FOUND")
            if session.status not in TERMINAL:
                if session.status == "CONFIRM" and session.role == "joiner":
                    # The poll loop tells the opener, then ends the session as REJECTED.
                    session.local_decision = "REJECT"
                else:
                    if session.status == "CONFIRM":
                        session.local_decision = "REJECT"
                    self._finish_locked(session, "REJECTED" if session.status == "CONFIRM" else "CANCELED")
                    session.cancel.set()
                self._changed.notify_all()
        self._sync_allowed()
        return self.state()

    def revoke(self, device_id: str) -> dict:
        """Unpair here, then tell the other device with the Bearer it issued us.

        Our own pair token is revoked in the same transaction. The notice is queued
        in pair-credentials.json and sent again until the other device answers.
        """
        with self.pair_write_lock:
            try:
                with closing(self._db()) as connection:
                    pair = revoke_pair(connection, device_id, self.clock_ms())
            except PairStoreError as exc:
                raise PairingError(exc.code, 404 if exc.code == "NOT_FOUND" else 409) from None
            pending = None
            try:
                pending = self.credentials.revoke(device_id, pair.listen_public_key, pair.derp_home_region)
            except (OSError, ValueError):
                pass
        if self._configured_link is not None:
            link = self._link()
            link.close_dials(pair.listen_public_key)
            self._sync_allowed(link)
        if pending is not None:
            threading.Thread(target=self.deliver_revocations, daemon=True).start()
        self._notify()
        return self.state()

    def start(self) -> None:
        """Run the listener at startup when paired devices or unpair notices need it."""
        threading.Thread(target=self._background, daemon=True).start()

    def _background(self) -> None:
        try:
            connection = self._db()
            try:
                paired = any(pair.state == "ACTIVE" for pair in list_pairs(connection))
            finally:
                connection.close()
            if paired or self.credentials.pending():
                self._link()
        except (LinkError, PairingError, OSError, ValueError):
            pass
        while not self._closed:
            self.deliver_revocations()
            self._retry_wake.wait(REVOCATION_RETRY_S)
            self._retry_wake.clear()

    def deliver_revocations(self) -> bool:
        """Send queued unpair notices; returns True when none are left."""
        try:
            pending = self.credentials.pending()
        except (OSError, ValueError):
            return False
        if not pending:
            return True
        try:
            link = self._link()
        except (LinkError, PairingError):
            return False
        left = False
        for item in pending:
            if not self._send_revocation(link, item):
                left = True
                continue
            try:
                self.credentials.delivered(item.device_id, item.token)
            except (OSError, ValueError):
                left = True
        return not left

    def _send_revocation(self, link, item: PendingRevocation) -> bool:
        try:
            host, port = link.dial(item.listen_public_key, item.derp_home_region, PAIRING_PORT)
            with closing(http.client.HTTPConnection(host, port, timeout=PEER_REQUEST_TIMEOUT_S)) as connection:
                connection.request("POST", "/v1/pair/revoke", body=b"",
                                   headers={"Authorization": f"Bearer {item.token}", "Content-Length": "0"})
                with connection.getresponse() as response:
                    status = response.status
        except (LinkError, OSError, http.client.HTTPException, PairingError):
            return False
        # 404: the other device no longer holds the pair, so the notice is done.
        return status in (200, 404)

    def peer_revoke(self, token: str) -> bool | None:
        """The other device unpaired us. True when revoked here, False for an unknown
        token, None for a malformed request."""
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            return None
        with self.pair_write_lock:
            try:
                with closing(self._db()) as connection:
                    pair = pair_for_token(connection, hashlib.sha256(bytes.fromhex(token)).digest())
                    if pair is None:
                        return False
                    revoke_pair(connection, pair.device_id, self.clock_ms())
            except PairStoreError:
                return False
            try:
                self.credentials.forget(pair.device_id)
            except (OSError, ValueError):
                pass
        if self._configured_link is not None:
            link = self._link()
            link.close_dials(pair.listen_public_key)
            self._sync_allowed(link)
        self._notify()
        return True

    def _pairs_view(self) -> list[dict]:
        connection = self._db()
        try:
            pairs = list_pairs(connection)
        finally:
            connection.close()
        try:
            waiting = {item.device_id for item in self.credentials.pending()}
        except (OSError, ValueError):
            waiting = set()
        return [{"device_id": pair.device_id, "display_name": pair.display_name,
                 "identity_code": identity_code_for(pair.listen_public_key), "state": pair.state,
                 "paired_at_ms": pair.paired_at_ms, "revoked_at_ms": pair.revoked_at_ms,
                 "unpair_notice_pending": pair.device_id in waiting} for pair in pairs]

    # -- state helpers (call with the lock held) --
    def _expire_locked(self) -> None:
        now = self.clock_ms()
        session = self._current
        if session is not None and session.status not in TERMINAL and now >= session.expires_at_ms:
            self._finish_locked(session, "EXPIRED")
            session.cancel.set()
        expired = [sid for sid, old in self._recent.items() if now >= old.expires_at_ms]
        for sid in expired:
            del self._recent[sid]
        if expired:
            threading.Thread(target=self._after_change, daemon=True).start()

    def _finish_locked(self, session: Session, status: str, error: str | None = None) -> None:
        if session.status in TERMINAL:
            return
        session.status = status
        session.error = error
        if session.role == "opener" and session.sid is not None:
            self._recent[session.sid] = session
        self._changed.notify_all()
        threading.Thread(target=self._after_change, daemon=True).start()

    def _after_change(self) -> None:
        try:
            self._sync_allowed()
        except PairingError:
            pass
        self._notify()

    def _notify(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def _activate_locked(self, session: Session) -> None:
        peer, bearer = session.peer, session.peer_token
        if bearer is None or not _TOKEN.fullmatch(bearer):
            self._finish_locked(session, "FAILED", "INVALID_CARD")
            return
        try:
            with self.pair_write_lock, closing(self._db()) as connection:
                activate_pair(connection, self.identity, peer, self.clock_ms(),
                              hashlib.sha256(bytes.fromhex(session.issued_token)).digest(),
                              save_peer_bearer=lambda: self.credentials.store(peer.device_id, bearer))
        except PairStoreError as exc:
            self._finish_locked(session, "FAILED", exc.code)
            return
        except (OSError, ValueError, sqlite3.Error):
            self._finish_locked(session, "FAILED", "PAIRING_STORAGE_FAILED")
            return
        self._finish_locked(session, "ACTIVE")

    def _settle_opener_locked(self, session: Session) -> None:
        if session.status != "CONFIRM":
            return
        if "REJECT" in (session.local_decision, session.peer_decision):
            self._finish_locked(session, "REJECTED")
        elif session.local_decision == session.peer_decision == "CONFIRM":
            self._activate_locked(session)

    def _check_peer_locked(self, session: Session, peer: PeerCard) -> None:
        own = self.identity
        if peer.device_id == own.device_id or {peer.listen_public_key, peer.dial_public_key} & {
            own.listen_public, own.dial_public
        }:
            raise PairingError("SELF_PAIR")
        connection = self._db()
        try:
            existing = get_pair(connection, peer.device_id)
        finally:
            connection.close()
        if existing is not None and existing.state == "ACTIVE":
            raise PairingError("ALREADY_PAIRED")

    # -- workers --
    def _deadline(self, session: Session, limit_s: float | None = None) -> float:
        deadline = time.monotonic() + max(0, session.expires_at_ms - self.clock_ms()) / 1000
        return deadline if limit_s is None else min(deadline, time.monotonic() + limit_s)

    def _fail(self, session: Session, error: PairingError) -> None:
        with self._lock:
            if session.status not in TERMINAL:
                self._finish_locked(session, "FAILED", error.code)
            session.cancel.set()

    def _run_opener(self, session: Session) -> None:
        try:
            own = card_bytes(self.identity, session.display_name, session.secret)
            self.channel.send(own, session.code, self._deadline(session), session.cancel)
            with self._lock:
                if session.status in TERMINAL:
                    return
                session.status = "EXCHANGING"  # the code is spent: it is never shown again
                session.code = None
                self._changed.notify_all()
            self._notify()
            raw = self._receive_return(session)
            peer, _ = parse_card(raw, with_secret=False)
            with self._lock:
                self._check_peer_locked(session, peer)
                if session.status in TERMINAL:
                    return
                session.peer = peer
                session.digits = comparison_digits(session.secret, self.identity.listen_public,
                                                   peer.listen_public_key)
                session.status = "CONFIRM"
                self._changed.notify_all()
            self._sync_allowed()
            self._notify()
            self._wait_until_settled(session)
        except PairingError as error:
            self._fail(session, error)
            self._notify()

    def _receive_return(self, session: Session) -> bytes:
        # The joiner starts sending only after it received the opener's card, so retry
        # until its send is up. Croc gives up after a few seconds without a sender.
        code = return_code(session.secret)
        deadline = self._deadline(session, RETURN_TIMEOUT_S)
        while True:
            try:
                return self.channel.receive(code, deadline, session.cancel)
            except PairingError:
                if session.cancel.is_set() or time.monotonic() >= deadline:
                    raise PairingError("PAIRING_CODE_FAILED") from None
                time.sleep(RETURN_RETRY_S)

    def _wait_until_settled(self, session: Session) -> None:
        with self._lock:
            while session.status not in TERMINAL and not self._closed:
                self._expire_locked()
                self._changed.wait(timeout=POLL_INTERVAL_S)

    def _run_joiner(self, session: Session) -> None:
        try:
            raw = self.channel.receive(session.code, self._deadline(session), session.cancel)
            peer, secret = parse_card(raw, with_secret=True)
            with self._lock:
                self._check_peer_locked(session, peer)
                session.code = None
                session.secret = secret
                session.peer = peer
            own = card_bytes(self.identity, session.display_name, None)
            self.channel.send(own, return_code(secret), self._deadline(session, RETURN_TIMEOUT_S), session.cancel)
            with self._lock:
                if session.status in TERMINAL:
                    return
                session.digits = comparison_digits(secret, self.identity.listen_public, peer.listen_public_key)
                session.status = "CONFIRM"
                self._changed.notify_all()
            self._notify()
            self._poll_opener(session)
        except PairingError as error:
            self._fail(session, error)
            self._notify()

    def _poll_opener(self, session: Session) -> None:
        """Send the local decision to the opener every second and settle on its answer.

        A local rejection is delivered before the session ends, so the opener stops
        waiting; if the opener cannot be reached the session simply expires.
        """
        link = self._link()
        host, port = link.dial(session.peer.listen_public_key, session.peer.derp_home_region, PAIRING_PORT)
        while True:
            with self._lock:
                self._expire_locked()
                if session.status in TERMINAL or self._closed:
                    return
                decision = session.local_decision
            answer, token = self._ask_opener(session, host, port, decision)
            with self._lock:
                # The TTL is checked again: an answer that arrives after expiry changes nothing.
                self._expire_locked()
                if session.status in TERMINAL:
                    return
                if answer == "ACTIVE":
                    session.peer_token = token
                if answer is not None:
                    session.peer_decision = "CONFIRM" if answer == "ACTIVE" else (
                        answer if answer in _DECISIONS else session.peer_decision)
                if answer == "ACTIVE" and decision == "CONFIRM":
                    # The opener stored the pair after hearing this very CONFIRM.
                    self._activate_locked(session)
                elif answer == "EXPIRED":
                    self._finish_locked(session, "EXPIRED")
                elif answer == "FAILED":
                    self._finish_locked(session, "FAILED", "PAIRING_PEER_FAILED")
                elif answer == "REJECT" or (decision == "REJECT" and answer is not None):
                    self._finish_locked(session, "REJECTED")
                if session.status not in TERMINAL:
                    self._changed.wait(timeout=POLL_INTERVAL_S)

    def _ask_opener(self, session: Session, host: str, port: int, decision: str) -> tuple[str | None, str | None]:
        """Returns the opener's signed state and, with ACTIVE, the pair token it issued us."""
        sid = session.sid
        # CONFIRM carries the pair token this Node issues to the opener.
        token = session.issued_token if decision == "CONFIRM" else ""
        body = json.dumps({"session": sid, "decision": decision, "token": token,
                           "mac": _mac(session.secret, "decision", sid, decision, token)}).encode()
        try:
            with closing(http.client.HTTPConnection(host, port, timeout=PEER_REQUEST_TIMEOUT_S)) as connection:
                connection.request("POST", "/v1/pairing", body=body, headers={"Content-Type": "application/json"})
                with connection.getresponse() as response:
                    if response.status != 200:
                        return None, None
                    data = response.read(MAX_CARD_BYTES)
            answer = json.loads(data)
            opener, issued = answer["opener_state"], answer["token"]
            if (opener not in _OPENER_STATES or not isinstance(issued, str)
                    or (opener == "ACTIVE") != bool(_TOKEN.fullmatch(issued))
                    or not hmac.compare_digest(answer["mac"], _mac(session.secret, "answer", sid, decision, opener,
                                                                   issued))):
                return None, None
            return opener, issued or None
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            return None, None

    # -- opener side of the peer protocol --
    def peer_decision(self, request: dict) -> dict | None:
        """Handle the joiner's poll. Returns the signed answer, or None to refuse."""
        sid, decision, mac = request.get("session"), request.get("decision"), request.get("mac")
        token = request.get("token")
        if (not isinstance(sid, str) or decision not in _DECISIONS or not isinstance(mac, str)
                or not isinstance(token, str) or (decision == "CONFIRM") != bool(_TOKEN.fullmatch(token))):
            return None
        with self._lock:
            self._expire_locked()
            session = self._current if self._current is not None and self._current.sid == sid else \
                self._recent.get(sid)
            if (session is None or session.role != "opener" or session.peer is None
                    or not hmac.compare_digest(mac, _mac(session.secret, "decision", sid, decision, token))):
                return None
            if decision != "PENDING" and session.peer_decision == "PENDING" and session.status == "CONFIRM":
                session.peer_decision = decision
                if decision == "CONFIRM":
                    session.peer_token = token
                self._settle_opener_locked(session)
                self._changed.notify_all()
            # Report what is actually stored, never a stale local decision.
            opener = {"ACTIVE": "ACTIVE", "REJECTED": "REJECT", "CANCELED": "REJECT", "EXPIRED": "EXPIRED",
                      "FAILED": "FAILED"}.get(session.status, session.local_decision)
            issued = session.issued_token if opener == "ACTIVE" else ""
            return {"opener_state": opener, "token": issued,
                    "mac": _mac(session.secret, "answer", sid, decision, opener, issued)}


class _PeerServer:
    """Loopback HTTP server the sidecar exposes on PAIRING_PORT. Every request is
    authenticated by the pairing secret, since any local process can reach it too."""

    def __init__(self, manager: PairingManager):
        outer = manager

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                if self.path == "/v1/pair/revoke":
                    authorization = self.headers.get("Authorization", "")
                    result = outer.peer_revoke(authorization.removeprefix("Bearer ")) \
                        if authorization.startswith("Bearer ") else None
                    code, payload = {True: (200, {"revoked": True}), False: (404, {"error": "UNKNOWN_PAIR"}),
                                     None: (403, {"error": "PAIRING_REFUSED"})}[result]
                    data = json.dumps(payload).encode()
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                answer = None
                if self.path == "/v1/pairing" and self.headers.get("Content-Type") == "application/json":
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        if 0 < length <= MAX_CARD_BYTES:
                            body = json.loads(self.rfile.read(length))
                            if isinstance(body, dict):
                                answer = outer.peer_decision(body)
                    except (ValueError, OSError):
                        answer = None
                data = json.dumps(answer or {"error": "PAIRING_REFUSED"}).encode()
                self.send_response(200 if answer is not None else 403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                if answer is not None:
                    outer._notify()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
