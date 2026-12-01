"""Exercise the installed Windows Node and one source Node with real Croc and sidecars."""
import argparse
import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import ExitStack, closing
from pathlib import Path

import uvicorn
from node_ipc import NodeIPC
from playwright.sync_api import expect, sync_playwright
from test_node_agent import Browser, wait

from ratatoss.__main__ import prepare_node
from ratatoss.database import NODE_DATABASE_NAME
from ratatoss.settings import LOOPBACK, NodeSettings

WORKSPACE = Path(__file__).resolve().parents[2]


def serve_source(install, data, port):
    NodeIPC().create_data_dir(data, NODE_DATABASE_NAME)
    app = prepare_node(NodeSettings(port, data), port, bundled_croc=install / "croc.exe",
                       bundled_direct_croc=install / "croc-direct.exe", bundled_link=install / "ratatoss-link.exe")
    uvicorn.run(app, host=LOOPBACK, port=port, ws="none", proxy_headers=False, log_level="warning", access_log=False)


def spawn(stack, command, env, *, installed=False):
    process = subprocess.Popen(command, cwd=WORKSPACE, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop():
        if installed and process.poll() is None:
            NodeIPC().request_stop()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                pass
        if process.poll() is None:
            subprocess.run(["taskkill.exe", "/T", "/F", "/PID", str(process.pid)], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        process.wait(timeout=15)

    stack.callback(stop)
    return process


def start_nodes(stack, install, root):
    a, b = root / "A", root / "B"
    process = spawn(stack, [str(install / "Ratatoss.exe"), "--node"],
                    {**os.environ, "RATATOSS_NODE_DATA_DIR": str(a)}, installed=True)

    def installed_port():
        if process.poll() is not None:
            raise RuntimeError(f"Installed Node exited with code {process.returncode}")
        return NodeIPC().read_port(0.25)

    port_a = wait(installed_port, timeout=70)
    with socket.socket() as reserved:
        reserved.bind((LOOPBACK, 0))
        port_b = reserved.getsockname()[1]
    source = spawn(stack, [sys.executable, str(Path(__file__).resolve()), "--install", str(install),
                           "--source-data", str(b), "--source-port", str(port_b)], dict(os.environ))

    def source_ready():
        if source.poll() is not None:
            raise RuntimeError(f"Source Node exited with code {source.returncode}")
        try:
            return Browser(port_b).request("GET", "/api/health")[0] == 200
        except OSError:
            return False

    wait(source_ready, timeout=45)
    return [(a, Browser(port_a).open()), (b, Browser(port_b).open())]


def show(page, tab, anchor):
    origin = f"http://{LOOPBACK}:{tab.port}"
    if page.url.startswith(origin + "/"):
        page.evaluate("(anchor) => { window.location.hash = anchor; }", anchor)
    else:
        page.goto(f"{origin}/#{anchor}", wait_until="domcontentloaded")


def pair(a, b, report):
    left, right = a[1], b[1]
    expect(left.locator("#tao-ma-ghep")).to_be_visible()
    expect(right.locator("#tao-ma-ghep")).to_be_visible()
    left.locator("#ten-ghep").fill("Máy A")
    right.locator("#ten-ghep").fill("Máy B")
    left.locator("#tao-ma-ghep").click()
    code = left.locator("#phien-ghep code").text_content(timeout=20_000)
    if not code:
        raise RuntimeError("Missing pairing code")
    report["code_rendered"] = True
    right.locator('#nhap-ma-ghep input[name="code"]').fill(code)
    right.locator('#nhap-ma-ghep button[type="submit"]').click()
    report["join_submitted"] = True
    confirm = [p.locator("#phien-ghep").get_by_role("button", name="Xác nhận", exact=True) for p in (left, right)]
    for control in confirm:
        expect(control).to_be_visible(timeout=100_000)
    digits = [p.locator("#phien-ghep dd.rt-code").text_content() for p in (left, right)]
    if digits[0] != digits[1] or not digits[0] or not re.fullmatch(r"[0-9]{3} [0-9]{3}", digits[0]):
        raise RuntimeError("Pairing digits did not match")
    report["comparison_matches"] = True
    for control in reversed(confirm):
        control.click()
    for _, page, _ in (a, b):
        revoke = page.locator("#cap-ghep-truc-tiep").get_by_role("button", name="Hủy ghép", exact=True)
        expect(revoke).to_have_count(1, timeout=30_000)
    report["two_active_pairs"] = True


def counts(directory, job_id):
    with closing(sqlite3.connect(directory / "embedded-controller.sqlite3")) as db:
        rows = db.execute("SELECT state, relay_profile, count(*) FROM assignments WHERE job_id = ? GROUP BY 1,2",
                          (job_id,)).fetchall()
        receipt = db.execute("SELECT count(*) FROM receipts WHERE job_id = ?", (job_id,)).fetchone()[0]
        errors = db.execute(
            "SELECT DISTINCT result_code FROM audit WHERE job_id = ? AND assignment_id IS NOT NULL", (job_id,),
        ).fetchall()
    return {"assignments": [dict(state=state, profile=profile, count=count) for state, profile, count in rows],
            "receipts": receipt, "assignment_results": [code for (code,) in errors if re.fullmatch(r"[A-Z_]+", code)]}


def transfer(source, target, fixture, report):
    src_dir, a, src_api = source
    _, b, dst_api = target
    report["step"] = "navigate"
    show(a, src_api, "gui")
    show(b, dst_api, "nhan")
    report["step"] = "select_file"
    with a.expect_file_chooser() as chooser:
        a.locator("#chon-tep").click()
    chooser.value.set_files(str(fixture))
    report["step"] = "select_target"
    a.locator('#dich-gui input[name="target"]').check(timeout=20_000)
    report["step"] = "upload"
    with a.expect_response(lambda response: response.url.endswith("/api/jobs/upload")) as sent:
        a.locator('#tao-luot-gui button[type="submit"]').click()
    report["upload_status"] = sent.value.status
    if not sent.value.ok:
        raise RuntimeError("Upload failed")

    # The UI moves to the progress screen after upload. Read the stored job
    # through the Node API so this check does not depend on Chromium retaining the response body.
    def uploaded_job():
        return next((job for job in src_api.state()["jobs"]
                     if job["role"] == "SOURCE" and job["file_name"] == fixture.name), None)

    report["step"] = "find_uploaded_job"
    job_id = wait(uploaded_job)["job_id"]
    report["uploaded"] = True

    def job_in(api):
        return next((j for j in api.state()["jobs"] if j["job_id"] == job_id), {})

    report["step"] = "accept_offer"
    accept = b.locator("#danh-sach-nhan").get_by_role("button", name="Chấp nhận", exact=True)
    expect(accept).to_be_visible(timeout=70_000)
    with b.expect_response(lambda response: response.url.endswith("/decision")) as consent:
        accept.click()
    if not consent.value.ok:
        raise RuntimeError(f"Offer decision returned {consent.value.status}")
    report["accepted"] = True
    report["step"] = "verify_transfer"
    show(b, dst_api, "tien-do")
    deadline = time.monotonic() + 205
    try:
        while time.monotonic() < deadline:
            remote = job_in(dst_api)
            if job_in(src_api).get("state") == "COMPLETE" and remote.get("progress", {}).get("file_verified"):
                path = Path(remote["progress"]["location"])
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                if digest != hashlib.sha256(fixture.read_bytes()).hexdigest():
                    raise RuntimeError("Received data digest did not match")
                report.update(sha256=digest, received_bytes=path.stat().st_size, status="pass")
                path.unlink()
                return
            if remote.get("relay_proposal") and not report.get("relay_confirmed"):
                before = counts(src_dir, job_id)
                if any(item["profile"] == "relay" for item in before["assignments"]):
                    raise RuntimeError("Relay was scheduled before consent")
                b.get_by_role("button", name="Chuyển đường truyền").click(timeout=8000)
                with b.expect_response(lambda response: response.url.endswith("/relay")) as confirmed:
                    b.get_by_role("button", name="Xác nhận chuyển").click()
                if not confirmed.value.ok:
                    raise RuntimeError(f"Relay decision returned {confirmed.value.status}")
                report["relay_confirmed"] = True
            time.sleep(0.5)
        raise TimeoutError("Transfer did not complete")
    finally:
        report.update(counts(src_dir, job_id))
        node_errors = [job_in(api).get("error") for api in (src_api, dst_api)]
        report["node_errors"] = [error for error in node_errors if error and re.fullmatch(r"[A-Z0-9_]+", error)]


def run(install, report):
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        report["stage"] = "start"
        nodes = start_nodes(stack, install, root)
        for _, api in nodes:
            if api.request("GET", "/api/health")[1] != {
                "status": "ok", "mode": "paired", "transport_enabled": True,
            }:
                raise RuntimeError("Missing paired transport capability")
        report["installed_and_source_paired_mode"] = True
        playwright = stack.enter_context(sync_playwright())
        browser = stack.enter_context(playwright.chromium.launch())
        participants = []
        page_errors = []
        for directory, api in nodes:
            page = browser.new_context().new_page()
            page.on("pageerror", lambda _: page_errors.append("page_error"))
            show(page, api, "thiet-bi")
            participants.append((directory, page, api))
        report["stage"] = "pair"
        pair(*participants, report)
        for key, source, target in (("a_to_b", *participants), ("b_to_a", *reversed(participants))):
            report["stage"] = key
            fixture = root / f"ratatoss-123-smoke-{key}.bin"
            fixture.write_bytes(hashlib.shake_256(key.encode()).digest(1024**2))
            case = report[key] = {"status": "fail", "relay_confirmed": False}
            transfer(source, target, fixture, case)
        report["stage"] = "unpair"
        for _, page, api in participants:
            show(page, api, "thiet-bi")
        first = participants[0][1]
        first.locator("#cap-ghep-truc-tiep").get_by_role("button", name="Hủy ghép", exact=True).click()
        with first.expect_response(lambda response: response.url.endswith("/revoke")) as revoked:
            first.get_by_role("button", name="Xác nhận hủy ghép").click()
        report["unpair_status"] = revoked.value.status
        if not revoked.value.ok:
            raise RuntimeError("Unpair request failed")
        for _, page, api in participants:
            empty = page.locator("#cap-ghep-truc-tiep").get_by_text(
                "Chưa ghép trực tiếp với thiết bị nào.", exact=True,
            )
            expect(empty).to_be_visible(timeout=25_000)
            status, state, _ = api.request("GET", "/api/device-pairing")
            if status != 200 or [pair["state"] for pair in state["pairs"]] != ["REVOKED"]:
                raise RuntimeError("Peer did not record the revocation")
        report["unpair_notice"] = True
        report["stage"] = "repair"
        pair(*participants, report["repair"])
        report["page_error_count"] = len(page_errors)
        if page_errors:
            raise RuntimeError("The browser raised an uncaught error")
        report["stage"] = "complete"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--source-data", type=Path)
    parser.add_argument("--source-port", type=int)
    options = parser.parse_args()
    if options.source_data:
        serve_source(options.install, options.source_data, options.source_port)
        return
    report = {"revision": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, cwd=WORKSPACE).strip(),
              "status": "fail", "repair": {}}
    try:
        run(options.install, report)
        report["status"] = "pass"
    except Exception as exc:
        report["failure_type"] = type(exc).__name__
        report["harness_frames"] = [{"function": frame.name, "line": frame.lineno}
                                    for frame in traceback.extract_tb(exc.__traceback__)
                                    if Path(frame.filename).name == Path(__file__).name]
        print(f"Windows smoke failed during {report.get('stage')}: {type(exc).__name__}")
        # Playwright can include page text or form values in exceptions.
        sys.exit(1)
    finally:
        options.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
