"""Windows launcher contracts and optional smoke against an installed copy."""

import concurrent.futures
import contextlib
import http.client
import json
import logging
import logging.handlers
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

if sys.platform != "win32":
    raise unittest.SkipTest("Windows launcher tests require Windows.")

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import pywintypes
import win32api
import win32con
import win32event
import win32file
import win32job
import win32process
import win32security
import winerror
from win32com.client import Dispatch
from win32com.shell import shell, shellcon

import launcher
from launcher import (
    DATA_PERMISSION_ERROR, EXIT_DATA_PERMISSION, bind_loopback, check_web, main, open_web, terminal_menu,
)
from node_ipc import NodeDataPermissionError, NodeIPC
from ratatoss.database import APPLICATION_IDS, NODE_DATABASE_NAME, initialize_database
from ratatoss.identity import EXIT_IDENTITY, IDENTITY_ERROR_MESSAGE, IdentityError
from ratatoss.settings import LOOPBACK

INSTALL = os.environ.get("RATATOSS_TEST_WINDOWS_APP")


def get(port, path, **headers):
    with contextlib.closing(http.client.HTTPConnection(LOOPBACK, port, timeout=3)) as connection:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()


def stop_smoke_processes(job, programs):
    """Stop only installed Ratatoss processes descended from this smoke runner."""
    access = win32con.PROCESS_QUERY_LIMITED_INFORMATION | win32con.PROCESS_TERMINATE | win32con.SYNCHRONIZE
    deadline = time.monotonic() + 15
    while True:
        stopped = False
        for pid in win32job.QueryInformationJobObject(job, win32job.JobObjectBasicProcessIdList):
            try:
                handle = win32api.OpenProcess(access, False, pid)
            except pywintypes.error as exc:
                if exc.winerror not in (winerror.ERROR_INVALID_PARAMETER, winerror.ERROR_ACCESS_DENIED):
                    raise
                continue
            try:
                if not win32job.IsProcessInJob(handle, job):
                    continue
                if win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_OBJECT_0:
                    continue
                image = Path(win32process.GetModuleFileNameEx(handle, 0))
                if image in programs:
                    try:
                        win32api.TerminateProcess(handle, 1)
                    except pywintypes.error as exc:
                        if exc.winerror != winerror.ERROR_ACCESS_DENIED:
                            raise
                        if win32event.WaitForSingleObject(handle, 0) != win32event.WAIT_OBJECT_0:
                            raise
                    if win32event.WaitForSingleObject(handle, 3000) != win32event.WAIT_OBJECT_0:
                        raise TimeoutError("The smoke test's Ratatoss process did not exit.")
                    stopped = True
            finally:
                handle.Close()
        if not stopped:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("The smoke test could not clean up its Ratatoss processes.")


def run_installed_worker(web_program, terminal_program, configured, data, log):
    with open(log, "w", encoding="utf-8") as output, contextlib.redirect_stderr(output):
        try:
            InstalledStarterTests().exercise_starter(
                Path(web_program), Path(terminal_program), int(configured), Path(data),
            )
        except Exception:
            traceback.print_exc()
            raise SystemExit(1)


class LauncherTests(unittest.TestCase):
    def test_data_directory_can_reopen_its_database(self):
        ipc = NodeIPC()
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "state"
            ipc.create_data_dir(data, NODE_DATABASE_NAME)
            database = data / NODE_DATABASE_NAME
            initialize_database(database, "node")
            before = database.read_bytes()
            ipc.create_data_dir(data, NODE_DATABASE_NAME)
            self.assertEqual(database.read_bytes(), before)

    def test_node_refuses_directory_or_database_with_access_for_other_accounts(self):
        ipc = NodeIPC()
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "state"
            database = data / NODE_DATABASE_NAME
            attributes = ipc.security(inherit_acl=True)
            attributes.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                f"O:{ipc.sid_string}D:P(A;OICI;GA;;;{ipc.sid_string})(A;;GR;;;WD)",
                win32security.SDDL_REVISION_1,
            )
            win32file.CreateDirectory(str(data), attributes)
            with self.assertRaises(NodeDataPermissionError):
                ipc.create_data_dir(data, NODE_DATABASE_NAME)
            self.assertFalse(database.exists())
            data.rmdir()
            ipc.create_data_dir(data, NODE_DATABASE_NAME)
            initialize_database(database, "node")
            before = database.read_bytes()
            win32security.SetNamedSecurityInfo(
                str(database), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION,
                None, None, attributes.SECURITY_DESCRIPTOR.GetSecurityDescriptorDacl(), None,
            )
            with self.assertRaises(NodeDataPermissionError):
                ipc.create_data_dir(data, NODE_DATABASE_NAME)
            self.assertEqual(database.read_bytes(), before)

    def test_web_launcher_reports_data_permission_failure(self):
        with (
            patch("launcher.sys.argv", ["Ratatoss.exe"]),
            patch("launcher.sys.executable", "Ratatoss.exe"),
            patch("launcher.NodeIPC") as ipc,
            patch("launcher.subprocess.Popen") as launch,
            patch("launcher.message_box", return_value=2) as display,
        ):
            ipc.return_value.read_port.return_value = None
            launch.return_value.poll.return_value = EXIT_DATA_PERMISSION
            self.assertEqual(main(), 2)
            display.assert_called_once_with(DATA_PERMISSION_ERROR, 0x15)

    def test_unreadable_identity_exits_with_its_code_and_the_launcher_explains_it(self):
        with (
            patch("launcher.sys.argv", ["Ratatoss.exe", "--node"]),
            patch("launcher.NodeIPC"),
            patch("launcher.run_node", side_effect=IdentityError("broken")),
        ):
            self.assertEqual(main(), EXIT_IDENTITY)
        with (
            patch("launcher.sys.argv", ["Ratatoss.exe"]),
            patch("launcher.sys.executable", "Ratatoss.exe"),
            patch("launcher.NodeIPC") as ipc,
            patch("launcher.subprocess.Popen") as launch,
            patch("launcher.message_box", return_value=2) as display,
        ):
            ipc.return_value.read_port.return_value = None
            launch.return_value.poll.return_value = EXIT_IDENTITY
            self.assertEqual(main(), 2)
            display.assert_called_once_with(IDENTITY_ERROR_MESSAGE, 0x15)

    def test_setup_launch_waits_for_slow_node_and_reports_timeout(self):
        for args, ready_after, expected_code in ((["--from-setup"], 80, 0), ([], 80, 2),
                                                 (["--from-setup"], None, 2)):
            with self.subTest(args=args, ready_after=ready_after):
                elapsed = 0.0

                def advance(seconds):
                    nonlocal elapsed
                    elapsed += seconds

                def read_port(timeout):
                    return 45678 if ready_after is not None and elapsed >= ready_after else None

                with (
                    patch("launcher.sys.argv", ["Ratatoss.exe", *args]),
                    patch("launcher.sys.executable", "Ratatoss.exe"),
                    patch("launcher.time", SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)),
                    patch("launcher.NodeIPC") as ipc,
                    patch("launcher.subprocess.Popen") as launch,
                    patch("launcher.message_box", return_value=2) as display,
                    patch("launcher.open_web", return_value=True) as browser,
                ):
                    ipc.return_value.read_port.side_effect = read_port
                    launch.return_value.poll.return_value = None
                    self.assertEqual(main(), expected_code)
                    launch.assert_called_once()
                    if expected_code == 0:
                        browser.assert_called_once_with(45678, terminal=False)
                        display.assert_not_called()
                    else:
                        browser.assert_not_called()
                        seconds = 120 if args else 20
                        self.assertAlmostEqual(elapsed, seconds, delta=0.05)
                        display.assert_called_once()
                        self.assertIn(f"{seconds} giây", display.call_args.args[0])

    def test_mutex_allows_one_node_per_account(self):
        ipc = NodeIPC()
        ipc.mutex_name += f".test.{uuid4().hex}"

        def other_node_can_start():
            with ipc.claim_node() as claimed:
                return claimed

        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            with ipc.claim_node() as claimed:
                self.assertTrue(claimed)
                self.assertFalse(pool.submit(other_node_can_start).result(timeout=3))
            self.assertTrue(pool.submit(other_node_can_start).result(timeout=3))

    def test_port_fallback_uses_exclusive_loopback_socket(self):
        with socket.socket() as reserved, socket.socket() as server:
            configured = bind_loopback(reserved, 0)
            actual = bind_loopback(server, configured)
            self.assertNotEqual(actual, configured)
            self.assertEqual(server.getsockname(), (LOOPBACK, actual))

    def test_named_pipe_uses_account_acl_and_delivers_port_without_state_file(self):
        ipc = NodeIPC()
        ipc.pipe_name += f".test.{uuid4().hex}"
        self.assertIsNone(ipc.read_port(0.25))
        with ipc.create_pipe() as pipe:
            self.assertIsNone(ipc.read_port(0.05))
            security = win32security.GetSecurityInfo(
                pipe, win32security.SE_KERNEL_OBJECT,
                win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION,
            )
            self.assertEqual(security.GetSecurityDescriptorOwner(), ipc.sid)
            acl = security.GetSecurityDescriptorDacl()
            self.assertEqual(acl.GetAceCount(), 1)
            self.assertEqual(acl.GetAce(0)[2], ipc.sid)
            stop = threading.Event()
            worker = threading.Thread(target=ipc.publish_port, args=(pipe, 45678, stop))
            worker.start()
            try:
                for _ in range(2):
                    deadline = time.monotonic() + 2
                    while (port := ipc.read_port(0.5)) is None and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertEqual(port, 45678)
            finally:
                stop.set()
                worker.join()

    def menu_patches(self, *, console, port=45678, stopped=True, **extra):
        ipc = Mock(spec=NodeIPC)
        ipc.read_port.side_effect = lambda timeout: self.node_port
        ipc.request_stop.side_effect = lambda: self.node_port is not None
        def node_stopped():
            if stopped:
                self.node_port = None
            return stopped
        ipc.node_stopped.side_effect = node_stopped
        self.node_port = port
        def start(_ipc, **_kwargs):
            self.node_port = 45678
            return 45678
        stack = contextlib.ExitStack()
        stack.enter_context(patch("launcher.console_attached", return_value=console))
        stack.enter_context(patch("launcher.get_node_port", side_effect=start))
        stack.enter_context(patch("launcher.os.system"))
        stack.enter_context(patch("launcher.time.sleep"))
        self.browser = stack.enter_context(patch("launcher.open_web", return_value=True))
        self.display = stack.enter_context(patch("builtins.print"))
        for target, value in extra.items():
            stack.enter_context(patch(target, side_effect=value))
        return stack, ipc

    def screens(self):
        return [call.args[0] for call in self.display.call_args_list if call.args]

    def test_console_menu_moves_with_arrow_keys_and_numbers(self):
        stack, ipc = self.menu_patches(console=True, **{"launcher.read_key": ["down", "up", "enter", "x", "down", "down", "enter"]})
        with stack:
            self.assertEqual(terminal_menu(ipc), 0)
        self.browser.assert_called_once_with(45678, terminal=True)
        screens = self.screens()
        self.assertIn(f"Ratatoss đang chạy · http://{LOOPBACK}:45678/", screens[0])
        self.assertIn("\x1b[7m> 1. Mở giao diện web", screens[0])
        self.assertIn("\x1b[7m> 2. Tắt Ratatoss hoàn toàn", screens[1])
        self.assertTrue(any("Đã mở giao diện web." in screen for screen in screens))
        ipc.request_stop.assert_not_called()

    def test_console_menu_stops_the_node_after_confirmation(self):
        stack, ipc = self.menu_patches(console=True, **{"launcher.read_key": ["2", "enter", "close"]})
        with stack:
            self.assertEqual(terminal_menu(ipc), 0)
        ipc.request_stop.assert_called_once_with()
        screens = self.screens()
        self.assertTrue(any("Tắt Ratatoss? Các lượt truyền đang chạy sẽ dừng." in screen for screen in screens))
        self.assertIn("Ratatoss đang tắt", screens[-1])
        self.assertIn("Đã tắt Ratatoss.", screens[-1])
        self.assertIn("1. Bật Ratatoss và mở web", screens[-1])

    def test_console_menu_cancels_the_stop_on_another_key(self):
        stack, ipc = self.menu_patches(console=True, **{"launcher.read_key": ["2", "n", "close"]})
        with stack:
            self.assertEqual(terminal_menu(ipc), 0)
        ipc.request_stop.assert_not_called()
        self.assertIn("Đã hủy.", self.screens()[-1])

    def test_console_menu_reports_a_node_that_does_not_stop(self):
        stack, ipc = self.menu_patches(console=True, stopped=False, **{"launcher.read_key": ["2", "y", "close"]})
        with stack, patch("launcher.time.monotonic", side_effect=[0, 0, launcher.STOP_TIMEOUT + 1]):
            self.assertEqual(terminal_menu(ipc), 0)
        self.assertIn(f"Ratatoss chưa tắt sau {launcher.STOP_TIMEOUT} giây.", self.screens()[-1])

    def test_terminal_does_not_start_a_stopped_node_until_asked(self):
        stack, ipc = self.menu_patches(console=True, port=None, **{"launcher.read_key": ["close"]})
        with stack:
            self.assertEqual(terminal_menu(ipc), 0)
        self.browser.assert_not_called()
        screen = self.screens()[0]
        self.assertIn("Ratatoss đang tắt", screen)
        self.assertIn("1. Bật Ratatoss và mở web", screen)

    def test_numbered_menu_opens_web_and_stops_with_y(self):
        stack, ipc = self.menu_patches(console=False, **{"builtins.input": ["1", "2", "y", "3"]})
        with stack:
            self.assertEqual(terminal_menu(ipc), 0)
        self.browser.assert_called_once_with(45678, terminal=True)
        ipc.request_stop.assert_called_once_with()
        output = "\n".join(self.screens())
        self.assertIn(f"http://{LOOPBACK}:45678/", output)
        self.assertIn("Đã tắt Ratatoss.", output)
        with patch("os.startfile") as launch:
            self.assertTrue(open_web(45678, terminal=False))
        launch.assert_called_once_with(f"http://{LOOPBACK}:45678/")

    def test_numbered_menu_keeps_the_node_without_y(self):
        stack, ipc = self.menu_patches(console=False, **{"builtins.input": ["2", "n", "3"]})
        with stack:
            self.assertEqual(terminal_menu(ipc), 0)
        ipc.request_stop.assert_not_called()
        self.assertIn("Đã hủy.", "\n".join(self.screens()))

    def test_stop_event_shuts_the_server_down(self):
        ipc = NodeIPC()
        ipc.stop_name = rf"Local\Ratatoss.Test.Stop.{os.getpid()}"
        server, stop = Mock(should_exit=False), threading.Event()
        with ipc.create_stop_event() as event:
            watcher = threading.Thread(target=launcher.exit_on_stop_request, args=(event, server, stop))
            watcher.start()
            self.assertTrue(ipc.request_stop())
            watcher.join(5)
        self.assertFalse(watcher.is_alive())
        self.assertTrue(server.should_exit)
        self.assertFalse(ipc.request_stop())


class NodeFileLogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name)
        logger = logging.getLogger("ratatoss")
        handlers, level = list(logger.handlers), logger.level

        def restore():
            for handler in logger.handlers[:]:
                if handler not in handlers:
                    logger.removeHandler(handler)
                    handler.close()
            logger.setLevel(level)
        self.addCleanup(restore)

    def read_log(self):
        for handler in logging.getLogger("ratatoss").handlers:
            handler.flush()
        return (self.data_dir / "logs" / "node.log").read_text(encoding="utf-8")

    def test_node_writes_app_logs_to_a_file_in_the_data_directory(self):
        launcher.configure_file_log(self.data_dir)
        logging.getLogger("ratatoss.agent").warning("TX batch %d stopped: reason=%s", 3, "TRANSPORT_TIMEOUT")
        logging.getLogger("ratatoss.agent").info("RX batch %d stopped: reason=%s", 4, "AGENT_STOPPING")
        text = self.read_log()
        self.assertIn("WARNING ratatoss.agent TX batch 3 stopped: reason=TRANSPORT_TIMEOUT", text)
        self.assertIn("INFO ratatoss.agent RX batch 4 stopped: reason=AGENT_STOPPING", text)

    def test_exception_records_keep_location_but_not_message_text(self):
        launcher.configure_file_log(self.data_dir)
        try:
            raise OSError(r"C:\Users\someone\private\report.pdf code=7-alpha-beta-gamma")
        except OSError:
            logging.getLogger("ratatoss.agent").exception("Node agent tick failed")
        text = self.read_log()
        self.assertIn("Node agent tick failed", text)
        self.assertIn("OSError", text)
        self.assertIn("test_launcher.py", text)
        self.assertNotIn("report.pdf", text)
        self.assertNotIn("7-alpha-beta-gamma", text)

    def test_repeated_setup_writes_each_record_once_and_rotates(self):
        launcher.configure_file_log(self.data_dir)
        launcher.configure_file_log(self.data_dir)
        logging.getLogger("ratatoss.store").warning("once")
        self.assertEqual(self.read_log().count("once"), 1)
        handler, = [item for item in logging.getLogger("ratatoss").handlers
                    if isinstance(item, logging.handlers.RotatingFileHandler)]
        self.assertGreater(handler.maxBytes, 0)
        self.assertGreater(handler.backupCount, 0)


@unittest.skipUnless(INSTALL, "Set RATATOSS_TEST_WINDOWS_APP to an installed starter to run this smoke.")
class InstalledStarterTests(unittest.TestCase):
    def test_packaged_sqlite_schemas_match_canonical_sources(self):
        schemas = Path(INSTALL) / "_internal" / "ratatoss" / "_sql"
        for name in ("node.sql", "controller.sql"):
            with self.subTest(name=name):
                self.assertEqual((schemas / name).read_bytes(), (ROOT / "spec" / "db" / name).read_bytes())

    def test_packaged_shortcut_targets_share_one_node_and_serve_resources(self):
        root = Path(INSTALL).resolve()
        programs = {
            "web": root / "Ratatoss.exe",
            "terminal": root / "Ratatoss-Terminal.exe",
        }
        start_menu = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAMS, None, 0)) / "Ratatoss"
        shortcuts = {
            "web": start_menu / "Ratatoss.lnk",
            "terminal": start_menu / "Ratatoss Terminal.lnk",
        }
        windows_shell = Dispatch("WScript.Shell")
        local_app_data = Path(shell.SHGetFolderPath(0, shellcon.CSIDL_LOCAL_APPDATA, None, 0)).resolve()
        for role, shortcut in shortcuts.items():
            self.assertTrue(shortcut.is_file(), str(shortcut))
            self.assertTrue(programs[role].is_file())
            properties = windows_shell.CreateShortcut(str(shortcut))
            self.assertEqual(Path(properties.TargetPath).resolve(), programs[role])
            self.assertEqual(Path(properties.WorkingDirectory).resolve(), local_app_data)
            self.assertEqual(properties.Arguments, "")
        ipc = NodeIPC()
        with ipc.claim_node() as available:
            self.assertTrue(available, "Stop the existing starter before running the installed smoke.")

        with tempfile.TemporaryDirectory() as workdir, socket.socket() as reserved:
            configured = bind_loopback(reserved, 0)
            data = Path(workdir) / "data"
            fixture_env = {**os.environ, "RATATOSS_NODE_PORT": str(configured),
                           "RATATOSS_NODE_DATA_DIR": str(data),
                           "PATH": str(Path(os.environ["SystemRoot"]) / "System32")}
            fixture_env.pop("PYTHONHOME", None)
            fixture_env.pop("PYTHONPATH", None)

            # Assign the suspended worker before even the venv redirector can
            # create a child. Launcher and detached Node processes inherit the job.
            code = (
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from test_launcher import run_installed_worker; run_installed_worker(*sys.argv[2:])"
            )
            log = Path(workdir) / "installed-smoke.log"
            command = subprocess.list2cmdline([
                sys.executable, "-c", code, str(Path(__file__).resolve().parent),
                str(programs["web"]), str(programs["terminal"]), str(configured), str(data), str(log),
            ])
            job = win32job.CreateJobObject(None, "")
            try:
                worker, thread, _, _ = win32process.CreateProcess(
                    sys.executable, command, None, None, False,
                    win32con.CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW,
                    fixture_env, workdir, win32process.STARTUPINFO(),
                )
                try:
                    win32job.AssignProcessToJobObject(job, worker)
                    win32process.ResumeThread(thread)
                    if win32event.WaitForSingleObject(worker, 100_000) != win32event.WAIT_OBJECT_0:
                        raise TimeoutError("The installed smoke worker did not finish.")
                    exit_code = win32process.GetExitCodeProcess(worker)
                    if exit_code:
                        details = log.read_text(encoding="utf-8") if log.is_file() else ""
                        self.fail(f"Installed smoke worker exited with {exit_code}.\n{details}")
                finally:
                    if win32event.WaitForSingleObject(worker, 0) != win32event.WAIT_OBJECT_0:
                        win32api.TerminateProcess(worker, 1)
                        win32event.WaitForSingleObject(worker, 3000)
                    thread.Close()
                    worker.Close()
            finally:
                try:
                    stop_smoke_processes(job, programs.values())
                finally:
                    job.Close()

    def exercise_starter(self, web_program, terminal_program, configured, data):
        def launch(program, menu=""):
            result = subprocess.run(
                [program], input=menu, capture_output=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            web = pool.submit(launch, web_program)
            terminal = pool.submit(launch, terminal_program, "1\n3\n")
            web.result()
            status = terminal.result()
        database = data / NODE_DATABASE_NAME
        self.assertTrue(database.is_file(), "Another starter may have won the mutex.")
        self.assertIn("Chưa kết nối điều phối", status)
        port = int(re.search(r"http://127\.0\.0\.1:(\d+)/", status)[1])
        self.assertNotEqual(port, configured)
        self.assertEqual(NodeIPC().read_port(2), port)
        self.assertTrue(check_web(port))
        health, body = get(port, "/api/health", Origin=f"http://{LOOPBACK}:{port}")
        self.assertEqual(health, 200)
        self.assertEqual(json.loads(body), {"status": "ok", "mode": "paired", "transport_enabled": True})
        self.assertEqual(get(port, "/", Host=f"{LOOPBACK}:{configured}")[0], 403)
        self.assertEqual(get(port, "/", Origin=f"http://{LOOPBACK}:{configured}")[0], 403)
        self.assertEqual(get(port, "/", Origin="https://example.invalid")[0], 403)

        launch(web_program)
        self.assertIn(f"http://{LOOPBACK}:{port}/", launch(terminal_program, "3\n"))
        with tempfile.TemporaryDirectory() as reference_dir:
            reference = Path(reference_dir) / NODE_DATABASE_NAME
            initialize_database(reference, "node")
            with (contextlib.closing(sqlite3.connect(reference)) as expected,
                  contextlib.closing(sqlite3.connect(database)) as db):
                self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], APPLICATION_IDS["node"])
                self.assertEqual(db.execute("PRAGMA user_version").fetchone(),
                                 expected.execute("PRAGMA user_version").fetchone())
