"""Open the local UI or print its URL, sharing one Node per macOS account."""

import errno
import fcntl
import http.client
import json
import logging
import logging.handlers
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import traceback
from pathlib import Path

import uvicorn

from ratatoss.__main__ import main as run_cli, prepare_node
from ratatoss.app import create_app
from ratatoss.database import NODE_DATABASE_NAME, initialize_database
from ratatoss.identity import EXIT_IDENTITY, IDENTITY_ERROR_MESSAGE, IdentityError, load_or_create_identity
from ratatoss.settings import LOOPBACK, NodeSettings

# Bounded so a long test run cannot fill the disk: about 20 MiB in all.
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3


def private_directory(path):
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"Thư mục phải thuộc tài khoản hiện tại và có quyền 700: {path}")


def private_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "r+")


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
    """Keep Ratatoss log records in the account's private data directory.

    The bundled Node runs detached with stdout and stderr closed, so its stop
    reasons would otherwise be lost. Ratatoss loggers record fixed codes and
    numbers, never session codes or tokens.
    """
    logger = logging.getLogger("ratatoss")
    path = Path(data_dir) / "logs" / "node.log"
    for handler in logger.handlers:
        if isinstance(handler, logging.handlers.RotatingFileHandler) and Path(handler.baseFilename) == path:
            return
    private_directory(path.parent)
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
                                                   encoding="utf-8", delay=True)
    handler.setFormatter(LocationOnlyFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


def bundled_executables():
    bundle = Path(sys.executable).parent
    link = bundle / "ratatoss-link"
    if not link.is_file():
        return {}
    return {"bundled_croc": bundle / "croc", "bundled_direct_croc": bundle / "croc-direct",
            "bundled_link": link}


def running_health(port):
    client = http.client.HTTPConnection(LOOPBACK, port, timeout=0.4)
    try:
        client.request("GET", "/api/health")
        response = client.getresponse()
        return json.load(response) if response.status == 200 else {}
    except (OSError, http.client.HTTPException, ValueError):
        return {}
    finally:
        client.close()


def wait_ready(port, process=None, *, paired=False, expect_transfer=False):
    modes = ("paired", "node") if paired else ("starter",)
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if process is not None and (code := process.poll()) is not None:
            if code == EXIT_IDENTITY:
                raise RuntimeError(IDENTITY_ERROR_MESSAGE)
            raise RuntimeError("Node dừng khi khởi động. Hãy kiểm tra thư mục dữ liệu và SQLite.")
        health = running_health(port)
        mode = health.get("mode")
        if expect_transfer and mode == "paired" and not health.get("transport_enabled"):
            if process is not None:
                raise RuntimeError("Bản cài chưa nạp được Croc direct-only.")
            raise RuntimeError("Một bản Ratatoss khác đang chạy. Hãy đăng xuất rồi mở lại ứng dụng.")
        if mode in modes:
            return port
        if mode in ("starter", "paired", "node"):
            raise RuntimeError("Một bản Ratatoss khác đang chạy. Hãy đăng xuất rồi mở lại ứng dụng.")
        time.sleep(0.1)
    raise TimeoutError("Hết thời gian chờ Node.")


def node_port():
    state = Path.home() / "Library" / "Application Support" / "Ratatoss"
    executables = bundled_executables()
    paired = bool(executables)
    expect_transfer = paired and executables["bundled_direct_croc"].is_file()
    private_directory(state)
    # Serialize launchers; the child inherits the second flock for its entire lifetime.
    with private_file(state / "launch.lock") as launch, private_file(state / "node.lock") as node:
        fcntl.flock(launch, fcntl.LOCK_EX)
        try:
            fcntl.flock(node, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return wait_ready(int(node.read()), paired=paired, expect_transfer=expect_transfer)

        settings = NodeSettings.load()
        private_directory(settings.data_dir)
        with socket.socket() as listener:
            try:
                listener.bind((LOOPBACK, settings.port))
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise
                listener.bind((LOOPBACK, 0))
            listener.listen()
            port = listener.getsockname()[1]
            node.seek(0)
            node.truncate()
            node.write(str(port))
            node.flush()
            process = subprocess.Popen(
                [sys.executable, "--node", str(listener.fileno())],
                pass_fds=(node.fileno(), listener.fileno()), start_new_session=True,
                cwd=state, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
            )
            try:
                return wait_ready(port, process, paired=paired, expect_transfer=expect_transfer)
            except (RuntimeError, TimeoutError, KeyboardInterrupt):
                process.terminate()
                raise


def serve(fd):
    settings = NodeSettings.load()
    try:
        configure_file_log(settings.data_dir)
    except OSError:
        pass  # Logs only help diagnosis. An unsafe or unwritable folder must not stop the Node.
    executables = bundled_executables()
    try:
        if not executables:
            identity = load_or_create_identity(settings.data_dir)
            initialize_database(settings.data_dir / NODE_DATABASE_NAME, "node")
        with socket.socket(fileno=fd) as listener:
            port = listener.getsockname()[1]
            if executables:
                app = prepare_node(settings, port, **executables)
            else:
                app = create_app(port, identity=identity)
            server = uvicorn.Server(uvicorn.Config(
                app, loop="asyncio", http="h11", ws="none", proxy_headers=False,
                log_config=None, access_log=False,
            ))
            server.run(sockets=[listener])
            return 0 if server.started else 1
    except IdentityError:
        return EXIT_IDENTITY


def terminal_menu():
    while True:
        try:
            choice = input("1. Mở web    2. Xem trạng thái    3. Đóng menu\nChọn: ").strip()
        except (EOFError, KeyboardInterrupt):
            return
        if choice == "3":
            return
        if choice in ("1", "2"):
            url = f"http://{LOOPBACK}:{node_port()}/"
            if choice == "1":
                subprocess.run(["/usr/bin/open", url], check=True)
            else:
                print(f"Ratatoss đang chạy · {url}", flush=True)


def main(args):
    os.umask(0o077)
    if len(args) == 2 and args[0] == "--node":
        return serve(int(args[1]))
    if args[:1] == ["--cli"]:
        return run_cli(args[1:] or ["--help"], **bundled_executables())
    if args not in ([], ["--status"], ["--terminal"]):
        print("Ratatoss [--status | --terminal | --cli [command ...]]", file=sys.stderr)
        return 2
    try:
        if args == ["--terminal"]:
            terminal_menu()
            return 0
        url = f"http://{LOOPBACK}:{node_port()}/"
        if args:
            print(url, flush=True)
        else:
            subprocess.run(["/usr/bin/open", url], check=True)
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        if args:
            print(str(exc), file=sys.stderr)
        else:
            subprocess.run(["/usr/bin/osascript", "-e", "on run argv", "-e",
                            'display alert "Ratatoss" message (item 1 of argv) as critical',
                            "-e", "end run", "--", str(exc)])
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
