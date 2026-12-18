"""Launch or connect to the packaged Ratatoss starter."""

import ctypes
import errno
import http.client
import logging
import logging.handlers
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import pywintypes
import uvicorn
import win32event

from node_ipc import NodeDataPermissionError, NodeIPC
from ratatoss.__main__ import prepare_node
from ratatoss.database import NODE_DATABASE_NAME
from ratatoss.identity import EXIT_IDENTITY, IDENTITY_ERROR_MESSAGE, IdentityError
from ratatoss.settings import LOOPBACK, NodeSettings

START_TIMEOUT = 20
# Allow headroom for the observed 78-second cold start on the offline Windows VM.
SETUP_START_TIMEOUT = 120
START_ERROR = (
    "Không khởi động được Ratatoss. Hãy kiểm tra quyền ghi thư mục dữ liệu "
    "và dung lượng đĩa, rồi thử lại."
)
DATA_PERMISSION_ERROR = (
    "Thư mục dữ liệu Ratatoss hoặc tệp SQLite hiện có chưa được bảo vệ theo tài khoản. "
    "Hãy kiểm tra quyền truy cập hoặc chọn thư mục dữ liệu riêng, rồi thử lại."
)
EXIT_DATA_PERMISSION = 3
EXECUTABLE = "Ratatoss.exe"
# Bounded so a long test run cannot fill the disk: about 20 MiB in all.
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3


class NodeStartupTimeout(TimeoutError):
    """The launcher did not receive a ready port before its deadline."""


class NodeIdentityUnreadable(OSError):
    """The Node stopped because device-identity.json exists but cannot be used."""


def bind_loopback(listener, port):
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        listener.bind((LOOPBACK, port))
    except OSError as exc:
        # Windows can report WSAEACCES for a port held with SO_EXCLUSIVEADDRUSE.
        if exc.errno not in (errno.WSAEADDRINUSE, errno.WSAEACCES):
            raise
        listener.bind((LOOPBACK, 0))
    listener.listen()
    return listener.getsockname()[1]


def check_web(port):
    for path, expected_type in (("/", "text/html"), ("/style.css", "text/css"),
                                ("/api/health", "application/json")):
        connection = http.client.HTTPConnection(LOOPBACK, port, timeout=0.5)
        try:
            connection.request("GET", path, headers={"Host": f"{LOOPBACK}:{port}"})
            response = connection.getresponse()
            if (response.status != 200
                    or not response.getheader("Content-Type", "").startswith(expected_type)
                    or not response.read(1)):
                return False
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()
    return True


def publish_when_ready(ipc, pipe, server, port, stop):
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline and not stop.is_set():
        if server.started and check_web(port):
            try:
                ipc.publish_port(pipe, port, stop)
            except pywintypes.error:
                server.should_exit = True
            return
        stop.wait(0.05)
    server.should_exit = True


class LocationOnlyFormatter(logging.Formatter):
    """Write an exception's type and code locations, never its message text.

    Exception messages can carry file paths or values from the user.
    """

    def formatException(self, ei):
        kind, _value, tb = ei
        frames = [f"  at {Path(frame.filename).name}:{frame.lineno} in {frame.name}"
                  for frame in traceback.extract_tb(tb)]
        return "\n".join((f"{kind.__module__}.{kind.__qualname__}", *frames))


def configure_file_log(data_dir):
    """Keep Ratatoss log records in the protected data directory.

    The packaged Node has no console, so its stop reasons would otherwise be lost.
    Ratatoss loggers record fixed codes and numbers, never session codes or tokens.
    """
    logger = logging.getLogger("ratatoss")
    path = Path(data_dir) / "logs" / "node.log"
    for handler in logger.handlers:
        if isinstance(handler, logging.handlers.RotatingFileHandler) and Path(handler.baseFilename) == path:
            return
    path.parent.mkdir(exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
                                                   encoding="utf-8", delay=True)
    handler.setFormatter(LocationOnlyFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def run_node(ipc):
    with ipc.claim_node() as claimed:
        if not claimed:
            return 0

        settings = NodeSettings.load()
        ipc.create_data_dir(settings.data_dir, NODE_DATABASE_NAME)
        configure_file_log(settings.data_dir)
        with (socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, ipc.create_pipe() as pipe,
              ipc.create_stop_event() as stop_event):
            port = bind_loopback(listener, settings.port)
            bundle = Path(sys.executable).parent
            app = prepare_node(settings, port, bundled_croc=bundle / "croc.exe",
                               bundled_direct_croc=bundle / "croc-direct.exe",
                               bundled_link=bundle / "ratatoss-link.exe")
            server = uvicorn.Server(uvicorn.Config(
                app, loop="asyncio", http="h11", proxy_headers=False, log_config=None, access_log=False,
            ))
            stop = threading.Event()
            publisher = threading.Thread(target=publish_when_ready, args=(ipc, pipe, server, port, stop))
            watcher = threading.Thread(target=exit_on_stop_request, args=(stop_event, server, stop))
            publisher.start()
            watcher.start()
            try:
                server.run(sockets=[listener])
            finally:
                stop.set()
                publisher.join()
                watcher.join()
            return 0 if server.started else 2


def exit_on_stop_request(stop_event, server, stop):
    """Shut the server down gracefully (lifespan stops the agent) when the Terminal asks."""
    while not stop.is_set():
        if win32event.WaitForSingleObject(stop_event, 200) == win32event.WAIT_OBJECT_0:
            server.should_exit = True
            return


def get_node_port(ipc, *, timeout=START_TIMEOUT):
    port = ipc.read_port(0.25)
    if port is not None:
        return port

    executable = Path(sys.executable).with_name(EXECUTABLE)
    process = subprocess.Popen(
        [str(executable), "--node"],
        cwd=executable.parent,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
    )
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        port = ipc.read_port(min(0.25, remaining))
        if port is not None:
            return port
        code = process.poll()
        if code == EXIT_DATA_PERMISSION:
            raise NodeDataPermissionError()
        if code == EXIT_IDENTITY:
            raise NodeIdentityUnreadable()
        time.sleep(0.05)
    raise NodeStartupTimeout(f"Ratatoss chưa báo sẵn sàng sau {timeout} giây. Hãy thử lại.")


def message_box(message, flags):
    return ctypes.windll.user32.MessageBoxW(None, message, "Ratatoss", flags)


def startup_error(exc):
    if isinstance(exc, NodeStartupTimeout):
        return str(exc)
    if isinstance(exc, NodeIdentityUnreadable):
        return IDENTITY_ERROR_MESSAGE
    return DATA_PERMISSION_ERROR if isinstance(exc, NodeDataPermissionError) else START_ERROR


def open_web(port, *, terminal):
    url = f"http://{LOOPBACK}:{port}/"
    while True:
        try:
            # Restore the Windows DLL search order for the external browser.
            runtime = getattr(sys, "_MEIPASS", None)
            if runtime is not None:
                ctypes.windll.kernel32.SetDllDirectoryW(None)
            try:
                os.startfile(url)
            finally:
                if runtime is not None:
                    ctypes.windll.kernel32.SetDllDirectoryW(ctypes.c_wchar_p(runtime))
            return True
        except OSError:
            message = f"Không mở được trình duyệt. Hãy mở địa chỉ này thủ công:\n{url}"
            if terminal:
                print(message, flush=True)
                return False
            if message_box(message, 0x15) != 4:  # MB_RETRYCANCEL | MB_ICONWARNING, IDRETRY
                return False


STOP_TIMEOUT = 20
MENU_RULE = "=" * 46
MENU_HINT = "  ↑↓ chọn · Enter xác nhận · 1-3 chọn nhanh · Esc đóng"


def console_attached():
    """True in a real console window; piped input keeps the numbered menu."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def read_key():
    """Read one key press: "up", "down", "enter", "close" or the typed character."""
    import msvcrt

    key = msvcrt.getwch()
    if key in ("\x00", "\xe0"):
        return {"H": "up", "P": "down"}.get(msvcrt.getwch())
    return {"\r": "enter", "\x1b": "close", "\x03": "close"}.get(key, key)


def running_port(ipc):
    """Port of this account's Node, or None. Never starts a Node."""
    return ipc.read_port(0.5)


def status_lines(port):
    if port is None:
        return ["Ratatoss đang tắt"]
    return [f"Ratatoss đang chạy · http://{LOOPBACK}:{port}/", "Starter · Chưa kết nối điều phối"]


def menu_items(port):
    return ("Mở giao diện web" if port is not None else "Bật Ratatoss và mở web",
            "Tắt Ratatoss hoàn toàn", "Đóng menu")


def stop_node(ipc):
    """Ask the Node to stop and wait until it has released the account mutex."""
    if not ipc.request_stop():
        return ipc.node_stopped()
    deadline = time.monotonic() + STOP_TIMEOUT
    while time.monotonic() < deadline:
        if ipc.node_stopped():
            return True
        time.sleep(0.2)
    return False


def open_or_start(ipc):
    """Start the Node when needed, open the web UI and return (port, notice)."""
    try:
        port = get_node_port(ipc)
    except (OSError, pywintypes.error) as exc:
        return None, startup_error(exc)
    opened = open_web(port, terminal=True)
    return port, "Đã mở giao diện web." if opened else f"Hãy mở thủ công: http://{LOOPBACK}:{port}/"


def shut_down(ipc, port):
    """Return (port, notice) after a confirmed stop request."""
    if port is None:
        return None, "Ratatoss đang tắt."
    if stop_node(ipc):
        return None, "Đã tắt Ratatoss. Mở lại bằng biểu tượng Ratatoss hoặc mục 1."
    return running_port(ipc), f"Ratatoss chưa tắt sau {STOP_TIMEOUT} giây. Hãy thử lại."


def render_menu(port, selected, notice, confirm=False):
    lines = ["\x1b[2J\x1b[H" + MENU_RULE, "  Ratatoss Terminal"]
    lines += [f"  {line}" for line in status_lines(port)]
    lines += [MENU_RULE, ""]
    for index, label in enumerate(menu_items(port)):
        if index == selected:
            lines.append(f" \x1b[7m> {index + 1}. {label}\x1b[0m")
        else:
            lines.append(f"   {index + 1}. {label}")
    if confirm:
        lines += ["", "  Tắt Ratatoss? Các lượt truyền đang chạy sẽ dừng.",
                  "  Enter hoặc Y: tắt · phím khác: hủy"]
    else:
        lines += ["", MENU_HINT]
    if notice:
        lines += ["", f"  {notice}"]
    print("\n".join(lines), flush=True)


def interactive_menu(ipc):
    """Arrow-key menu under a status header, in the style of a console dashboard."""
    os.system("")  # Turn on ANSI escape handling in the classic Windows console.
    port, selected, notice = running_port(ipc), 0, ""
    while True:
        render_menu(port, selected, notice)
        key = read_key()
        if key in ("up", "down"):
            selected = (selected + (1 if key == "down" else -1)) % 3
            continue
        if key in ("1", "2", "3"):
            selected = int(key) - 1
        elif key == "close":
            return 0
        elif key != "enter":
            continue
        if selected == 2:
            print("\x1b[2J\x1b[H", end="", flush=True)
            return 0
        if selected == 0:
            port, notice = open_or_start(ipc)
            continue
        port = running_port(ipc)
        if port is not None:
            render_menu(port, selected, "", confirm=True)
            if read_key() not in ("enter", "y", "Y"):
                notice = "Đã hủy."
                continue
        port, notice = shut_down(ipc, port)


def numbered_menu(ipc):
    """Line-based menu for piped input, as used by scripts and the installed smoke."""
    port = running_port(ipc)
    while True:
        print("\n" + "\n".join(status_lines(port)), flush=True)
        print("\n".join(f"{index + 1}. {label}" for index, label in enumerate(menu_items(port))), flush=True)
        try:
            choice = input("Chọn 1, 2 hoặc 3: ").strip()
            if choice == "3":
                return 0
            if choice == "1":
                port, notice = open_or_start(ipc)
            elif choice == "2":
                port = running_port(ipc)
                if port is not None and input("Gõ y để tắt Ratatoss: ").strip().lower() != "y":
                    notice = "Đã hủy."
                else:
                    port, notice = shut_down(ipc, port)
            else:
                continue
        except (EOFError, KeyboardInterrupt):
            return 0
        print(notice, flush=True)


def terminal_menu(ipc):
    return interactive_menu(ipc) if console_attached() else numbered_menu(ipc)


def main():
    ipc = NodeIPC()
    if sys.argv[1:] == ["--node"]:
        try:
            return run_node(ipc)
        except NodeDataPermissionError:
            return EXIT_DATA_PERMISSION
        except IdentityError:
            return EXIT_IDENTITY
        except (OSError, ValueError, sqlite3.Error, pywintypes.error):
            return 2

    if Path(sys.executable).stem.lower() == "ratatoss-terminal":
        if not sys.stdout.isatty():
            sys.stdout.reconfigure(encoding="utf-8")
        return terminal_menu(ipc)

    timeout = SETUP_START_TIMEOUT if sys.argv[1:] == ["--from-setup"] else START_TIMEOUT
    while True:
        try:
            return 0 if open_web(get_node_port(ipc, timeout=timeout), terminal=False) else 1
        except (OSError, pywintypes.error) as exc:
            if message_box(startup_error(exc), 0x15) != 4:
                return 2


if __name__ == "__main__":
    raise SystemExit(main())
