"""Load controller topology and lease budgets from an operator-owned TOML file."""

import os
import stat
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from hashlib import sha256
from math import ceil, floor
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import MappingProxyType

from ..manifest import decode_manifest_object
from ..plars_cooldown import CooldownConfig
from ..plars_telemetry import RouteEstimate, RouteKey, RouteTelemetry, TelemetryConfig, TransferSample
from .leases import LeaseProfile
from .registry import is_uuid4
from .schedule import FixedSchedule

DEFAULT_MAX_MANIFEST_BYTES = 4 * 1024**2
DEFAULT_MAX_TARGETS = 32
PathMetadata = tuple[bool, tuple[str, ...]]


@dataclass(frozen=True)
class PlarsConfig:
    telemetry: RouteTelemetry
    cooldown: CooldownConfig
    bottlenecks: Mapping[str, int]
    paths: Mapping[tuple[str, str, str], PathMetadata]
    tolerance_ms: int
    starvation_ms: int
    decision_log: Path
    mode: str
    min_samples: int | None
    sample_digest: str | None
    path_resolver: Callable[[str, str, str], PathMetadata] | None = None
    link_estimates: Mapping[str, RouteEstimate] = field(default_factory=dict)
    adaptive_sessions: bool = False


@dataclass(frozen=True)
class ControllerConfig:
    schedule: FixedSchedule
    lease_profiles: Mapping[str, LeaseProfile]
    max_manifest_bytes: int = DEFAULT_MAX_MANIFEST_BYTES
    max_targets: int = DEFAULT_MAX_TARGETS
    plars: PlarsConfig | None = None

    @classmethod
    def load(cls, path: Path) -> "ControllerConfig":
        with path.open("rb") as stream:
            config = tomllib.load(stream)
        _fields(
            config, {"max_sessions", "links", "routes"},
            {"max_manifest_bytes", "max_targets", "lan_peers", "fallbacks", "plars"},
            "controller",
        )
        slots, profiles, relay_links = _links(config["links"], path.parent)
        routes, relay_routes = _routes(config["routes"], slots, plars="plars" in config)
        if not set(relay_routes.values()) <= relay_links:
            raise ValueError("A route relay_link must not be a direct_only link")
        lan = _ids(config["lan_peers"], "lan_peers") if "lan_peers" in config else None
        if lan is not None and len(lan) != 2:
            raise ValueError("lan_peers must contain two distinct device IDs")
        raw_fallbacks = config.get("fallbacks", {})
        _fields(raw_fallbacks, set(), None, "fallbacks")
        fallbacks = {}
        for target, raw_devices in raw_fallbacks.items():
            if not is_uuid4(target):
                raise ValueError("fallbacks must use device UUIDs as keys")
            devices = _ids(raw_devices, "fallbacks")
            if target in devices or any((device, target) not in routes for device in devices):
                raise ValueError("Each fallback must have a configured route to its target")
            fallbacks[target] = devices

        schedule = FixedSchedule(
            routes=MappingProxyType(routes),
            link_slots=MappingProxyType(slots),
            max_sessions=_positive(config["max_sessions"], "max_sessions"),
            lan_peers=(lan[0], lan[1]) if lan else None,
            fallbacks=MappingProxyType(fallbacks),
            relay_links=frozenset(relay_links),
            relay_routes=MappingProxyType(relay_routes),
            plars_mode=config["plars"].get("mode") if isinstance(config.get("plars"), dict) else None,
        )
        plars = None
        if "plars" in config:
            plars = _plars(config["plars"], config["routes"], schedule, profiles, path.parent)
            adjusted = {}
            for (source, target, link), (_, resources) in plars.paths.items():
                kind = "relay" if link in schedule.relay_links else "direct"
                estimate = plars.telemetry.estimate(source, target, kind)
                profile = profiles[link]
                adjusted[source, target, link] = replace(
                    profile,
                    min_goodput_bps=min([profile.min_goodput_bps, max(1, floor(estimate.goodput_bps)),
                                         *(plars.bottlenecks[name] for name in resources)]),
                    setup_budget_ms=max(profile.setup_budget_ms, ceil(estimate.setup_ms)),
                )
            schedule = replace(schedule, plars_route_budgets=MappingProxyType(adjusted))
        return cls(
            schedule, MappingProxyType(profiles),
            _positive(config.get("max_manifest_bytes", DEFAULT_MAX_MANIFEST_BYTES), "max_manifest_bytes"),
            _positive(config.get("max_targets", DEFAULT_MAX_TARGETS), "max_targets"),
            plars,
        )


def _fields(value: object, required: set[str], optional: set[str] | None, name: str) -> None:
    if not isinstance(value, dict) or not required <= value.keys() or (
        optional is not None and not value.keys() <= required | optional
    ):
        raise ValueError(f"Invalid fields in {name}")


def _positive(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _ids(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(is_uuid4(item) for item in value) or len(set(value)) != len(value):
        raise ValueError(f"{name} must contain distinct device UUIDs")
    return tuple(value)


def _links(links: object, parent: Path) -> tuple[dict[str, int], dict[str, LeaseProfile], set[str]]:
    _fields(links, set(), None, "links")
    slots, profiles, relay_links = {}, {}, set()
    for name, link in links.items():
        if not name or not name.isascii() or not all(char.isalnum() or char in "-_" for char in name):
            raise ValueError("Link names must consist of ASCII letters, digits, hyphens or underscores")
        _fields(link, {"max_sessions"}, {"budget", "benchmark", "direct_only"}, "link")
        slots[name] = _positive(link["max_sessions"], "link max_sessions")
        if type(link.get("direct_only", False)) is not bool:
            raise ValueError("link direct_only must be true or false")
        # ADR 0003: a Croc link may carry file data through a relay unless both
        # Nodes run the direct-only profile on it, so relay is the default.
        if not link.get("direct_only", False):
            relay_links.add(name)
        if "budget" in link and "benchmark" in link:
            raise ValueError("Specify a single budget source per link")
        if "budget" in link:
            profiles[name] = _budget(link["budget"])
        if "benchmark" in link:
            reference = link["benchmark"]
            _fields(reference, {"path", "profile"}, set(), "benchmark")
            if not isinstance(reference["path"], str) or not isinstance(reference["profile"], str):
                raise ValueError("Benchmark path and profile must be strings")
            benchmark = decode_manifest_object((parent / reference["path"]).read_bytes())
            available = benchmark.get("profiles")
            if not isinstance(available, dict) or reference["profile"] not in available:
                raise ValueError("Benchmark profile is unavailable")
            profiles[name] = _budget(available[reference["profile"]], measured=True)
    return slots, profiles, relay_links


def _budget(value: object, *, measured: bool = False) -> LeaseProfile:
    fields = {"min_goodput_bps", "setup_budget_ms", "verify_commit_ms", "margin_ms",
              "lease_ms", "adapter_timeout_ms"}
    _fields(value, fields, {"basis"} if measured else set(), "lease budget")
    return LeaseProfile(**{field: value[field] for field in fields})


def _routes(entries: object, slots: Mapping[str, int], *, plars: bool = False
            ) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], str]]:
    if not isinstance(entries, list):
        raise ValueError("routes must be an array of tables")
    result, relay = {}, {}
    for route in entries:
        optional = {"relay_link"}
        if plars:
            optional.update({"resources", "wan", "relay_resources", "relay_wan"})
        _fields(route, {"source", "target", "link"}, optional, "route")
        source, target = _ids([route["source"], route["target"]], "route")
        link = route["link"]
        if not isinstance(link, str) or link not in slots:
            raise ValueError("Route refers to an unknown link")
        if (source, target) in result:
            raise ValueError("Duplicate route")
        result[source, target] = link
        if "relay_link" in route:
            fallback = route["relay_link"]
            if not isinstance(fallback, str) or fallback not in slots or fallback == link:
                raise ValueError("Route relay_link must name another configured link")
            relay[source, target] = fallback
    return result, relay


def _plars(value: object, entries: list[dict], schedule: FixedSchedule,
           profiles: Mapping[str, LeaseProfile], parent: Path) -> PlarsConfig:
    settings, limits = _plars_settings(value, parent)
    paths, estimates = {}, {}
    for entry in entries:
        for prefix in ("", "relay_"):
            link = entry.get(f"{prefix}link")
            if link is None:
                if any(f"{prefix}{key}" in entry for key in ("wan", "resources")):
                    raise ValueError("Route metadata requires a link")
                continue
            wan, resources = _path_metadata(entry, prefix, limits, wan_default=link in schedule.relay_links)
            profile = profiles.get(link)
            if profile is None:
                raise ValueError("Every PLARS route link requires a lease budget")
            pair = entry["source"], entry["target"]
            kind = "relay" if link in schedule.relay_links else "direct"
            paths[*pair, link] = wan, resources
            # When a legacy relay-only primary also defines a relay fallback,
            # only the explicit fallback can be selected by FixedSchedule.
            if not prefix and kind == "relay" and "relay_link" in entry:
                continue
            estimates[RouteKey(*pair, kind)] = RouteEstimate(
                profile.setup_budget_ms, profile.min_goodput_bps,
            )
    if not estimates:
        raise ValueError("PLARS requires at least one route")
    telemetry = RouteTelemetry(TelemetryConfig(value["alpha"], next(iter(estimates.values())), estimates))
    digest = None
    if "samples" in value:
        telemetry, digest = _plars_samples(value["samples"], parent, telemetry)
    return PlarsConfig(telemetry, paths=MappingProxyType(paths), sample_digest=digest, **settings)


def _plars_settings(value, parent: Path, *, embedded: bool = False):
    _fields(value, {"alpha", "tolerance_ms", "starvation_ms", "cooldown_ms", "min_gain_ms",
                    "min_gain_permille", "decision_log", "mode", "bottlenecks"},
            {"min_samples", "adaptive_sessions"} if embedded else {"min_samples", "samples"}, "plars")
    mode = value["mode"]
    if mode not in ("direct", "gateway", "swarm", "auto"):
        raise ValueError("PLARS mode must be direct, gateway, swarm or auto")
    min_samples = value.get("min_samples")
    if min_samples is not None or mode == "auto":
        _positive(min_samples, "plars min_samples")
    decision_log = value["decision_log"]
    if not isinstance(decision_log, str) or not decision_log:
        raise ValueError("PLARS decision_log must be a non-empty path")
    if "\0" in decision_log:
        # Reject before resolve(): some platforms and Python versions stat the path and
        # fail with an OS error that would hide this configuration error.
        raise ValueError("PLARS decision_log must not contain a NUL character")
    tolerance = value["tolerance_ms"]
    if type(tolerance) is not int or tolerance < 0:
        raise ValueError("PLARS tolerance_ms must be a non-negative integer")
    raw_limits = value["bottlenecks"]
    _fields(raw_limits, set(), None, "plars bottlenecks")
    limits = {name: _positive(rate, "bottleneck bps") for name, rate in raw_limits.items()}
    if "" in limits:
        raise ValueError("Bottleneck names must be non-empty")
    cooldown = CooldownConfig(value["cooldown_ms"], value["min_gain_ms"], value["min_gain_permille"])
    return dict(cooldown=cooldown, bottlenecks=MappingProxyType(limits), tolerance_ms=tolerance,
                starvation_ms=_positive(value["starvation_ms"], "plars starvation_ms"),
                decision_log=(parent / decision_log).resolve(), mode=mode, min_samples=min_samples), limits


def _path_metadata(entry, prefix: str, limits, *, wan_default: bool = False):
    resources = entry.get(f"{prefix}resources", [])
    wan = entry.get(f"{prefix}wan", wan_default)
    if (type(wan) is not bool or not isinstance(resources, list)
            or not all(isinstance(name, str) and name in limits for name in resources)
            or len(set(resources)) != len(resources)):
        raise ValueError("Invalid PLARS route resource metadata")
    return wan, tuple(resources)


# Sender-side median measured on the two-host LAN in #153.
EMBEDDED_SETUP_MS = 8_520


def default_embedded_plars(root: Path, profiles: Mapping[str, LeaseProfile]):
    """Use conservative estimates until a paired transfer measures its route."""
    if "direct" not in profiles:
        return None
    estimates = {link: RouteEstimate(EMBEDDED_SETUP_MS, profile.min_goodput_bps)
                 for link, profile in profiles.items()}
    policy = PlarsConfig(
        telemetry=RouteTelemetry(TelemetryConfig(0.25, estimates["direct"])),
        cooldown=CooldownConfig(cooldown_ms=10_000, min_gain_ms=2_000, min_gain_permille=100),
        bottlenecks={link: 1_000_000_000 for link in profiles}, paths={},
        tolerance_ms=100, starvation_ms=30_000, decision_log=root / "plars.jsonl",
        mode="swarm", min_samples=None, sample_digest=None,
        path_resolver=lambda _source, _target, link: (True, (link,)),
        link_estimates=estimates, adaptive_sessions=True,
    )
    return 4, {link: 4 for link in profiles}, policy


def load_embedded_plars(path: Path, profiles: Mapping[str, LeaseProfile], origin: str
                        ) -> tuple[int, Mapping[str, int], PlarsConfig] | None:
    """Load role-based PLARS routes for the locally owned controller."""
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        return None
    _fields(config, {"max_sessions", "links", "plars"}, set(), "embedded PLARS")
    settings, limits = _plars_settings(config["plars"], path.parent, embedded=True)
    settings["decision_log"] = _embedded_log(config["plars"]["decision_log"], path.parent)
    if settings["mode"] == "auto":
        # Nothing feeds route samples to the embedded controller, so auto would
        # stay on its initial mode forever. Lock a configured mode instead.
        raise ValueError("Embedded PLARS mode auto needs route samples; use direct, gateway or swarm")
    # Grouped sessions and measured forwarding match the installer's default.
    # Measured forwarding moves work from the origin to peers, which a fixed
    # direct or gateway baseline must not do, so only swarm may enable it.
    swarm = settings["mode"] == "swarm"
    adaptive = config["plars"].get("adaptive_sessions", swarm)
    if type(adaptive) is not bool:
        raise ValueError("PLARS adaptive_sessions must be true or false")
    if adaptive and not swarm:
        raise ValueError("PLARS adaptive_sessions requires mode swarm")
    links = config["links"]
    _fields(links, {"direct"}, {"relay"}, "embedded PLARS links")
    if links.keys() - profiles.keys():
        raise ValueError("Embedded PLARS links must use configured Node transport profiles")
    if profiles.keys() - links.keys():
        # Dropping a Node link (e.g. relay) would silently remove its fallback path.
        raise ValueError("Embedded PLARS profile must declare every Node transport link")
    templates, estimates, slots = {}, {}, {}
    for link, entry in links.items():
        _fields(entry, {"max_sessions", "origin_resources", "origin_wan", "peer_resources", "peer_wan"},
                set(), "embedded PLARS link")
        slots[link] = _positive(entry["max_sessions"], "link max_sessions")
        for role in ("origin_", "peer_"):
            templates[link, role] = _path_metadata(entry, role, limits)
        profile = profiles[link]
        estimates[link] = RouteEstimate(profile.setup_budget_ms, profile.min_goodput_bps)

    def path_metadata(source: str, _target: str, link: str) -> PathMetadata:
        return templates[link, "origin_" if source == origin else "peer_"]

    telemetry = RouteTelemetry(TelemetryConfig(config["plars"]["alpha"], estimates["direct"]))
    policy = PlarsConfig(telemetry, paths=MappingProxyType({}), sample_digest=None,
                         path_resolver=path_metadata, link_estimates=MappingProxyType(estimates),
                         adaptive_sessions=adaptive, **settings)
    return _positive(config["max_sessions"], "max_sessions"), MappingProxyType(slots), policy


_WINDOWS_FORBIDDEN = frozenset('<>:"|?*')
_WINDOWS_DEVICES = frozenset({"CON", "PRN", "AUX", "NUL",
                              *(f"{name}{digit}" for name in ("COM", "LPT")
                                for digit in "123456789¹²³")})


def _portable_name(raw: str) -> None:
    """Reject names a Windows Node cannot create, so one profile means the same on every Node."""
    for part in PureWindowsPath(raw).parts:
        if (any(char in _WINDOWS_FORBIDDEN or ord(char) < 32 for char in part)
                or part.endswith((".", " "))
                or part.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_DEVICES):
            raise ValueError("Embedded PLARS decision_log must use plain file names that every platform accepts")


def _no_links_below(base: Path, parts: tuple[str, ...]) -> None:
    """Refuse a symlink or reparse point (junction) at any step of the path under the data directory."""
    current = base
    for part in parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return
        except OSError:
            raise ValueError("Embedded PLARS decision_log could not be checked") from None
        # Windows symlink and mount point (junction) reparse tags; cloud placeholders are not links.
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) in (0xA000000C, 0xA0000003):
            raise ValueError("Embedded PLARS decision_log must not pass through a link")


def _embedded_log(raw: str, parent: Path) -> Path:
    """Keep the decision log a relative path inside the Node data directory."""
    if ("\0" in raw or PureWindowsPath(raw).anchor or PurePosixPath(raw).is_absolute()
            or ".." in PureWindowsPath(raw).parts):
        raise ValueError("Embedded PLARS decision_log must be a relative path inside the data directory")
    _portable_name(raw)
    base = parent.resolve()
    _no_links_below(base, PureWindowsPath(raw).parts)
    resolved = (base / raw).resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise ValueError("Embedded PLARS decision_log must be a relative path inside the data directory")
    # Node state lives in .json/.toml/.db files: a log may only be a .jsonl file, so appended
    # decisions can never corrupt credentials, configuration or the store.
    if resolved.suffix.lower() != ".jsonl":
        raise ValueError("Embedded PLARS decision_log must name a .jsonl file")
    # Nested logs live only under "logs/", so creating parent directories can never shadow a
    # Node state file (a fresh node's database) or write into a directory the Node manages.
    parts = resolved.relative_to(base).parts
    if len(parts) > 1 and parts[0].lower() != "logs":
        raise ValueError('Embedded PLARS decision_log must be a file name or a path under "logs/"')
    # A hard link or reparse point would append decisions into another file.
    try:
        info = os.lstat(resolved)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Embedded PLARS decision_log must be a plain file, not a link")
    return resolved


def _plars_samples(reference: object, parent: Path,
                   telemetry: RouteTelemetry) -> tuple[RouteTelemetry, str]:
    _fields(reference, {"path", "sha256"}, set(), "plars samples")
    if not isinstance(reference["path"], str) or not reference["path"]:
        raise ValueError("PLARS sample path must be a non-empty string")
    # Match the LF-normalized evidence convention used by the preflight.
    payload = (parent / reference["path"]).read_bytes().replace(b"\r\n", b"\n")
    digest = sha256(payload).hexdigest()
    if digest != reference["sha256"]:
        raise ValueError("PLARS sample digest does not match")
    document = decode_manifest_object(payload)
    _fields(document, {"schema", "samples"}, set(), "PLARS sample file")
    if document["schema"] != "ratatoss.plars.byte-markers/v1" or not isinstance(document["samples"], list):
        raise ValueError("Unsupported PLARS sample format")
    required = {"source_id", "target_id", "path_kind", "verified", "payload_bytes", "start_ms",
                "first_byte_ms", "last_byte_ms"}
    for row in document["samples"]:
        _fields(row, required, set(), "PLARS sample")
        if (not is_uuid4(row["source_id"]) or not is_uuid4(row["target_id"])
                or row["path_kind"] not in ("direct", "relay", "unknown")):
            raise ValueError("Invalid PLARS sample route")
        if RouteKey(row["source_id"], row["target_id"], row["path_kind"]) not in telemetry.config.initial_by_route:
            # An unobserved path kind never updates an estimate for another path.
            continue
        telemetry = telemetry.observe(TransferSample(**row))
    return telemetry, digest
