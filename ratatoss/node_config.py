"""Load the Node agent's controller, slot and transport settings from TOML."""

import json
import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from .controller_client import parse_controller_url
from .lease_profile import evaluate_lease_budget
from .settings import local_absolute_path

CREDENTIALS_NAME = "controller-credentials.json"
DEFAULT_MAX_SOURCE_BYTES = 64 * 1024**3
_LINK_NAME = re.compile(r"[A-Za-z0-9_-]+")
_TOKEN = re.compile(r"[0-9a-f]{64}")
_UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


@dataclass(frozen=True)
class LinkBudget:
    """Local copy of the measured budget for one controller link."""

    min_goodput_bps: int
    setup_ms: int
    verify_commit_ms: int
    margin_ms: int
    adapter_timeout_ms: int

    def __post_init__(self):
        if type(self.adapter_timeout_ms) is not int or self.adapter_timeout_ms <= 0:
            raise ValueError("adapter_timeout_ms must be a positive integer")
        self.evaluate(1, remaining_lease_ms=0, remaining_adapter_ms=0)

    def evaluate(self, batch_bytes: int, *, remaining_lease_ms: int, remaining_adapter_ms: int):
        return evaluate_lease_budget(
            batch_bytes=batch_bytes, min_goodput_bps=self.min_goodput_bps,
            remaining_lease_ms=remaining_lease_ms, remaining_adapter_ms=remaining_adapter_ms,
            remaining_setup_ms=self.setup_ms, verify_commit_ms=self.verify_commit_ms,
            margin_ms=self.margin_ms,
        )


@dataclass(frozen=True)
class RelayLink:
    budget: LinkBudget
    endpoint: str
    password_file: Path | None = field(repr=False)
    transport: str = "relay"
    # Direct-only links use the patched Croc from packaging/croc-direct (#89).
    # Every other link may carry file data through a relay, so RX on it needs
    # the target's own confirmation (ADR 0003).
    direct_only: bool = False
    public_relay: bool = field(default=False, kw_only=True)


@dataclass(frozen=True)
class NodeConfig:
    controller_url: str
    ca_file: Path | None = None
    display_name: str | None = None
    rx_slots: int = 1
    tx_slots: int = 1
    download_dir: Path | None = None
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES
    croc_executable: Path | None = None
    links: Mapping[str, RelayLink] = field(default_factory=dict)
    direct_only_executable: Path | None = None

    @classmethod
    def load(cls, path: Path, *, bundled_croc: Path | None = None,
             bundled_direct_croc: Path | None = None) -> "NodeConfig":
        path = Path(path).resolve()
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
        _fields(raw, {"controller"}, {"transfer", "croc", "links"}, "node config")
        base = path.parent

        controller = raw["controller"]
        _fields(controller, {"url"}, {"ca_file", "display_name"}, "controller")
        url = controller["url"]
        if not isinstance(url, str):
            raise ValueError("controller.url must be a string")
        parse_controller_url(url)
        ca_file = _file(controller["ca_file"], base, "controller.ca_file") if "ca_file" in controller else None
        display_name = controller.get("display_name")
        if display_name is not None and (not isinstance(display_name, str) or not display_name.strip()):
            raise ValueError("controller.display_name must be a non-empty string")

        transfer = raw.get("transfer", {})
        _fields(transfer, set(), {"rx_slots", "tx_slots", "download_dir", "max_source_bytes"}, "transfer")
        rx_slots = _count(transfer.get("rx_slots", 1), "transfer.rx_slots")
        tx_slots = _count(transfer.get("tx_slots", 1), "transfer.tx_slots")
        download_dir = None
        if "download_dir" in transfer:
            if not isinstance(transfer["download_dir"], str):
                raise ValueError("transfer.download_dir must be a string")
            download_dir = local_absolute_path(Path(transfer["download_dir"]), "transfer.download_dir")
        max_source_bytes = transfer.get("max_source_bytes", DEFAULT_MAX_SOURCE_BYTES)
        if type(max_source_bytes) is not int or max_source_bytes <= 0:
            raise ValueError("transfer.max_source_bytes must be a positive integer")

        croc = raw.get("croc", {})
        _fields(croc, set(), {"executable", "direct_only_executable"}, "croc")
        executables = {}
        for key, value in croc.items():
            if not isinstance(value, str):
                raise ValueError(f"croc.{key} must be a string")
            executables[key] = local_absolute_path(Path(value), f"croc.{key}")
        executable = executables.get("executable")
        direct_executable = executables.get("direct_only_executable")

        links = {}
        raw_links = raw.get("links", {})
        _fields(raw_links, set(), None, "links")
        for name, link in raw_links.items():
            if not _LINK_NAME.fullmatch(name):
                raise ValueError("Link names must consist of ASCII letters, digits, hyphens or underscores")
            budget_fields = {"min_goodput_bps", "setup_ms", "verify_commit_ms", "margin_ms",
                             "adapter_timeout_ms"}
            _fields(link, budget_fields, {"endpoint", "relay", "password_file", "transport", "direct_only"},
                    f"links.{name}")
            if ("endpoint" in link) == ("relay" in link):
                raise ValueError(f"links.{name} must set exactly one of endpoint or relay")
            endpoint_key = "endpoint" if "endpoint" in link else "relay"
            endpoint = link[endpoint_key]
            if not isinstance(endpoint, str):
                raise ValueError(f"links.{name}.{endpoint_key} must be a string")
            transport = link.get("transport", "relay")
            if transport not in ("relay", "derp", "auto"):
                raise ValueError(f"links.{name}.transport must be relay, derp or auto")
            direct_only = link.get("direct_only", False)
            if type(direct_only) is not bool or (direct_only and transport != "derp"):
                raise ValueError(f"links.{name}.direct_only needs transport derp")
            if "password_file" not in link and transport == "relay":
                raise ValueError(f"links.{name}.password_file is required for the relay transport")
            password_file = (_file(link["password_file"], base, f"links.{name}.password_file")
                             if "password_file" in link else None)
            links[name] = RelayLink(
                LinkBudget(**{key: link[key] for key in budget_fields}), endpoint, password_file,
                transport, direct_only,
            )
        has_direct = any(link.direct_only for link in links.values())
        has_relay = any(not link.direct_only for link in links.values())
        # The installer ships the direct-only Croc (#89) beside upstream Croc,
        # so direct_only links work without naming it in the config (#9). A
        # direct-only Node whose croc.executable already names the patched
        # binary keeps that path, as the config contract allows.
        if (has_direct and direct_executable is None and bundled_direct_croc is not None
                and (executable is None or has_relay)):
            direct_executable = local_absolute_path(bundled_direct_croc, "bundled direct-only Croc executable")
        if executable is None and (has_relay or (has_direct and direct_executable is None)):
            if bundled_croc is None:
                raise ValueError("Configured links require croc.executable")
            executable = local_absolute_path(bundled_croc, "bundled Croc executable")
        if has_direct and has_relay and (direct_executable is None or direct_executable == executable):
            raise ValueError("Mixed links require a separate croc.direct_only_executable")
        return cls(url, ca_file, display_name, rx_slots, tx_slots, download_dir, max_source_bytes,
                   executable, MappingProxyType(links), direct_executable)

    def budgets(self) -> dict[str, LinkBudget]:
        return {name: link.budget for name, link in self.links.items()}

    def relay_links(self) -> frozenset[str]:
        return frozenset(name for name, link in self.links.items() if not link.direct_only)

    def croc_adapters(self, work_root: Path, *, measure_routes=False) -> Callable[[str], object | None]:
        """Build a lazy factory that returns one verified CrocAdapter per link."""
        from .transport import CrocAdapter, RelayProfile

        cache: dict[str, object] = {}

        def adapter(link_name: str):
            if link_name in cache:
                return cache[link_name]
            link = self.links.get(link_name)
            if link is None:
                return None
            executable = self.croc_executable
            if (link.direct_only or measure_routes) and self.direct_only_executable is not None:
                executable = self.direct_only_executable
            if executable is None:
                return None
            password = (link.password_file.read_text(encoding="utf-8").strip()
                        if link.password_file is not None else None)
            budget = link.budget
            profile = RelayProfile(link.endpoint, password, budget.min_goodput_bps, budget.setup_ms,
                                   budget.verify_commit_ms, budget.margin_ms,
                                   transport=link.transport, direct_only=link.direct_only,
                                   public_relay=link.public_relay)
            work_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            cache[link_name] = CrocAdapter(executable, work_root, profile, measure_route=measure_routes)
            return cache[link_name]

        return adapter


def _fields(value: object, required: set[str], optional: set[str] | None, name: str) -> None:
    if not isinstance(value, dict) or not required <= value.keys() or (
        optional is not None and not value.keys() <= required | optional
    ):
        raise ValueError(f"Invalid fields in {name}")


def _count(value: object, name: str) -> int:
    if type(value) is not int or not 0 <= value <= 64:
        raise ValueError(f"{name} must be an integer between 0 and 64")
    return value


def _file(value: object, base: Path, name: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a path")
    path = Path(value)
    return local_absolute_path(path if path.is_absolute() else (base / path).resolve(), name)


@dataclass(frozen=True)
class Credentials:
    device_id: str
    device_token: str = field(repr=False)
    display_name: str


def load_credentials(data_dir: Path) -> Credentials | None:
    path = Path(data_dir) / CREDENTIALS_NAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (
        not isinstance(raw, dict) or raw.keys() != {"device_id", "device_token", "display_name"}
        or not isinstance(raw["device_id"], str) or not _UUID4.fullmatch(raw["device_id"])
        or not isinstance(raw["device_token"], str) or not _TOKEN.fullmatch(raw["device_token"])
        or not isinstance(raw["display_name"], str)
    ):
        raise ValueError("Stored controller credentials are invalid")
    return Credentials(raw["device_id"], raw["device_token"], raw["display_name"])


def save_credentials(data_dir: Path, credentials: Credentials) -> None:
    """Write the device token to a file only the Node's account can read."""
    path = Path(data_dir) / CREDENTIALS_NAME
    temporary = path.with_suffix(".part")
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump({"device_id": credentials.device_id, "device_token": credentials.device_token,
                   "display_name": credentials.display_name}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
