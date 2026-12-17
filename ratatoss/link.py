"""Start and drive the ``ratatoss-link`` control-channel sidecar (ADR 0004 §2).

The sidecar holds the Node's Tailcat keys, runs a listener pinned to the Node's
DERP home region that admits only allowed dial keys, and forwards TCP between
loopback and the WireGuard tunnel. This module launches it with the keys on
stdin (never on the command line), waits for its ready line and talks to its
loopback API with a per-launch bearer token. Only control traffic uses the
sidecar; file data stays on Croc direct-only (ADR 0003).
"""

import base64
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import re
import secrets
import socket
import subprocess
import threading
import time
from pathlib import Path

from .identity import DeviceIdentity, pin_derp_home_region

LINK_VERSION = "1.0.0-ratatoss.1"
# Reproducible build of packaging/croc-direct (cmd/ratatoss-link), first pinned for #98 PR 2.
LINK_WINDOWS_X64_SHA256 = "3da1b27523e1c1df4f5b999b9298637a5f1ae478d4a683e4b04e48f03a94ad66"
LINK_EXECUTABLE = "ratatoss-link.exe" if os.name == "nt" else "ratatoss-link"
DERP_MAP_CACHE_NAME = "link-derpmap.json"
DERP_MAP_URL = "https://tailcat.dev/derpmap.json"
READY_TIMEOUT_S = 45.0
PICK_REGION_TIMEOUT_S = 45.0
API_TIMEOUT_S = 10.0
STOP_TIMEOUT_S = 5.0
_PUBLIC = re.compile(r"nodekey:[0-9a-f]{64}")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# Windows Nodes run only the pinned sidecar build.
_REQUIRE_PIN = os.name == "nt"


class LinkError(RuntimeError):
    """The sidecar is missing, untrusted, failed to start or refused a request."""


def _derp_endpoints(cache_path: Path, region_id: int) -> list[tuple]:
    """Read numeric relay addresses from the same cached map the sidecar uses."""
    try:
        with cache_path.open("rb") as stream:
            raw = stream.read(2 * 1024**2 + 1)
        if len(raw) > 2 * 1024**2:
            return []
        entry = json.loads(raw)[DERP_MAP_URL]
        nodes = json.loads(base64.b64decode(entry["data"], validate=True))["Regions"][str(region_id)]["Nodes"]
        endpoints = []
        for node in nodes:
            if node.get("STUNOnly"):
                continue
            port = node.get("DERPPort") or 443
            if type(port) is not int or not 0 < port < 65536:
                return []
            for field, family, address_type in (
                ("IPv4", socket.AF_INET, ipaddress.IPv4Address),
                ("IPv6", socket.AF_INET6, ipaddress.IPv6Address),
            ):
                address = node.get(field)
                if address == "none":
                    continue
                # An omitted address may be resolved by Tailcat over DNS.
                # Numeric probes cannot rule out that alternative.
                if not address:
                    return []
                endpoints.append((family, (str(address_type(address)), port)))
        return endpoints
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return []


def _derp_unreachable(cache_path: Path, region_id: int) -> bool:
    """Check TCP only after a control failure, with one bounded probe budget."""
    endpoints = _derp_endpoints(cache_path, region_id)
    if not endpoints:
        return False
    timeout = 1.0 / len(endpoints)
    for family, address in endpoints:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as connection:
                connection.settimeout(timeout)
                connection.connect(address)
                return False
        except OSError:
            continue
    return True


def sha256_file(path: Path) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_link_executable(executable: Path, *, expected_sha256: str | None = None) -> str:
    """Check the binary's pin and version; return its SHA-256.

    Windows Nodes run only the release build pinned in LINK_WINDOWS_X64_SHA256,
    whatever the caller passes. On other platforms (lab and development builds)
    ``expected_sha256`` pins a self-built binary; without it only the version
    is checked.
    """
    executable = Path(executable)
    if _REQUIRE_PIN:
        if not LINK_WINDOWS_X64_SHA256:
            raise LinkError("LINK_NOT_PINNED")
        if expected_sha256 is not None and expected_sha256 != LINK_WINDOWS_X64_SHA256:
            raise LinkError("LINK_PIN_OVERRIDE_REFUSED")
        expected_sha256 = LINK_WINDOWS_X64_SHA256
    try:
        digest = sha256_file(executable)
    except OSError:
        raise LinkError("LINK_MISSING") from None
    if expected_sha256 is not None and digest != expected_sha256:
        raise LinkError("LINK_DIGEST_MISMATCH")
    try:
        result = subprocess.run([str(executable), "--version"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=_NO_WINDOW, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise LinkError("LINK_PROBE_FAILED") from None
    if result.returncode or result.stdout.decode("utf-8", "replace").strip() != f"ratatoss-link version {LINK_VERSION}":
        raise LinkError("LINK_VERSION_MISMATCH")
    return digest


def pick_region(executable: Path, cache_path: Path, *, timeout: float = PICK_REGION_TIMEOUT_S,
                expected_sha256: str | None = None) -> int:
    """Verify the sidecar, measure DERP latency once and return the nearest region ID."""
    verify_link_executable(executable, expected_sha256=expected_sha256)
    try:
        result = subprocess.run([str(executable), "pick-region", "--derp-map-cache", str(cache_path)],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=_NO_WINDOW, timeout=timeout)
        region = json.loads(result.stdout)["region_id"] if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        region = None
    if type(region) is not int or region <= 0:
        raise LinkError("LINK_REGION_UNAVAILABLE")
    return region


def ensure_derp_home_region(data_dir: Path, identity: DeviceIdentity, executable: Path, *,
                            expected_sha256: str | None = None) -> DeviceIdentity:
    """Pin the DERP home region on first use; a pinned region never changes here."""
    if identity.derp_home_region is not None:
        return identity
    region = pick_region(executable, Path(data_dir) / DERP_MAP_CACHE_NAME, expected_sha256=expected_sha256)
    return pin_derp_home_region(data_dir, region)


class LinkSidecar:
    """One running ``ratatoss-link serve`` process owned by this Node.

    ``start`` verifies the executable (pin and version, see
    ``verify_link_executable``) before it runs it and hands it the private keys.
    """

    def __init__(self, executable: Path, identity: DeviceIdentity, data_dir: Path, *,
                 ready_timeout: float = READY_TIMEOUT_S, stderr_path: Path | None = None,
                 env: dict[str, str] | None = None, expected_sha256: str | None = None):
        if identity.derp_home_region is None:
            raise LinkError("LINK_REGION_NOT_PINNED")
        self.executable = Path(executable)
        self.identity = identity
        self.cache_path = Path(data_dir) / DERP_MAP_CACHE_NAME
        self.ready_timeout = ready_timeout
        self.stderr_path = stderr_path
        self.env = env
        self.expected_sha256 = expected_sha256
        self.process: subprocess.Popen | None = None
        self.api_port: int | None = None
        self._token = ""
        self._derp_checks: dict[int, tuple[float, bool]] = {}

    def __enter__(self) -> "LinkSidecar":
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()

    def start(self) -> dict:
        if self.process is not None:
            raise LinkError("LINK_ALREADY_STARTED")
        verify_link_executable(self.executable, expected_sha256=self.expected_sha256)
        self._token = secrets.token_hex(32)
        config = json.dumps({"listen_key": self.identity.listen_private, "dial_key": self.identity.dial_private,
                             "region_id": self.identity.derp_home_region, "api_token": self._token})
        stderr = self.stderr_path.open("ab") if self.stderr_path is not None else subprocess.DEVNULL
        try:
            self.process = subprocess.Popen(
                [str(self.executable), "serve", "--derp-map-cache", str(self.cache_path)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr, creationflags=_NO_WINDOW,
                env=self.env,
            )
        except OSError:
            raise LinkError("LINK_START_FAILED") from None
        finally:
            if stderr is not subprocess.DEVNULL:
                stderr.close()
        try:
            # stdin stays open: the sidecar exits when this Node goes away.
            self.process.stdin.write(config.encode("utf-8") + b"\n")
            self.process.stdin.flush()
            ready = self._read_ready()
        except BaseException:
            self.stop()
            raise
        return ready

    def _read_ready(self) -> dict:
        lines: queue.Queue = queue.Queue()
        stdout = self.process.stdout
        threading.Thread(target=lambda: lines.put(stdout.readline()), daemon=True).start()
        try:
            line = lines.get(timeout=self.ready_timeout)
        except queue.Empty:
            raise LinkError("LINK_START_TIMEOUT") from None
        try:
            ready = json.loads(line)
            host, _, port = ready["api"].rpartition(":")
            valid = (host == "127.0.0.1" and port.isdigit() and 0 < int(port) < 65536
                     and ready["listen_public"] == self.identity.listen_public
                     and ready["dial_public"] == self.identity.dial_public
                     and ready["region_id"] == self.identity.derp_home_region
                     and ready["version"] == LINK_VERSION)
        except (ValueError, KeyError, TypeError, AttributeError):
            valid = False
        if not valid:
            raise LinkError("LINK_START_FAILED")
        self.api_port = int(port)
        return ready

    def _request(self, method: str, path: str, body: dict | None = None):
        if self.process is None or self.api_port is None:
            raise LinkError("LINK_NOT_RUNNING")
        connection = http.client.HTTPConnection("127.0.0.1", self.api_port, timeout=API_TIMEOUT_S)
        headers = {"Authorization": f"Bearer {self._token}"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            data = response.read()
        except OSError:
            raise LinkError("LINK_UNREACHABLE") from None
        finally:
            connection.close()
        if response.status >= 400:
            try:
                message = json.loads(data)["error"]
            except (ValueError, KeyError, TypeError):
                message = f"HTTP {response.status}"
            raise LinkError(f"LINK_REFUSED: {message}")
        return json.loads(data) if data else None

    def status(self) -> dict:
        return self._request("GET", "/v1/status")

    def derp_unreachable(self, region_id: int) -> bool:
        checked, unreachable = self._derp_checks.get(region_id, (-float("inf"), False))
        if time.monotonic() - checked >= 5:
            unreachable = _derp_unreachable(self.cache_path, region_id)
            self._derp_checks[region_id] = (time.monotonic(), unreachable)
        return unreachable

    def set_allowed(self, dial_keys) -> None:
        """Replace the dial keys this Node's listener admits."""
        keys = sorted(set(dial_keys))
        for k in keys:
            if not _PUBLIC.fullmatch(k):
                raise ValueError("dial keys must be nodekey: followed by 64 lowercase hex digits")
        self._request("PUT", "/v1/allowed", {"keys": keys})

    def set_services(self, ports: dict[int, int]) -> None:
        """Map tunnel ports to TCP ports on 127.0.0.1 of this machine."""
        self._request("PUT", "/v1/services",
                      {"ports": {str(tunnel): f"127.0.0.1:{local}" for tunnel, local in ports.items()}})

    def dial(self, peer_listen_public: str, region_id: int, port: int) -> tuple[str, int]:
        """Return a loopback address that forwards to ``port`` on the peer's listener."""
        if not _PUBLIC.fullmatch(peer_listen_public):
            raise ValueError("peer key must be nodekey: followed by 64 lowercase hex digits")
        local = self._request("POST", "/v1/dials", {"peer": peer_listen_public, "region_id": region_id,
                                                    "port": port})["local"]
        host, _, local_port = local.rpartition(":")
        if host != "127.0.0.1":
            raise LinkError("LINK_START_FAILED")
        return host, int(local_port)

    def close_dials(self, peer_listen_public: str) -> None:
        if not _PUBLIC.fullmatch(peer_listen_public):
            raise ValueError("peer key must be nodekey: followed by 64 lowercase hex digits")
        self._request("DELETE", f"/v1/dials?peer={peer_listen_public}")

    def stop(self) -> int | None:
        process, self.process = self.process, None
        if process is None:
            return None
        if self.api_port is not None and process.poll() is None:
            try:
                connection = http.client.HTTPConnection("127.0.0.1", self.api_port, timeout=2)
                connection.request("POST", "/v1/shutdown", headers={"Authorization": f"Bearer {self._token}"})
                connection.getresponse().read()
                connection.close()
            except OSError:
                pass
        self.api_port = None
        self._token = ""
        # EOF on stdin also tells the sidecar to exit. Stdout is closed only after
        # the process is gone: a startup reader may still block in readline().
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            code = process.wait(timeout=STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            process.kill()
            code = process.wait()
        try:
            process.stdout.close()
        except OSError:
            pass
        return code
