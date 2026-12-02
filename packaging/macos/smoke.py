"""Install one exact DMG into a temporary home and exercise the frozen Node."""

import argparse
import concurrent.futures
import hashlib
import http.client
import json
import os
import platform
import secrets
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, closing
from pathlib import Path
from urllib.parse import urlsplit

# The packaged Node inherits this seatbelt profile from its first launcher.
OFFLINE = ["/usr/bin/sandbox-exec", "-p", '(version 1)(allow default)(deny network-outbound)'
           '(allow network-outbound (remote ip "localhost:*") (remote unix-socket))']


def digest(path):
    with path.open("rb") as stream:
        checksum = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
        return checksum.hexdigest()


def request(port, path, headers=None, *, tls=None):
    connection = (http.client.HTTPSConnection("127.0.0.1", port, timeout=4, context=tls)
                  if tls else http.client.HTTPConnection("127.0.0.1", port, timeout=4))
    with closing(connection) as client:
        client.request("GET", path, headers=headers or {})
        response = client.getresponse()
        return response.status, response.read()


def exercise_cli(home, binary, operator, common):
    cli = [*OFFLINE, binary, "--cli"]
    source = home / "source.bin"
    manifest = home / "source.manifest.json"
    batch = home / "batch.bin"
    source.write_bytes(b"abcdefghij")
    batch.write_bytes(b"ghij")
    subprocess.run([*cli, "manifest", source, "--piece-size", "3", "--batch-size", "6",
                    "--output", manifest], check=True, **common)
    subprocess.run([*cli, "verify", source, manifest], check=True, **common)
    subprocess.run([*cli, "verify", batch, manifest, "--batch", "1"], check=True, **common)
    batch.write_bytes(b"fail")
    assert subprocess.run([*cli, "verify", batch, manifest, "--batch", "1"], **common).returncode == 1

    database = home / "controller.sqlite3"
    data = home / "configured-node"
    subprocess.run([*cli, "init", "node", "--data-dir", data], check=True, **common)
    subprocess.run([*cli, "init", "controller", "--db", database], check=True, **common)
    pair_key = home / "pair-key.hex"
    pair_key.write_text(secrets.token_hex(32), encoding="ascii")
    pair_key.chmod(0o600)
    cert, key = home / "controller.pem", home / "controller-key.pem"
    subprocess.run([*OFFLINE, "/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-days", "1", "-config", operator / "tls-loopback.cnf", "-keyout", key, "-out", cert],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, **common)
    tls = ssl.create_default_context(cafile=str(cert))

    def free_port():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            return listener.getsockname()[1]

    def stop(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def start(services, args, port, path, expected, *, tls=None):
        process = subprocess.Popen([*cli, *args], cwd=home, env=common["env"], text=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        services.callback(process.stdout.close)
        services.callback(stop, process)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"Packaged CLI stopped before HTTP readiness\n{process.stdout.read()}")
            try:
                status, _ = request(port, path, tls=tls)
                if status == expected:
                    return
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.1)
        raise TimeoutError(f"Packaged CLI did not open {path}")

    controller_port = free_port()
    controller_config = home / "controller.toml"
    shutil.copyfile(operator / "controller.toml.example", controller_config)
    node_config = home / "node.toml"
    node_config.write_text((operator / "node.toml.example").read_text(encoding="utf-8")
                           .replace("127.0.0.1:9443", f"127.0.0.1:{controller_port}"), encoding="utf-8")
    with ExitStack() as services:
        start(services, ["controller", "serve", "--db", database, "--config", controller_config, "--port",
                         str(controller_port), "--pair-key-file", pair_key, "--ssl-certfile", cert,
                         "--ssl-keyfile", key], controller_port, "/v1/devices/me", 401, tls=tls)
        enrollment = subprocess.check_output([*cli, "controller", "issue-enrollment", "--db", database],
                                             **common).strip()
        node_port = free_port()
        start(services, ["serve", "--data-dir", data, "--config", node_config, "--port", str(node_port)],
              node_port, "/api/health", 200)
        assert json.loads(request(node_port, "/api/health")[1]) == {
            "status": "ok", "mode": "node", "transport_enabled": True,
        }
        with closing(http.client.HTTPConnection("127.0.0.1", node_port, timeout=4)) as client:
            client.request("GET", "/api/session")
            session = client.getresponse()
            cookie = session.getheader("Set-Cookie").split(";", 1)[0]
            token = json.loads(session.read())["csrf_token"]
            client.request("POST", "/api/enroll", json.dumps({"enrollment_code": enrollment,
                                                              "display_name": "Packaged Node"}), {
                "Origin": f"http://127.0.0.1:{node_port}", "Cookie": cookie,
                "X-Ratatoss-CSRF": token, "Content-Type": "application/json",
            })
            response = client.getresponse()
            assert response.status == 200, response.status
            response.read()


def exercise(home, app, manifest):
    static = app / "Contents/Resources/ratatoss/static"
    assert static.is_dir() and not (static / "preview").exists()
    binary = app / "Contents/MacOS/Ratatoss"
    croc = binary.with_name("croc")
    mode = manifest["mode"]
    assert digest(croc) == manifest["croc"]["executable_sha256"]
    for notice in manifest["licenses"]:
        assert (app / "Contents/Resources/licenses" / notice).stat().st_size
    subprocess.run(["codesign", "--verify", "--deep", "--strict", app], check=True)
    # Exclude the build environment and system/developer tools from the launcher's PATH.
    env = {"HOME": str(home), "PATH": "/nonexistent", "TMPDIR": str(home)}
    common = dict(cwd=home, env=env, text=True, timeout=45)
    subprocess.run([*OFFLINE, sys.executable, "-I", "-c",
                    "import errno, socket; s=socket.socket(); s.settimeout(2); "
                    "assert s.connect_ex(('192.0.2.1', 443)) == errno.EPERM"], check=True, **common)
    assert subprocess.check_output([*OFFLINE, croc, "--version"], **common).strip() == (
        "croc version " + manifest["croc"]["version"])
    if mode == "paired":
        link = binary.with_name("ratatoss-link")
        direct = binary.with_name("croc-direct")
        assert digest(link) == manifest["ratatoss_link"]["executable_sha256"]
        assert digest(direct) == manifest["croc_direct_only"]["executable_sha256"]
        assert subprocess.check_output([*OFFLINE, link, "--version"], **common).strip() == (
            "ratatoss-link version " + manifest["ratatoss_link"]["version"])
        assert subprocess.check_output([*OFFLINE, direct, "--version"], **common).strip() == (
            "croc version " + manifest["croc_direct_only"]["version"])
        if "operator_files" in manifest:
            operator = app / "Contents/Resources/Operator"
            assert sorted(path.name for path in operator.iterdir()) == manifest["operator_files"]
            exercise_cli(home, binary, operator, common)
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        configured = busy.getsockname()[1]
        env["RATATOSS_NODE_PORT"] = str(configured)

        def status():
            return subprocess.check_output([*OFFLINE, binary, "--status"], **common).strip()

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            urls = list(pool.map(lambda _: status(), range(2)))
        assert urls[0] == urls[1], urls
        url = urlsplit(urls[0])
        assert url.scheme == "http" and url.hostname == "127.0.0.1" and url.port != configured
        assert status() == urls[0]
        menu = subprocess.check_output([*OFFLINE, binary, "--terminal"], input="2\n3\n", **common)
        assert urls[0] in menu
        for path, fragment in (("/", b"Ratatoss"), ("/style.css", b"{"),
                               ("/transfer-flow.js", b"mountTransferFlow"), ("/transfer-flow.css", b"{")):
            code, data = request(url.port, path, {"Origin": urls[0].rstrip("/")})
            assert code == 200 and fragment in data, (path, code)
        assert request(url.port, "/preview/transfer.html")[0] == 404
        code, health = request(url.port, "/api/health")
        assert code == 200 and json.loads(health)["mode"] == mode
        assert json.loads(health)["transport_enabled"] == (mode == "paired")
        if mode == "paired":
            code, state = request(url.port, "/api/state")
            assert code == 200 and json.loads(state)["device"]["controller"] == "local"
            assert set(json.loads(state)["device"]["links"]) == {"direct", "relay"}
            code, pairing = request(url.port, "/api/device-pairing")
            assert code == 200 and json.loads(pairing) == {"session": None, "pairs": []}
        for headers in ({"Host": f"127.0.0.1:{configured}"}, {"Origin": "https://example.invalid"}):
            assert request(url.port, "/", headers)[0] == 403
        state = home / "Library/Application Support/Ratatoss"
        db = state / "node.sqlite3"
        assert db.is_file() and not db.stat().st_mode & 0o077
        with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True)) as connection:
            assert connection.execute("PRAGMA application_id").fetchone() == (0x5241544E,)
            assert connection.execute("PRAGMA user_version").fetchone()[0] > 0

        # LaunchServices uses the same route as Finder. Capture the status of that instance.
        launch = ["/usr/bin/open", "-W", "-n", "--env", f"HOME={home}",
                  "--env", f"RATATOSS_NODE_PORT={configured}"]
        output = home / "finder-status.txt"
        subprocess.run([*launch, "--stdout", output, app, "--args", "--status"], check=True, timeout=45)
        assert output.read_text().strip() == urls[0]
        subprocess.run([*launch, app], check=True, timeout=45)
        assert status() == urls[0]
        assert len(test_workers(app)) == 1
        original_db = db.stat().st_ino
        stop_test_node(app)
        restarted = urlsplit(status())
        assert request(restarted.port, "/api/health")[0] == 200
        assert len(test_workers(app)) == 1 and db.stat().st_ino == original_db


def test_workers(app):
    # Only match the worker from this uniquely named temporary installation.
    prefix = str(app / "Contents/MacOS/Ratatoss") + " --node "
    rows = subprocess.check_output(["ps", "-axo", "pid=,command="], text=True)
    workers = []
    for row in rows.splitlines():
        fields = row.strip().split(maxsplit=1)
        if len(fields) == 2 and fields[1].startswith(prefix):
            workers.append(int(fields[0]))
    return workers


def stop_test_node(app):
    for pid in test_workers(app):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 5
    while test_workers(app):
        if time.monotonic() >= deadline:
            raise TimeoutError("Test Node did not stop")
        time.sleep(0.1)


def smoke(image):
    manifest = json.loads(image.with_suffix(".manifest.json").read_text())
    assert os.getuid() != 0 and platform.machine() == "arm64"
    assert image.name == manifest["disk_image"]["file"] and digest(image) == manifest["disk_image"]["sha256"]
    with tempfile.TemporaryDirectory(prefix="ratatoss-install-") as tmp:
        home = Path(tmp).resolve()
        mount = home / "volume"
        mount.mkdir()
        subprocess.run(["hdiutil", "attach", "-readonly", "-nobrowse", "-mountpoint", mount, image], check=True)
        try:
            app = home / "Applications/Ratatoss.app"
            app.parent.mkdir()
            if "operator_files" in manifest:
                assert (mount / "HUONG-DAN.txt").is_file()
            subprocess.run(["ditto", mount / app.name, app], check=True)
        finally:
            subprocess.run(["hdiutil", "detach", mount], check=True)
        try:
            exercise(home, app, manifest)
        finally:
            stop_test_node(app)
    print(f"Passed DMG installation, offline Node, HTTP and LaunchServices smoke on macOS {platform.mac_ver()[0]} arm64.")
    print(f"{image.name} sha256={manifest['disk_image']['sha256']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    smoke(parser.parse_args().image.resolve(strict=True))
