"""The Node side of the ratatoss-link sidecar, against a scripted stand-in.

The real sidecar is covered by packaging/croc-direct/link_e2e.py, which needs
the Go build and the public Tailcat DERP relays.
"""

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from ratatoss import identity as identity_module
from ratatoss import link as link_module
from ratatoss.identity import IDENTITY_NAME, IdentityError, load_or_create_identity, pin_derp_home_region
from ratatoss.link import (
    DERP_MAP_CACHE_NAME,
    LINK_VERSION,
    LinkError,
    LinkSidecar,
    ensure_derp_home_region,
    pick_region,
    verify_link_executable,
)

RECIPE = Path(__file__).resolve().parents[1] / "packaging" / "croc-direct" / "build.py"
LOCK_NAME = f".{IDENTITY_NAME}.lock"

# A stand-in for ratatoss-link: same commands, ready line and loopback API.
# FAKE_MODE in its environment selects a misbehaviour for one test.
FAKE = textwrap.dedent('''\
    import http.server, json, os, sys, threading
    mode = os.environ.get("FAKE_MODE", "")
    record = os.environ.get("FAKE_RECORD")
    args = sys.argv[1:]
    version = os.environ.get("FAKE_VERSION", "LINK_VERSION_PLACEHOLDER")
    if args == ["--version"]:
        print("ratatoss-link version " + ("0.0.0" if mode == "old" else version))
        sys.exit(0)
    if args[:1] == ["pick-region"]:
        if mode == "no-region":
            sys.exit(1)
        print(json.dumps({"region_id": 0 if mode == "zero-region" else 7, "region_code": "fake"}))
        sys.exit(0)
    assert args[:2] == ["serve", "--derp-map-cache"], args
    line = sys.stdin.readline()
    config = json.loads(line)
    if record:
        with open(record, "w") as out:
            json.dump({"argv": sys.argv, "config": config}, out)
    if mode == "hang":
        sys.stdin.read()
        sys.exit(0)
    if mode == "silent":
        import time
        while True:
            time.sleep(1)
    state = {"allowed": [], "services": {}, "dials": {}}
    token = "Bearer " + config["api_token"]
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def reply(self, code, body=None):
            data = b"" if body is None else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def body(self):
            return json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"null")
        def guard(self):
            if self.headers.get("Authorization") != token:
                self.reply(401, {"error": "missing or wrong API token"})
                return False
            return True
        def do_GET(self):
            if self.guard():
                self.reply(200, {"allowed": state["allowed"], "services": state["services"],
                                 "dials": state["dials"], "derp_regions": [config["region_id"]]})
        def do_PUT(self):
            if not self.guard():
                return
            body = self.body()
            if self.path == "/v1/allowed":
                if config_dial_public in body["keys"]:
                    return self.reply(400, {"error": "cannot allow this Node's own keys"})
                state["allowed"] = body["keys"]
            else:
                state["services"] = body["ports"]
            self.reply(200, {})
        def do_POST(self):
            if not self.guard():
                return
            if self.path == "/v1/shutdown":
                self.reply(202)
                done.set()
                return
            body = self.body()
            state["dials"][body["peer"]] = body
            self.reply(200, {"local": "127.0.0.1:4242"})
        def do_DELETE(self):
            if self.guard():
                state["dials"].pop(self.path.split("peer=")[1], None)
                self.reply(204)

    config_dial_public = os.environ["FAKE_DIAL_PUBLIC"]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ready = {"api": "127.0.0.1:%d" % server.server_address[1], "listen_public": os.environ["FAKE_LISTEN_PUBLIC"],
             "dial_public": config_dial_public, "region_id": config["region_id"], "version": version}
    if mode == "wrong-key":
        ready["listen_public"] = "nodekey:" + "0" * 64
    if mode == "remote-api":
        ready["api"] = "192.0.2.1:80"
    print(json.dumps(ready), flush=True)
    threading.Thread(target=lambda: (sys.stdin.read(), done.set()), daemon=True).start()
    done.wait()
    server.shutdown()
''')


@unittest.skipIf(os.name == "nt", "the stand-in sidecar is a script; Windows needs an .exe")
class LinkSidecarTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.executable = self.root / "ratatoss-link"
        self.executable.write_text(f"#!{sys.executable}\n{FAKE.replace('LINK_VERSION_PLACEHOLDER', LINK_VERSION)}",
                                   encoding="utf-8")
        self.executable.chmod(self.executable.stat().st_mode | stat.S_IXUSR)
        self.digest = hashlib.sha256(self.executable.read_bytes()).hexdigest()
        self.data = self.root / "data"
        load_or_create_identity(self.data)
        self.identity = pin_derp_home_region(self.data, 7)
        self.record = self.root / "record.json"
        self.env = {**os.environ, "FAKE_VERSION": LINK_VERSION, "FAKE_RECORD": str(self.record),
                    "FAKE_LISTEN_PUBLIC": self.identity.listen_public,
                    "FAKE_DIAL_PUBLIC": self.identity.dial_public}

    def sidecar(self, mode="", **kwargs):
        kwargs.setdefault("expected_sha256", self.digest)
        sidecar = LinkSidecar(self.executable, self.identity, self.data, env={**self.env, "FAKE_MODE": mode},
                              **kwargs)
        self.addCleanup(sidecar.stop)
        return sidecar

    def test_keys_go_on_stdin_never_on_the_command_line(self):
        sidecar = self.sidecar()
        ready = sidecar.start()
        self.assertEqual(ready["listen_public"], self.identity.listen_public)
        record = json.loads(self.record.read_text(encoding="utf-8"))
        argv = " ".join(record["argv"])
        self.assertNotIn("privkey:", argv)
        self.assertIn(str(self.data / DERP_MAP_CACHE_NAME), argv)
        self.assertEqual(record["config"]["listen_key"], self.identity.listen_private)
        self.assertEqual(record["config"]["dial_key"], self.identity.dial_private)
        self.assertEqual(record["config"]["region_id"], 7)
        self.assertRegex(record["config"]["api_token"], r"^[0-9a-f]{64}$")

    def test_api_calls_carry_the_launch_token(self):
        peer = "nodekey:" + "ab" * 32
        with self.sidecar() as sidecar:
            sidecar.set_allowed([peer, peer])
            sidecar.set_services({7000: 8443})
            self.assertEqual(sidecar.dial(peer, 7, 7000), ("127.0.0.1", 4242))
            status = sidecar.status()
            self.assertEqual(status["allowed"], [peer])
            self.assertEqual(status["services"], {"7000": "127.0.0.1:8443"})
            self.assertIn(peer, status["dials"])
            sidecar.close_dials(peer)
            self.assertEqual(sidecar.status()["dials"], {})
            sidecar._token = "0" * 64
            with self.assertRaisesRegex(LinkError, "LINK_REFUSED"):
                sidecar.status()

    def test_refusal_from_the_sidecar_is_reported(self):
        with self.sidecar() as sidecar:
            with self.assertRaisesRegex(LinkError, "own keys"):
                sidecar.set_allowed([self.identity.dial_public])

    def test_malformed_keys_are_rejected_before_any_request(self):
        with self.sidecar() as sidecar:
            for bad in ("nodekey:XYZ", "privkey:" + "ab" * 32, ""):
                with self.assertRaises(ValueError):
                    sidecar.set_allowed([bad])
                with self.assertRaises(ValueError):
                    sidecar.dial(bad, 7, 7000)

    def test_stop_shuts_the_process_down(self):
        sidecar = self.sidecar()
        sidecar.start()
        process = sidecar.process
        self.assertEqual(sidecar.stop(), 0)
        self.assertIsNotNone(process.poll())
        with self.assertRaisesRegex(LinkError, "LINK_NOT_RUNNING"):
            sidecar.status()

    def test_closing_stdin_ends_the_sidecar(self):
        sidecar = self.sidecar()
        sidecar.start()
        sidecar.process.stdin.close()
        self.assertEqual(sidecar.process.wait(timeout=10), 0)

    def test_ready_line_must_match_this_identity_and_loopback(self):
        for mode in ("wrong-key", "remote-api"):
            sidecar = self.sidecar(mode)
            with self.assertRaisesRegex(LinkError, "LINK_START_FAILED"):
                sidecar.start()
            self.assertIsNone(sidecar.process)

    def test_silent_sidecar_times_out(self):
        sidecar = self.sidecar("hang", ready_timeout=0.5)
        started = time.monotonic()
        with self.assertRaisesRegex(LinkError, "LINK_START_TIMEOUT"):
            sidecar.start()
        self.assertLess(time.monotonic() - started, 8)

    def test_sidecar_ignoring_eof_is_killed_after_startup_timeout(self):
        sidecar = self.sidecar("silent", ready_timeout=0.5)
        started = time.monotonic()
        with patch.object(link_module, "STOP_TIMEOUT_S", 0.5):
            with self.assertRaisesRegex(LinkError, "LINK_START_TIMEOUT"):
                sidecar.start()
        self.assertLess(time.monotonic() - started, 8)
        self.assertIsNone(sidecar.process)

    def test_unverified_executable_is_never_run(self):
        sidecar = self.sidecar(expected_sha256="0" * 64)
        with self.assertRaisesRegex(LinkError, "LINK_DIGEST_MISMATCH"):
            sidecar.start()
        self.assertIsNone(sidecar.process)
        self.assertFalse(self.record.exists())
        with self.assertRaisesRegex(LinkError, "LINK_DIGEST_MISMATCH"):
            pick_region(self.executable, self.data / DERP_MAP_CACHE_NAME, expected_sha256="0" * 64)

    def test_unpinned_region_cannot_start(self):
        data = self.root / "unpinned"
        with self.assertRaisesRegex(LinkError, "LINK_REGION_NOT_PINNED"):
            LinkSidecar(self.executable, load_or_create_identity(data), data)

    def test_verify_checks_digest_and_version(self):
        digest = hashlib.sha256(self.executable.read_bytes()).hexdigest()
        with patch.dict(os.environ, {"FAKE_VERSION": LINK_VERSION}):
            self.assertEqual(verify_link_executable(self.executable, expected_sha256=digest), digest)
            with self.assertRaisesRegex(LinkError, "LINK_DIGEST_MISMATCH"):
                verify_link_executable(self.executable, expected_sha256="0" * 64)
        with patch.dict(os.environ, {"FAKE_VERSION": LINK_VERSION, "FAKE_MODE": "old"}):
            with self.assertRaisesRegex(LinkError, "LINK_VERSION_MISMATCH"):
                verify_link_executable(self.executable, expected_sha256=digest)
        with self.assertRaisesRegex(LinkError, "LINK_MISSING"):
            verify_link_executable(self.root / "missing", expected_sha256=digest)

    def test_pick_region_and_first_run_pin(self):
        data = self.root / "fresh"
        identity = load_or_create_identity(data)
        cache = data / DERP_MAP_CACHE_NAME
        with patch.dict(os.environ, {"FAKE_MODE": ""}):
            self.assertEqual(pick_region(self.executable, cache, expected_sha256=self.digest), 7)
            pinned = ensure_derp_home_region(data, identity, self.executable, expected_sha256=self.digest)
        self.assertEqual(pinned.derp_home_region, 7)
        self.assertEqual((pinned.listen_private, pinned.dial_private), (identity.listen_private, identity.dial_private))
        with patch.dict(os.environ, {"FAKE_MODE": "no-region"}):
            # Already pinned: no probe, no change.
            self.assertEqual(ensure_derp_home_region(data, pinned, self.executable).derp_home_region, 7)
            with self.assertRaisesRegex(LinkError, "LINK_REGION_UNAVAILABLE"):
                pick_region(self.executable, cache, expected_sha256=self.digest)
        with patch.dict(os.environ, {"FAKE_MODE": "zero-region"}):
            with self.assertRaisesRegex(LinkError, "LINK_REGION_UNAVAILABLE"):
                pick_region(self.executable, cache, expected_sha256=self.digest)


class PinDerpHomeRegionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)

    def test_pin_keeps_keys_and_survives_reload(self):
        identity = load_or_create_identity(self.data)
        pinned = pin_derp_home_region(self.data, 12)
        self.assertEqual(pinned.derp_home_region, 12)
        self.assertEqual(pinned.device_id, identity.device_id)
        self.assertEqual(pinned.identity_code, identity.identity_code)
        reloaded = load_or_create_identity(self.data)
        self.assertEqual((reloaded.listen_private, reloaded.dial_private, reloaded.derp_home_region),
                         (identity.listen_private, identity.dial_private, 12))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((self.data / IDENTITY_NAME).stat().st_mode), 0o600)
        self.assertEqual(list(self.data.glob(".*.part")), [])

    def test_existing_region_is_never_replaced(self):
        load_or_create_identity(self.data)
        pin_derp_home_region(self.data, 12)
        self.assertEqual(pin_derp_home_region(self.data, 30).derp_home_region, 12)
        self.assertEqual(json.loads((self.data / IDENTITY_NAME).read_text(encoding="utf-8"))["derp_home_region"], 12)

    def test_pin_waits_before_reading_identity_during_another_pin(self):
        initial = load_or_create_identity(self.data)
        original_lock = identity_module._pin_lock
        original_read = identity_module._read
        lock_held = False

        @contextmanager
        def track_lock(data_dir):
            nonlocal lock_held
            with original_lock(data_dir):
                lock_held = True
                try:
                    yield
                finally:
                    lock_held = False

        def read_during_replace(path):
            if not lock_held:
                # A competing pin can deny this read during ReplaceFile on Windows.
                raise IdentityError("device identity temporarily unavailable during replace")
            return original_read(path)

        with patch.object(identity_module, "_pin_lock", track_lock), patch.object(
            identity_module, "_read", side_effect=read_during_replace,
        ):
            pinned = pin_derp_home_region(self.data, 12)
        self.assertEqual(pinned.device_id, initial.device_id)
        self.assertEqual(pinned.derp_home_region, 12)

    def test_invalid_region_or_identity_is_refused(self):
        load_or_create_identity(self.data)
        for bad in (0, -1, True, 1.5, "9"):
            with self.assertRaises(ValueError):
                pin_derp_home_region(self.data, bad)
        (self.data / IDENTITY_NAME).write_text("{}", encoding="utf-8")
        with self.assertRaises(IdentityError):
            pin_derp_home_region(self.data, 9)
        self.assertEqual((self.data / IDENTITY_NAME).read_text(encoding="utf-8"), "{}")

    def test_concurrent_pins_from_several_processes_agree_on_one_region(self):
        identity = load_or_create_identity(self.data)
        script = ("import sys; from pathlib import Path; from ratatoss.identity import pin_derp_home_region; "
                  "print(pin_derp_home_region(Path(sys.argv[1]), int(sys.argv[2])).derp_home_region)")
        root = Path(__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(root), os.environ.get("PYTHONPATH")]))}
        processes = [subprocess.Popen([sys.executable, "-c", script, str(self.data), str(region)],
                                      stdout=subprocess.PIPE, text=True, env=env)
                     for region in range(1, 9)]
        results = {process.communicate(timeout=60)[0].strip() for process in processes}
        self.assertTrue(all(process.returncode == 0 for process in processes))
        self.assertEqual(len(results), 1)
        stored = load_or_create_identity(self.data)
        self.assertEqual(str(stored.derp_home_region), results.pop())
        self.assertEqual((stored.listen_private, stored.dial_private), (identity.listen_private, identity.dial_private))
        # Only the identity and the persistent lock file remain: no temporaries.
        self.assertEqual(sorted(path.name for path in self.data.iterdir()), sorted([IDENTITY_NAME, LOCK_NAME]))

    def _python(self, code: str, *args: str) -> subprocess.Popen:
        root = Path(__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(root), os.environ.get("PYTHONPATH")]))}
        return subprocess.Popen([sys.executable, "-c", code, str(self.data), *args], stdout=subprocess.PIPE,
                                stdin=subprocess.PIPE, text=True, env=env)

    def _holder(self) -> subprocess.Popen:
        # Takes the pin lock, reports it, then holds it until killed or stdin closes.
        holder = self._python("import sys; from pathlib import Path; from ratatoss import identity\n"
                              "with identity._pin_lock(Path(sys.argv[1])):\n"
                              "    print('locked', flush=True); sys.stdin.read()")
        self.addCleanup(lambda: (holder.kill(), holder.wait(), holder.stdout.close(), holder.stdin.close()))
        self.assertEqual(holder.stdout.readline().strip(), "locked")
        return holder

    def test_pin_waits_while_another_process_holds_the_lock(self):
        load_or_create_identity(self.data)
        holder = self._holder()
        with patch.object(identity_module, "PIN_LOCK_TIMEOUT_S", 0.3):
            with self.assertRaises(TimeoutError):
                pin_derp_home_region(self.data, 9)
        self.assertIsNone(load_or_create_identity(self.data).derp_home_region)
        holder.stdin.close()
        holder.wait(timeout=10)
        self.assertEqual(pin_derp_home_region(self.data, 9).derp_home_region, 9)

    def test_lock_of_a_killed_holder_is_released_to_two_contenders(self):
        identity = load_or_create_identity(self.data)
        holder = self._holder()
        script = ("import sys; from pathlib import Path; from ratatoss.identity import pin_derp_home_region; "
                  "print(pin_derp_home_region(Path(sys.argv[1]), int(sys.argv[2])).derp_home_region)")
        contenders = [self._python(script, str(region)) for region in (21, 22)]
        time.sleep(0.3)  # both contenders are now waiting on the held lock
        holder.kill()
        holder.wait(timeout=10)
        results = set()
        for contender in contenders:
            results.add(contender.communicate(timeout=30)[0].strip())
            self.assertEqual(contender.returncode, 0)
        self.assertEqual(len(results), 1)
        stored = load_or_create_identity(self.data)
        self.assertIn(stored.derp_home_region, (21, 22))
        self.assertEqual(str(stored.derp_home_region), results.pop())
        self.assertEqual((stored.listen_private, stored.dial_private), (identity.listen_private, identity.dial_private))

    def test_missing_identity_is_not_created_by_pinning(self):
        with self.assertRaises(FileNotFoundError):
            pin_derp_home_region(self.data, 9)
        self.assertFalse((self.data / IDENTITY_NAME).exists())


class WindowsPinTests(unittest.TestCase):
    def test_windows_requires_the_pinned_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "ratatoss-link.exe"
            executable.write_bytes(b"not the pinned build")
            with patch.object(link_module, "_REQUIRE_PIN", True):
                with self.assertRaisesRegex(LinkError, "LINK_DIGEST_MISMATCH"):
                    verify_link_executable(executable)
                # A caller cannot swap in another pin on Windows, even the file's own digest.
                own = hashlib.sha256(executable.read_bytes()).hexdigest()
                with self.assertRaisesRegex(LinkError, "LINK_PIN_OVERRIDE_REFUSED"):
                    verify_link_executable(executable, expected_sha256=own)
                with patch.object(link_module, "LINK_WINDOWS_X64_SHA256", ""):
                    with self.assertRaisesRegex(LinkError, "LINK_NOT_PINNED"):
                        verify_link_executable(executable, expected_sha256=own)

    @unittest.skipUnless(RECIPE.is_file(), "packaging scripts are kept outside the installed wheel")
    def test_pin_matches_the_build_recipe(self):
        recipe = RECIPE.read_text(encoding="utf-8")
        self.assertIn(f'"windows-amd64": "{link_module.LINK_WINDOWS_X64_SHA256}"', recipe)
        self.assertIn(f'LINK_VERSION = "{LINK_VERSION}"', recipe)


if __name__ == "__main__":
    unittest.main()
