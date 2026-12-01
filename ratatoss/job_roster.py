"""Job member records and recipient-specific roster authentication (ADR 0004)."""

import hashlib
import hmac
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Mapping

from .controller.registry import is_uuid4
from .identity import device_id_for

_HEX = re.compile(r"[0-9a-f]{64}")


def digest_of(value: object) -> bool:
    return isinstance(value, str) and _HEX.fullmatch(value) is not None


def secret_digest(secret: str) -> str:
    if not digest_of(secret):
        raise ValueError("Job secrets must be 32 bytes encoded as lowercase hex")
    return hashlib.sha256(bytes.fromhex(secret)).hexdigest()


@dataclass(frozen=True)
class Member:
    device_id: str
    listen_public_key: str
    dial_public_key: str
    derp_home_region: int
    token_sha256: str

    def __post_init__(self):
        if (self.device_id != device_id_for(self.listen_public_key)
                or not isinstance(self.dial_public_key, str)
                or not self.dial_public_key.startswith("nodekey:")
                or not digest_of(self.dial_public_key[8:])
                or self.listen_public_key == self.dial_public_key
                or type(self.derp_home_region) is not int or self.derp_home_region <= 0
                or not digest_of(self.token_sha256)):
            raise ValueError("Invalid member record")


@dataclass(frozen=True)
class Roster:
    job_id: str
    manifest_sha256: str
    cancel_commitment: str
    source_device_id: str
    version: int
    members: tuple[Member, ...]

    def __post_init__(self):
        ids = {member.device_id for member in self.members}
        keys = {key for member in self.members for key in (member.listen_public_key, member.dial_public_key)}
        tokens = {member.token_sha256 for member in self.members}
        if (not is_uuid4(self.job_id) or not digest_of(self.manifest_sha256)
                or not digest_of(self.cancel_commitment) or self.source_device_id not in ids
                or type(self.version) is not int or self.version != len(self.members)
                or len(ids) != self.version or len(keys) != 2 * self.version or len(tokens) != self.version):
            raise ValueError("Invalid job roster")
        object.__setattr__(self, "members", tuple(sorted(self.members, key=lambda member: member.device_id)))

    def canonical_bytes(self) -> bytes:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")

    def to_dict(self) -> dict:
        data = asdict(self)
        data["members"] = list(data["members"])
        return data

    @classmethod
    def parse(cls, data: dict) -> "Roster":
        try:
            if not isinstance(data, dict) or not isinstance(data.get("members"), list):
                raise ValueError("Invalid job roster")
            return cls(**{**data, "members": tuple(Member(**member) for member in data["members"])})
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid job roster") from exc

    def add(self, member: Member) -> "Roster":
        return Roster(
            self.job_id, self.manifest_sha256, self.cancel_commitment, self.source_device_id,
            self.version + 1, (*self.members, member),
        )

    def tagged(self, keys: Mapping[str, str]) -> dict:
        if keys.keys() != {member.device_id for member in self.members} - {self.source_device_id}:
            raise ValueError("A roster needs one key per target")
        return {**self.to_dict(), "roster_tags": {device_id: self.tag(key) for device_id, key in keys.items()}}

    def tag(self, key: str) -> str:
        if not digest_of(key):
            raise ValueError("Invalid roster key")
        return hmac.digest(bytes.fromhex(key), self.canonical_bytes(), "sha256").hex()

    def verify_update(self, package: dict, own_member: Member, roster_key: str) -> "Roster":
        """Verify an update against the current authenticated roster, including our pinned record."""
        if not isinstance(package, dict) or not isinstance(tags := package.get("roster_tags"), dict):
            raise ValueError("Missing roster tags")
        roster = self.parse({key: value for key, value in package.items() if key != "roster_tags"})
        expected = {member.device_id for member in roster.members} - {roster.source_device_id}
        tag = tags.get(own_member.device_id)
        if (roster.job_id != self.job_id or roster.manifest_sha256 != self.manifest_sha256
                or roster.cancel_commitment != self.cancel_commitment or roster.source_device_id != self.source_device_id
                or roster.version <= self.version or not (set(self.members) | {own_member}) <= set(roster.members)
                or tags.keys() != expected or not all(digest_of(value) for value in tags.values())
                or not isinstance(tag, str) or not hmac.compare_digest(tag, roster.tag(roster_key))):
            raise ValueError("Untrusted job roster update")
        return roster


@dataclass(frozen=True)
class CredentialPackage:
    """Credentials delivered by the source before the target joins the published roster."""

    token: str = field(repr=False)
    roster_key: str = field(repr=False)
    roster: Roster
    member: Member

    def __post_init__(self):
        if (secret_digest(self.token) != self.member.token_sha256 or not digest_of(self.roster_key)
                or self.member.device_id == self.roster.source_device_id
                or self.member.device_id in {member.device_id for member in self.roster.members}):
            raise ValueError("Invalid job credential package")
        self.roster.add(self.member)

    def to_dict(self) -> dict:
        return {"token": self.token, "roster_key": self.roster_key,
                "roster": self.roster.to_dict(), "member": asdict(self.member)}

    @classmethod
    def parse(cls, data: dict) -> "CredentialPackage":
        try:
            if not isinstance(data, dict) or data.keys() != {"token", "roster_key", "roster", "member"}:
                raise ValueError("Invalid job credential package")
            return cls(data["token"], data["roster_key"], Roster.parse(data["roster"]), Member(**data["member"]))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid job credential package") from exc
