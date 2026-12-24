import asyncio
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ratatoss import identity as identity_module
from ratatoss.__main__ import prepare_node
from ratatoss.app import create_app
from ratatoss.database import NODE_DATABASE_NAME
from ratatoss.identity import (
    IDENTITY_NAME,
    DeviceIdentity,
    IdentityError,
    load_or_create_identity,
    public_key_text,
    x25519,
)
from ratatoss.node_config import _UUID4
from ratatoss.settings import NodeSettings

CODE = re.compile(r"RTS-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}")
BASEPOINT = (9).to_bytes(32, "little")
# RFC 7748 §6.1. Alice's scalar clamped the way Tailscale's key.NewNode stores it.
ALICE = bytes.fromhex("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
ALICE_PUBLIC = "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a"
BOB = bytes.fromhex("5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb")
BOB_PUBLIC = "de9edb7d7b7dc1b4d35b61c2ece435373f8343c85b78674dadfc7e146f882b4f"


def clamped(scalar: bytes) -> bytes:
    value = bytearray(scalar)
    value[0] &= 248
    value[31] = (value[31] & 127) | 64
    return bytes(value)


def asgi_get(app, path: str, port: int):
    messages = []
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": [(b"host", f"127.0.0.1:{port}".encode())],
        "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", port),
    }

    async def run():
        # Like a real client: one request message, then a disconnect only after the response ends.
        requested = False
        finished = asyncio.Event()

        async def receive():
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await finished.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                finished.set()

        await app(scope, receive, send)

    asyncio.run(run())
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return messages[0]["status"], body


class X25519Tests(unittest.TestCase):
    def test_rfc_7748_vectors(self):
        self.assertEqual(
            x25519(bytes.fromhex("a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4"),
                   bytes.fromhex("e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c")).hex(),
            "c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552",
        )
        self.assertEqual(x25519(ALICE, BASEPOINT).hex(), ALICE_PUBLIC)
        self.assertEqual(x25519(BOB, BASEPOINT).hex(), BOB_PUBLIC)
        shared = "4a5d9d5ba4ce2de1728e3bf480350f25e07e21c947d19e3376f09b3c1e161742"
        self.assertEqual(x25519(ALICE, bytes.fromhex(BOB_PUBLIC)).hex(), shared)
        self.assertEqual(x25519(BOB, bytes.fromhex(ALICE_PUBLIC)).hex(), shared)
        k = u = BASEPOINT
        k, u = x25519(k, u), k
        self.assertEqual(k.hex(), "422c8e7a6227d7bca1350b3e2bb7279f7897b87bb6854b783c60e80311ae3079")

    def test_tailscale_key_text(self):
        self.assertEqual(public_key_text("privkey:" + clamped(ALICE).hex()), "nodekey:" + ALICE_PUBLIC)
        for bad in ("privkey:" + ALICE.hex(), "nodekey:" + clamped(ALICE).hex(), "privkey:" + "A" * 64, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                public_key_text(bad)


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())) / "node"

    def write(self, value):
        self.data.mkdir(parents=True, exist_ok=True)
        path = self.data / IDENTITY_NAME
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    def test_first_run_creates_identity_and_restart_keeps_it(self):
        first = load_or_create_identity(self.data)
        second = load_or_create_identity(self.data)
        self.assertEqual(first, second)
        self.assertRegex(first.listen_private, r"privkey:[0-9a-f]{64}")
        self.assertRegex(first.listen_public, r"nodekey:[0-9a-f]{64}")
        self.assertNotEqual(first.listen_public, first.dial_public)
        self.assertRegex(first.device_id, _UUID4)
        self.assertRegex(first.identity_code, CODE)
        self.assertEqual([path.name for path in self.data.iterdir()], [IDENTITY_NAME])
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE((self.data / IDENTITY_NAME).stat().st_mode), 0o600)

    def test_device_id_and_code_derive_from_the_listening_key(self):
        identity = DeviceIdentity.from_private_keys(
            "privkey:" + clamped(ALICE).hex(), "privkey:" + clamped(BOB).hex())
        digest = hashlib.sha256(bytes.fromhex(ALICE_PUBLIC)).digest()
        self.assertEqual(identity.dial_public, "nodekey:" + BOB_PUBLIC)
        self.assertEqual(identity.device_id.replace("-", "")[:12], digest[:6].hex())
        bits = format(int.from_bytes(digest[:8], "big") >> 4, "060b")
        symbols = "".join("0123456789ABCDEFGHJKMNPQRSTVWXYZ"[int(bits[i:i + 5], 2)] for i in range(0, 60, 5))
        self.assertEqual(identity.identity_code, f"RTS-{symbols[:4]}-{symbols[4:8]}-{symbols[8:]}")
        self.assertEqual(identity.public_view(), {"device_id": identity.device_id,
                                                  "identity_code": identity.identity_code})
        self.assertNotIn("privkey", repr(identity))

    def test_unreadable_identity_stops_without_replacing_the_file(self):
        good = load_or_create_identity(self.data)
        (self.data / IDENTITY_NAME).unlink()
        cases = [
            "{not json",
            {"format": 1, "listen_key": good.listen_private},
            {"format": 2, "listen_key": good.listen_private, "dial_key": good.dial_private},
            {"format": 1, "listen_key": "privkey:" + ALICE.hex(), "dial_key": good.dial_private},
            {"format": 1, "listen_key": good.listen_private, "dial_key": good.listen_private},
            {"format": True, "listen_key": good.listen_private, "dial_key": good.dial_private},
            {"format": 1, "listen_key": good.listen_private, "dial_key": good.dial_private, "derp_home_region": 0},
            {"format": 1, "listen_key": good.listen_private, "dial_key": good.dial_private, "extra": 1},
        ]
        for value in cases:
            with self.subTest(value=value):
                path = self.write(value)
                before = path.read_bytes()
                with self.assertRaisesRegex(IdentityError, "cannot be read") as raised:
                    load_or_create_identity(self.data)
                self.assertNotIn(good.listen_private.removeprefix("privkey:"), str(raised.exception))
                self.assertEqual(path.read_bytes(), before)

    def test_format_one_accepts_a_pinned_derp_region(self):
        good = load_or_create_identity(self.data)
        self.write({"format": 1, "listen_key": good.listen_private, "dial_key": good.dial_private,
                    "derp_home_region": 9})
        loaded = load_or_create_identity(self.data)
        self.assertEqual((loaded.device_id, loaded.derp_home_region), (good.device_id, 9))
        self.assertIsNone(good.derp_home_region)

    def test_filesystem_without_hard_links_still_creates_exclusively(self):
        with patch.object(identity_module.os, "link", side_effect=OSError(1, "no hard links")):
            created = load_or_create_identity(self.data)
        self.assertEqual(load_or_create_identity(self.data), created)
        self.assertEqual([path.name for path in self.data.iterdir()], [IDENTITY_NAME])

        rival = DeviceIdentity.from_private_keys("privkey:" + clamped(ALICE).hex(), "privkey:" + clamped(BOB).hex())
        (self.data / IDENTITY_NAME).unlink()
        real_write = identity_module._write_new

        def rival_first(path, content):
            if path.name == IDENTITY_NAME:
                self.write({"format": 1, "listen_key": rival.listen_private, "dial_key": rival.dial_private})
            return real_write(path, content)

        with (patch.object(identity_module.os, "link", side_effect=OSError(1, "no hard links")),
              patch.object(identity_module, "_write_new", side_effect=rival_first)):
            self.assertEqual(load_or_create_identity(self.data), rival)

    def test_stale_temporaries_from_a_crash_are_removed_on_load(self):
        load_or_create_identity(self.data)
        stale, fresh = (self.data / f".{IDENTITY_NAME}.{name}.part" for name in ("old", "new"))
        stale.write_text("x", encoding="utf-8")
        fresh.write_text("x", encoding="utf-8")
        os.utime(stale, (0, 0))
        load_or_create_identity(self.data)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())

    def test_concurrent_creation_keeps_the_first_identity(self):
        rival = DeviceIdentity.from_private_keys("privkey:" + clamped(ALICE).hex(), "privkey:" + clamped(BOB).hex())
        real_link = os.link

        def lose_race(source, destination):
            self.write({"format": 1, "listen_key": rival.listen_private, "dial_key": rival.dial_private})
            return real_link(source, destination)

        with patch.object(identity_module.os, "link", side_effect=lose_race):
            identity = load_or_create_identity(self.data)
        self.assertEqual(identity, rival)
        self.assertEqual([path.name for path in self.data.iterdir()], [IDENTITY_NAME])


class NodeIdentityStartupTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())) / "node"
        self.enterContext(patch.dict(os.environ, {"RATATOSS_NODE_CONFIG": ""}))

    def test_starter_node_serves_identity_without_private_keys(self):
        app = prepare_node(NodeSettings(8765, self.data), 8765)
        status, body = asgi_get(app, "/api/identity", 8765)
        stored = load_or_create_identity(self.data)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), stored.public_view())
        self.assertNotIn(b"privkey", body)
        self.assertNotIn(stored.dial_public.encode(), body)

        restarted = prepare_node(NodeSettings(8765, self.data), 8765)
        self.assertEqual(json.loads(asgi_get(restarted, "/api/identity", 8765)[1]), stored.public_view())

    def test_identity_endpoint_without_identity_reports_unavailable(self):
        status, body = asgi_get(create_app(8765), "/api/identity", 8765)
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["error"]["code"], "IDENTITY_UNAVAILABLE")

    def test_unreadable_identity_stops_startup_before_opening_the_database(self):
        self.data.mkdir(parents=True)
        path = self.data / IDENTITY_NAME
        path.write_text("{}", encoding="utf-8")
        with self.assertRaises(IdentityError):
            prepare_node(NodeSettings(8765, self.data), 8765)
        self.assertEqual(path.read_text(encoding="utf-8"), "{}")
        self.assertFalse((self.data / NODE_DATABASE_NAME).exists())

    @unittest.skipIf(sys.platform == "win32", "macOS launcher uses POSIX-only modules")
    def test_macos_launcher_explains_an_unreadable_identity(self):
        import importlib.util

        source = Path(__file__).resolve().parents[1] / "packaging" / "macos" / "launcher.py"
        if not source.is_file():
            self.skipTest("packaging sources are not shipped with the installed-package test copy")
        spec = importlib.util.spec_from_file_location("macos_launcher", source)
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        self.data.mkdir(parents=True)
        (self.data / IDENTITY_NAME).write_text("{}", encoding="utf-8")
        # The file log is covered by test_macos_launcher; keep it out of this shared logger.
        with patch.dict(os.environ, {"RATATOSS_NODE_DATA_DIR": str(self.data)}), \
                patch.object(launcher, "configure_file_log"):
            self.assertEqual(launcher.serve(-1), identity_module.EXIT_IDENTITY)

        class Stopped:
            def poll(self):
                return identity_module.EXIT_IDENTITY

        with self.assertRaisesRegex(RuntimeError, "device-identity.json"):
            launcher.wait_ready(1, Stopped())


if __name__ == "__main__":
    unittest.main()
