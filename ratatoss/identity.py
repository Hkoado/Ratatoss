"""Create and load the Node's durable device identity (ADR 0004 §1–2).

The identity is a pair of Tailcat node keys: one for the listening side and one
for dialing. Both use the text form of Tailscale's ``key.NodePrivate``
(``privkey:`` + 64 hex digits, clamped Curve25519 scalar) so the
``ratatoss-link`` sidecar can load them unchanged. ``device_id`` and the
displayed identity code derive from the listening public key and grant no
authority on their own.
"""

import hashlib
import json
import os
import re
import secrets
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

IDENTITY_NAME = "device-identity.json"
IDENTITY_FORMAT = 1
# Format 1 fields. `derp_home_region` is optional so the sidecar PR can pin the
# region without a format bump that older Nodes would refuse.
_REQUIRED_FIELDS = {"format", "listen_key", "dial_key"}
_OPTIONAL_FIELDS = {"derp_home_region"}
STALE_PART_AGE_S = 60
PIN_LOCK_TIMEOUT_S = 10.0
# Exit code and message the launchers use when the identity file is unusable.
EXIT_IDENTITY = 4
IDENTITY_ERROR_MESSAGE = (
    "Không đọc được tệp danh tính thiết bị device-identity.json trong thư mục dữ liệu Ratatoss. "
    "Ratatoss không tự tạo danh tính mới để giữ các thiết bị đã ghép. Hãy khôi phục tệp từ bản sao lưu, "
    "hoặc xóa tệp nếu muốn bắt đầu lại với danh tính mới và ghép lại từ đầu."
)
CODE_PREFIX = "RTS"
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_PRIVATE = re.compile(r"privkey:[0-9a-f]{64}")
_PUBLIC = re.compile(r"nodekey:[0-9a-f]{64}")
_P = 2**255 - 19
_A24 = 121665
_BASEPOINT = (9).to_bytes(32, "little")


class IdentityError(ValueError):
    """The stored identity exists but cannot be used; never replace it silently."""


def _clamp(scalar: bytes) -> bytes:
    clamped = bytearray(scalar)
    clamped[0] &= 248
    clamped[31] = (clamped[31] & 127) | 64
    return bytes(clamped)


def x25519(scalar: bytes, u_coordinate: bytes) -> bytes:
    """RFC 7748 X25519.

    Python integers are not constant time. The Node only derives its own public
    keys locally with this function; the sidecar performs every handshake.
    """
    if len(scalar) != 32 or len(u_coordinate) != 32:
        raise ValueError("X25519 inputs must be 32 bytes")
    k = int.from_bytes(_clamp(scalar), "little")
    x1 = int.from_bytes(u_coordinate, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for bit in reversed(range(255)):
        k_bit = (k >> bit) & 1
        if swap ^ k_bit:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = k_bit
        a, b = (x2 + z2) % _P, (x2 - z2) % _P
        aa, bb = a * a % _P, b * b % _P
        e = (aa - bb) % _P
        da, cb = (x3 - z3) * a % _P, (x3 + z3) * b % _P
        x3, z3 = (da + cb) ** 2 % _P, x1 * (da - cb) ** 2 % _P
        x2, z2 = aa * bb % _P, e * (aa + _A24 * e) % _P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")


def public_key_text(private_text: str) -> str:
    """Return the ``nodekey:`` text for a ``privkey:`` text."""
    if not isinstance(private_text, str) or not _PRIVATE.fullmatch(private_text):
        raise ValueError("Node private key must be privkey: followed by 64 lowercase hex digits")
    scalar = bytes.fromhex(private_text.removeprefix("privkey:"))
    if _clamp(scalar) != scalar:
        raise ValueError("Node private key is not a clamped Curve25519 scalar")
    return "nodekey:" + x25519(scalar, _BASEPOINT).hex()


def _new_private_key() -> str:
    return "privkey:" + _clamp(secrets.token_bytes(32)).hex()


def _digest(listen_public: str) -> bytes:
    if not isinstance(listen_public, str) or not _PUBLIC.fullmatch(listen_public):
        raise ValueError("Node public key must be nodekey: followed by 64 lowercase hex digits")
    return hashlib.sha256(bytes.fromhex(listen_public.removeprefix("nodekey:"))).digest()


def device_id_for(listen_public: str) -> str:
    """UUID from the SHA-256 of the listening key, with version-4 bits kept for wire compatibility."""
    return str(uuid.UUID(bytes=_digest(listen_public)[:16], version=4))


def identity_code_for(listen_public: str) -> str:
    """First 60 bits of the same digest in Crockford base32, e.g. ``RTS-7K2M-Q9XD-4HPA``."""
    value = int.from_bytes(_digest(listen_public)[:8], "big") >> 4
    symbols = "".join(_CROCKFORD[(value >> shift) & 31] for shift in range(55, -1, -5))
    return "-".join((CODE_PREFIX, symbols[:4], symbols[4:8], symbols[8:]))


@dataclass(frozen=True)
class DeviceIdentity:
    listen_private: str = field(repr=False)
    dial_private: str = field(repr=False)
    listen_public: str
    dial_public: str
    device_id: str
    identity_code: str
    derp_home_region: int | None = None

    @classmethod
    def from_private_keys(cls, listen_private: str, dial_private: str,
                          derp_home_region: int | None = None) -> "DeviceIdentity":
        listen_public = public_key_text(listen_private)
        dial_public = public_key_text(dial_private)
        if listen_public == dial_public:
            raise ValueError("Listening and dialing keys must differ")
        if derp_home_region is not None and (type(derp_home_region) is not int or derp_home_region <= 0):
            raise ValueError("DERP home region must be a positive integer")
        return cls(listen_private, dial_private, listen_public, dial_public,
                   device_id_for(listen_public), identity_code_for(listen_public), derp_home_region)

    def public_view(self) -> dict:
        """Fields that may leave the process: no private key material."""
        return {"device_id": self.device_id, "identity_code": self.identity_code}


def _read(path: Path) -> DeviceIdentity:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(raw, dict) or not _REQUIRED_FIELDS <= raw.keys()
                or raw.keys() - _REQUIRED_FIELDS - _OPTIONAL_FIELDS
                or type(raw["format"]) is not int or raw["format"] != IDENTITY_FORMAT):
            raise ValueError("unexpected fields or format")
        return DeviceIdentity.from_private_keys(raw["listen_key"], raw["dial_key"], raw.get("derp_home_region"))
    except FileNotFoundError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        # Keep the file: replacing it would orphan every stored pair.
        raise IdentityError(
            f"Device identity at {path} cannot be read ({type(exc).__name__}). "
            "Restore the file or remove it deliberately to create a new identity."
        ) from None


def _fsync_directory(directory: Path) -> None:
    if sys.platform == "win32":
        return
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def load_or_create_identity(data_dir: Path) -> DeviceIdentity:
    """Load the identity, creating it only when no identity file exists.

    The file uses the same protection as the controller credentials: mode 0600
    inside the per-user Node data directory. Creation never overwrites an
    existing file, so two starting processes converge on one identity.
    """
    data_dir = Path(data_dir)
    path = data_dir / IDENTITY_NAME
    try:
        identity = _read(path)
    except FileNotFoundError:
        pass
    else:
        _remove_stale_parts(data_dir)
        return identity

    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    while True:
        identity = DeviceIdentity.from_private_keys(_new_private_key(), _new_private_key())
        if identity.listen_public != identity.dial_public:
            break
    content = json.dumps({"format": IDENTITY_FORMAT, "listen_key": identity.listen_private,
                          "dial_key": identity.dial_private})
    temporary = data_dir / f".{IDENTITY_NAME}.{secrets.token_hex(8)}.part"
    try:
        _write_new(temporary, content)
        try:
            os.link(temporary, path)
        except FileExistsError:
            return _read(path)
        except OSError:
            # No hard links here (error codes differ by platform and filesystem): create the
            # final file exclusively instead. It still never overwrites; a crash mid-write leaves
            # a file that stops startup rather than a silent new identity.
            try:
                _write_new(path, content)
            except FileExistsError:
                return _read(path)
        _fsync_directory(data_dir)
    finally:
        temporary.unlink(missing_ok=True)
    return identity


def pin_derp_home_region(data_dir: Path, region_id: int) -> DeviceIdentity:
    """Record the DERP home region once, keeping both keys byte for byte.

    The region is the rendezvous paired devices use to find this listener
    (ADR 0004 §1), so a region already in the file wins and is returned as is.
    An OS file lock serializes pinning across processes; the new file replaces
    the old one atomically and is read back before use.
    """
    if type(region_id) is not int or region_id <= 0:
        raise ValueError("DERP home region must be a positive integer")
    data_dir = Path(data_dir)
    path = data_dir / IDENTITY_NAME
    current = _read(path)
    if current.derp_home_region is not None:
        return current
    with _pin_lock(data_dir):
        # Re-read under the lock: whoever pinned first keeps its region.
        current = _read(path)
        if current.derp_home_region is not None:
            return current
        content = json.dumps({"format": IDENTITY_FORMAT, "listen_key": current.listen_private,
                              "dial_key": current.dial_private, "derp_home_region": region_id})
        temporary = data_dir / f".{IDENTITY_NAME}.{secrets.token_hex(8)}.part"
        try:
            _write_new(temporary, content)
            _replace(temporary, path)
            _fsync_directory(data_dir)
        finally:
            temporary.unlink(missing_ok=True)
        pinned = _read(path)
    if (pinned.listen_private, pinned.dial_private) != (current.listen_private, current.dial_private):
        raise IdentityError(f"Device identity at {path} changed while the DERP home region was pinned.")
    return pinned


@contextmanager
def _pin_lock(data_dir: Path):
    """Hold an OS lock on a lock file next to the identity.

    The lock belongs to the open handle, so the system drops it when the holder
    exits or crashes; the lock file itself is never removed.
    """
    descriptor = os.open(data_dir / f".{IDENTITY_NAME}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + PIN_LOCK_TIMEOUT_S
        while not _try_lock(descriptor):
            if time.monotonic() > deadline:
                raise TimeoutError(f"Device identity at {data_dir / IDENTITY_NAME} is locked by another process")
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        os.close(descriptor)


if sys.platform == "win32":
    import msvcrt

    def _try_lock(descriptor: int) -> bool:
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(descriptor: int) -> None:
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(descriptor: int) -> bool:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _unlock(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


def _replace(source: Path, target: Path) -> None:
    # Windows refuses to replace a file another process has open for a moment
    # (a concurrent load); retry briefly instead of failing the pin.
    for attempt in range(50):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == 49:
                raise
            time.sleep(0.02)


def _write_new(path: Path, content: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _remove_stale_parts(data_dir: Path) -> None:
    """Drop temporaries left by a crash during creation; a live creator's file is recent."""
    cutoff = time.time() - STALE_PART_AGE_S
    for part in data_dir.glob(f".{IDENTITY_NAME}.*.part"):
        try:
            if part.stat().st_mtime < cutoff:
                part.unlink()
        except FileNotFoundError:
            pass
