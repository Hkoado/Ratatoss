"""Pair tokens other devices issued to this Node (ADR 0004 §5).

The issuer keeps only a SHA-256 (``pair_tokens`` in SQLite). The holder keeps
the Bearer here, in a file only the Node's account can read, like
``controller-credentials.json``. ``pending_revocations`` lists unpair notices
that have not reached the other device yet; the Node sends them again.
"""

import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

CREDENTIALS_NAME = "pair-credentials.json"
FORMAT = 1
_TOKEN = re.compile(r"[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_PUBLIC = re.compile(r"nodekey:[0-9a-f]{64}")


@dataclass(frozen=True)
class PendingRevocation:
    device_id: str
    token: str
    listen_public_key: str
    derp_home_region: int


class PairCredentials:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / CREDENTIALS_NAME
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"format": FORMAT, "bearers": {}, "pending_revocations": {}}
        if (not isinstance(raw, dict) or raw.get("format") != FORMAT
                or raw.keys() != {"format", "bearers", "pending_revocations"}
                or not isinstance(raw["bearers"], dict) or not isinstance(raw["pending_revocations"], dict)
                or not all(_UUID.fullmatch(device) and isinstance(token, str) and _TOKEN.fullmatch(token)
                           for device, token in raw["bearers"].items())
                or not all(_UUID.fullmatch(device) and isinstance(item, dict)
                           and item.keys() == {"token", "listen_public_key", "derp_home_region"}
                           and isinstance(item["token"], str) and _TOKEN.fullmatch(item["token"])
                           and isinstance(item["listen_public_key"], str)
                           and _PUBLIC.fullmatch(item["listen_public_key"])
                           and type(item["derp_home_region"]) is int and item["derp_home_region"] > 0
                           for device, item in raw["pending_revocations"].items())):
            raise ValueError("Stored pair credentials are invalid")
        return raw

    def _save(self, data: dict) -> None:
        temporary = self.path.with_suffix(".part")
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)

    def bearer(self, device_id: str) -> str | None:
        with self._lock:
            return self._load()["bearers"].get(device_id)

    def store(self, device_id: str, token: str) -> None:
        if not _UUID.fullmatch(device_id) or not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise ValueError("Pair bearer must be 64 lowercase hex digits for a device ID")
        with self._lock:
            data = self._load()
            data["bearers"][device_id] = token
            data["pending_revocations"].pop(device_id, None)
            self._save(data)

    def forget(self, device_id: str) -> None:
        """Drop the Bearer for a device unpaired by the other side."""
        with self._lock:
            data = self._load()
            if data["bearers"].pop(device_id, None) is not None:
                self._save(data)

    def revoke(self, device_id: str, listen_public_key: str, derp_home_region: int) -> PendingRevocation | None:
        """Move the Bearer into the queue of unpair notices to deliver."""
        with self._lock:
            data = self._load()
            token = data["bearers"].pop(device_id, None)
            if token is None:
                self._save(data)
                return None
            data["pending_revocations"][device_id] = {"token": token, "listen_public_key": listen_public_key,
                                                      "derp_home_region": derp_home_region}
            self._save(data)
            return PendingRevocation(device_id, token, listen_public_key, derp_home_region)

    def pending(self) -> list[PendingRevocation]:
        with self._lock:
            return [PendingRevocation(device, item["token"], item["listen_public_key"], item["derp_home_region"])
                    for device, item in sorted(self._load()["pending_revocations"].items())]

    def delivered(self, device_id: str, token: str) -> None:
        with self._lock:
            data = self._load()
            item = data["pending_revocations"].get(device_id)
            if item is not None and item["token"] == token:
                del data["pending_revocations"][device_id]
                self._save(data)
