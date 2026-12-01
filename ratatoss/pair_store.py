"""Local pair store in the Node database (ADR 0004 §3, §5).

Each Node keeps the devices it has paired with: their pinned Tailcat keys and
pinned DERP home region, plus the hash of the pair token this Node issued to
each ACTIVE pair (ADR 0004 §5).
"""

import re
import sqlite3
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

from .identity import DeviceIdentity, device_id_for

MAX_DISPLAY_NAME = 64
_PUBLIC = re.compile(r"nodekey:[0-9a-f]{64}")
_COLUMNS = ("device_id, display_name, listen_public_key, dial_public_key, derp_home_region, "
            "state, paired_at_ms, revoked_at_ms")


class PairStoreError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PeerCard:
    """What the other device sends while pairing; no secrets."""

    display_name: str
    listen_public_key: str
    dial_public_key: str
    derp_home_region: int

    @property
    def device_id(self) -> str:
        return device_id_for(self.listen_public_key)


@dataclass(frozen=True)
class Pair:
    device_id: str
    display_name: str
    listen_public_key: str
    dial_public_key: str
    derp_home_region: int
    state: str
    paired_at_ms: int
    revoked_at_ms: int | None


def _display_name(value: object) -> str:
    if not isinstance(value, str):
        raise PairStoreError("INVALID_CARD", "Display name must be text")
    name = value.strip()
    if not 1 <= len(name) <= MAX_DISPLAY_NAME or any(
        unicodedata.category(char).startswith("C") for char in name
    ):
        raise PairStoreError("INVALID_CARD", f"Display name must be 1–{MAX_DISPLAY_NAME} printable characters")
    return name


def _validate(card: PeerCard) -> PeerCard:
    keys = (card.listen_public_key, card.dial_public_key)
    if not all(isinstance(key, str) and _PUBLIC.fullmatch(key) for key in keys):
        raise PairStoreError("INVALID_CARD", "Peer keys must be nodekey: followed by 64 lowercase hex digits")
    if card.listen_public_key == card.dial_public_key:
        raise PairStoreError("INVALID_CARD", "Peer listening and dialing keys must differ")
    region = card.derp_home_region
    if type(region) is not int or region <= 0:
        raise PairStoreError("INVALID_CARD", "DERP home region must be a positive integer")
    return PeerCard(_display_name(card.display_name), *keys, region)


def _row(row) -> Pair:
    return Pair(*row)


def get_pair(connection: sqlite3.Connection, device_id: str) -> Pair | None:
    row = connection.execute(f"SELECT {_COLUMNS} FROM pairs WHERE device_id = ?", (device_id,)).fetchone()
    return None if row is None else _row(row)


def list_pairs(connection: sqlite3.Connection) -> list[Pair]:
    return [_row(row) for row in connection.execute(
        f"SELECT {_COLUMNS} FROM pairs ORDER BY state, display_name, device_id"
    )]


def active_public_keys(connection: sqlite3.Connection) -> frozenset[str]:
    """Keys of ACTIVE pairs, for the sidecar allow-list."""
    keys = set()
    for listen, dial in connection.execute(
        "SELECT listen_public_key, dial_public_key FROM pairs WHERE state = 'ACTIVE'"
    ):
        keys.update((listen, dial))
    return frozenset(keys)


def activate_pair(connection: sqlite3.Connection, own: DeviceIdentity, card: PeerCard, now_ms: int,
                  issued_token_sha256: bytes | None = None, *,
                  save_peer_bearer: Callable[[], None] | None = None) -> Pair:
    """Store a confirmed pair. One ACTIVE pair per device; a REVOKED pair may be re-paired.

    ``issued_token_sha256`` is the hash of the pair token this Node issues to the other
    device (ADR 0004 §5), stored in the same transaction.
    Save the other device's Bearer before committing so a credential write
    failure leaves the previous pair state intact.
    """
    if issued_token_sha256 is not None and (type(issued_token_sha256) is not bytes or len(issued_token_sha256) != 32):
        raise ValueError("Issued pair token hash must be 32 bytes")
    card = _validate(card)
    device_id = card.device_id
    if device_id == own.device_id or {card.listen_public_key, card.dial_public_key} & {
        own.listen_public, own.dial_public
    }:
        raise PairStoreError("SELF_PAIR", "A device cannot pair with itself")
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = get_pair(connection, device_id)
            if existing is not None and existing.state == "ACTIVE":
                raise PairStoreError("ALREADY_PAIRED", "This device already has an active pair")
            # The UNIQUE constraints only cover one column each; a key pinned for another
            # device in either role must not be pinned again in the other role.
            keys = (card.listen_public_key, card.dial_public_key)
            if connection.execute(
                """SELECT 1 FROM pairs WHERE device_id <> ?
                   AND (listen_public_key IN (?, ?) OR dial_public_key IN (?, ?)) LIMIT 1""",
                (device_id, *keys, *keys),
            ).fetchone():
                raise PairStoreError("KEY_CONFLICT", "A peer key is already stored for another device")
            connection.execute(
                f"""INSERT INTO pairs ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, NULL)
                    ON CONFLICT (device_id) DO UPDATE SET
                        display_name = excluded.display_name,
                        dial_public_key = excluded.dial_public_key,
                        derp_home_region = excluded.derp_home_region,
                        state = 'ACTIVE', paired_at_ms = excluded.paired_at_ms, revoked_at_ms = NULL""",
                (device_id, card.display_name, card.listen_public_key, card.dial_public_key,
                 card.derp_home_region, now_ms),
            )
            connection.execute("DELETE FROM pair_tokens WHERE device_id = ?", (device_id,))
            if issued_token_sha256 is not None:
                connection.execute(
                    "INSERT INTO pair_tokens (device_id, token_sha256, issued_at_ms) VALUES (?, ?, ?)",
                    (device_id, issued_token_sha256, now_ms),
                )
            if save_peer_bearer is not None:
                save_peer_bearer()
    except sqlite3.IntegrityError:
        raise PairStoreError("KEY_CONFLICT", "A peer key is already stored for another device") from None
    return get_pair(connection, device_id)


def revoke_pair(connection: sqlite3.Connection, device_id: str, now_ms: int) -> Pair:
    """Unpair from this side. Job-scoped rights are handled by the job, not here."""
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = get_pair(connection, device_id)
        if existing is None:
            raise PairStoreError("NOT_FOUND", "No pair for this device")
        if existing.state != "ACTIVE":
            raise PairStoreError("NOT_ACTIVE", "The pair is not active")
        connection.execute(
            "UPDATE pairs SET state = 'REVOKED', revoked_at_ms = ? WHERE device_id = ?",
            (max(now_ms, existing.paired_at_ms), device_id),
        )
        # Unpairing revokes the pair token at once (ADR 0004 §5).
        connection.execute("DELETE FROM pair_tokens WHERE device_id = ?", (device_id,))
    return get_pair(connection, device_id)


def pair_for_token(connection: sqlite3.Connection, token_sha256: bytes) -> Pair | None:
    """The ACTIVE pair whose issued pair token has this hash, if any."""
    row = connection.execute(
        f"SELECT {', '.join('p.' + column.strip() for column in _COLUMNS.split(','))} "
        "FROM pair_tokens t JOIN pairs p USING (device_id) WHERE t.token_sha256 = ? AND p.state = 'ACTIVE'",
        (token_sha256,),
    ).fetchone()
    return None if row is None else _row(row)
