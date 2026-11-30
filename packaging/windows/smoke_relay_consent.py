"""Exercise relay consent with the installed Node and pinned Croc on one Windows runner."""

import argparse
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import tempfile
import threading
from contextlib import ExitStack, closing
from pathlib import Path

import uvicorn
from playwright.sync_api import expect, sync_playwright

from croc_smoke import HOST, PORTS, wait_for_relay
from node_ipc import NodeIPC
from test_node_agent import Browser, NodeServer, wait

from ratatoss._croc_process import WindowsChild
from ratatoss.agent import NodeAgent
from ratatoss.controller import issue_enrollment_code
from ratatoss.controller.config import ControllerConfig
from ratatoss.controller.leases import LeaseProfile
from ratatoss.controller.runtime import ControllerRuntime, wall_clock_ms
from ratatoss.controller.schedule import FixedSchedule
from ratatoss.controller.service import create_service
from ratatoss.controller_client import ControllerClient
from ratatoss.database import NODE_DATABASE_NAME, open_database
from ratatoss.node_config import NodeConfig
from ratatoss.store import NodeStore
from ratatoss.transport import COMMON_FLAGS, child_environment, sha256_file

LINK = "lab-relay"
FIXTURE_MIB = 65


def make_tls_certificate(root, openssl):
    config, cert, key = (root / name for name in ("tls.cnf", "ca.pem", "private-key.pem"))
    config.write_text(
        "[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ext\n[dn]\nCN=localhost\n"
        "[ext]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign\n",
        encoding="ascii",
    )
    subprocess.run(
        [openssl, "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1", "-config", config,
         "-keyout", key, "-out", cert],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
    )
    return cert, key


def start_controller(stack, runtime, cert, key):
    listener = stack.enter_context(socket.socket())
    listener.bind((HOST, 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        create_service(runtime, pair_code_key=secrets.token_bytes(32), tick_seconds=0.1),
        ssl_certfile=cert, ssl_keyfile=key, log_level="warning", access_log=False, ws="none", lifespan="on",
    ))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()

    def stop():
        server.should_exit = True
        thread.join(timeout=10)

    stack.callback(stop)
    wait(lambda: server.started)
    return f"https://{HOST}:{port}"


def config_text(root, controller_url, cert, start_binary=None):
    def quoted(value):
        return json.dumps(str(value))

    return (
        f"[controller]\nurl = {quoted(controller_url)}\nca_file = {quoted(cert)}\n"
        f"[transfer]\ndownload_dir = {quoted(root / 'downloads')}\n"
        + (f"[croc]\nexecutable = {quoted(start_binary)}\n" if start_binary else "")
        + f"[links.{LINK}]\nrelay = \"{HOST}:{PORTS[0]}\"\npassword_file = \"relay.pass\"\n"
        "min_goodput_bps = 8000000\nsetup_ms = 5000\nverify_commit_ms = 1000\nmargin_ms = 2000\n"
        "adapter_timeout_ms = 120000\n"
    )


def start_installed(stack, install, root):
    process = subprocess.Popen(
        [str(install / "Ratatoss.exe"), "--node"], cwd=install,
        env={**os.environ, "RATATOSS_NODE_DATA_DIR": str(root), "RATATOSS_NODE_CONFIG": str(root / "node.toml")},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    def stop():
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=15)

    def port():
        status = process.poll()
        if status is not None:
            raise RuntimeError(f"Installed Node exited during startup with code {status}")
        return NodeIPC().read_port(0.25)

    stack.callback(stop)
    return int(wait(port, timeout=45))


def pair(a, b):
    opened = a.post("/api/pairs")
    b.post("/api/pairs/claim", {"pair_code": opened["pair_code"]})
    for peer in (a, b):
        peer.post(f"/api/pairs/{opened['pair_id']}/decision", {"decision": "CONFIRM"})
    wait(lambda: any(item["state"] == "ACTIVE" for item in a.state()["pairs"]))


def run(install, openssl, report):
    croc = (install / "croc.exe").resolve(strict=True)
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        cert, key = make_tls_certificate(root, openssl)
        db_path = root / "controller.sqlite3"
        db = stack.enter_context(closing(open_database(db_path, "controller")))
        routes = {}
        profile = LeaseProfile(8_000_000, 5000, 1000, 2000, 120_000, 120_000)
        runtime = ControllerRuntime(db_path, ControllerConfig(
            FixedSchedule(routes, {LINK: 1}, 1, relay_links=frozenset({LINK})), {LINK: profile},
        ))
        url = start_controller(stack, runtime, cert, key)
        password = secrets.token_hex(24)
        relay_root = root / "relay"
        relay_root.mkdir()
        relay = WindowsChild(
            [str(croc), *COMMON_FLAGS, "relay", "--host", HOST, "--ports", ",".join(map(str, PORTS))],
            cwd=relay_root, env=child_environment(relay_root) | {"CROC_PASS": password},
        )
        stack.callback(relay.stop)
        wait_for_relay(relay)

        source_dir, target_dir = root / "source", root / "target"
        NodeIPC().create_data_dir(target_dir, NODE_DATABASE_NAME)
        for directory, executable in ((source_dir, croc), (target_dir, None)):
            (directory / "downloads").mkdir(parents=True)
            (directory / "node.toml").write_text(config_text(directory, url, cert, executable), encoding="utf-8")
            (directory / "relay.pass").write_text(password, encoding="utf-8")

        settings = NodeConfig.load(source_dir / "node.toml")
        store = NodeStore(source_dir)
        stack.callback(store.close)
        sender = NodeServer(lambda: NodeAgent(
            store, ControllerClient(settings.controller_url, ca_file=cert),
            adapters=settings.croc_adapters(source_dir / "croc-work"),
            budgets=settings.budgets(), relay_links=settings.relay_links(),
            max_source_bytes=settings.max_source_bytes, heartbeat_s=0.5, poll_s=0.2, status_s=0.5,
        ))
        stack.callback(sender.close)
        a = Browser(sender.port).open()
        b = Browser(start_installed(stack, install, target_dir)).open()
        report["installed_node_uses_legacy_config"] = b.state()["device"]["links"] == [LINK]
        assert report["installed_node_uses_legacy_config"]
        ids = [tab.post("/api/enroll", {"enrollment_code": issue_enrollment_code(db, now_ms=wall_clock_ms()),
                                     "display_name": name})["device_id"] for tab, name in ((a, "A"), (b, "B"))]
        pair(a, b)
        routes[tuple(ids)] = LINK

        fixture = root / "fixture.bin"
        chunk = hashlib.shake_256(b"ratatoss-r13-relay-smoke").digest(1024**2)
        with fixture.open("wb") as stream:
            for _ in range(FIXTURE_MIB):
                stream.write(chunk)
        digest = sha256_file(fixture)
        job = a.post("/api/jobs", {"path": str(fixture), "target_device_ids": [ids[1]]})["job_id"]

        def target_view():
            return next((row for row in b.state()["jobs"] if row["job_id"] == job), {})

        offer = wait(lambda: next((row for row in b.state()["offers"] if row["state"] == "PENDING"), None))
        b.post(f"/api/offers/{offer['offer_id']}/decision", {"decision": "ACCEPT", "allow_forward": False})
        assert wait(lambda: target_view().get("relay_proposal")) == {
            "relay_profile": LINK, "reason": "NO_DIRECT_ROUTE", "confirmed": False,
        }
        report["assertions_before_relay_consent"] = []
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            page = browser.new_page()
            page.goto(f"http://{HOST}:{b.port}/")
            page.get_by_role("button", name="Chuyển đường truyền").click()
            confirm = page.get_by_role("button", name="Xác nhận chuyển")
            expect(confirm).to_be_focused()
            page.locator(".job-header").evaluate("""header => {
                const observer = new MutationObserver(() => {
                    header.dataset.smokeRefreshed = "yes";
                    observer.disconnect();
                });
                observer.observe(header, { childList: true });
            }""")
            expect(page.locator(".job-header")).to_have_attribute("data-smoke-refreshed", "yes")
            expect(page.locator("dialog:modal")).to_be_visible()
            expect(confirm).to_be_focused()
            assert db.execute("SELECT count(*) FROM assignments WHERE job_id = ?", (job,)).fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM relay_consents").fetchone()[0] == 0
            assert not (target_dir / "downloads" / fixture.name).exists()
            report["assertions_before_relay_consent"] = ["no_assignments", "no_relay_consent", "no_output_file"]
            with page.expect_response(lambda response: response.url.endswith(f"/api/offers/{offer['offer_id']}/relay")) as sent:
                page.keyboard.press("Enter")
            assert sent.value.ok, "Relay confirmation via the installed UI did not succeed"
        report["relay_confirmed_by_keyboard_after_poll"] = True

        def complete():
            progress = target_view().get("progress", {})
            return progress if progress.get("file_verified") and progress["receipt"] == "sent" else None

        try:
            progress = wait(complete, timeout=150)
        except AssertionError:
            errors = [entry.get("error") for tab in (a, b) for entry in tab.state()["jobs"]
                      if entry["job_id"] == job]
            report["node_error_codes"] = [code for code in errors if code and re.fullmatch("[A-Z0-9_]+", code)]
            report["assignment_states"] = dict(db.execute(
                "SELECT state, count(*) FROM assignments WHERE job_id = ? GROUP BY state", (job,),
            ))
            raise
        received = Path(progress["location"])
        assert sha256_file(received) == digest
        assert received.stat().st_size == fixture.stat().st_size
        rows = db.execute(
            "SELECT a.state, a.relay_profile, a.created_at_ms >= c.confirmed_at_ms "
            "FROM assignments a JOIN offers o ON o.job_id = a.job_id AND o.target_device_id = a.target_device_id "
            "JOIN relay_consents c ON c.offer_id = o.offer_id AND c.relay_profile = a.relay_profile "
            "WHERE a.job_id = ? ORDER BY a.batch_id", (job,),
        ).fetchall()
        assert rows == [("ACKED", LINK, 1), ("ACKED", LINK, 1)]
        assert db.execute("SELECT count(*) FROM assignments WHERE job_id = ?", (job,)).fetchone()[0] == len(rows)
        report.update(
            croc_sha256=sha256_file(croc), file_sha256=digest, received_bytes=received.stat().st_size,
            batches_acked_after_consent=len(rows), receipt_sent=True, status="pass",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", type=Path, required=True)
    parser.add_argument("--openssl", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = {"status": "fail"}
    try:
        run(args.install, args.openssl, report)
    finally:
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
