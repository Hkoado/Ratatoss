"""The macOS launcher keeps the detached Node's log records in the data directory (#183)."""

import importlib.util
import logging
import logging.handlers
import os
import socket
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "packaging" / "macos" / "launcher.py"


def load_launcher():
    spec = importlib.util.spec_from_file_location("macos_launcher_under_test", SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipIf(sys.platform == "win32", "macOS launcher uses POSIX-only modules")
@unittest.skipUnless(SOURCE.is_file(), "packaging sources are not shipped with the installed-package test copy")
class MacNodeFileLogTests(unittest.TestCase):
    def setUp(self):
        self.launcher = load_launcher()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data_dir = Path(temporary.name).resolve() / "data"
        self.data_dir.mkdir(mode=0o700)
        logger = logging.getLogger("ratatoss")
        handlers, level = list(logger.handlers), logger.level

        def restore():
            for handler in logger.handlers[:]:
                if handler not in handlers:
                    logger.removeHandler(handler)
                    handler.close()
            logger.setLevel(level)
        self.addCleanup(restore)

    def log_path(self):
        return self.data_dir / "logs" / "node.log"

    def read_log(self):
        for handler in logging.getLogger("ratatoss").handlers:
            handler.flush()
        return self.log_path().read_text(encoding="utf-8")

    def serve(self, server):
        with socket.socket() as listener, \
                patch.dict(os.environ, {"RATATOSS_NODE_DATA_DIR": str(self.data_dir)}), \
                patch.object(self.launcher, "bundled_executables", return_value={}), \
                patch.object(self.launcher.uvicorn, "Server", server):
            listener.bind(("127.0.0.1", 0))
            return self.launcher.serve(os.dup(listener.fileno()))

    def test_node_still_starts_when_its_log_cannot_be_written(self):
        served = []

        class FakeServer:
            started = True

            def __init__(self, config):
                pass

            def run(self, sockets):
                served.append(len(sockets))
                logging.getLogger("ratatoss.agent").warning("still running")

        logs = self.log_path().parent

        def shared():
            logs.mkdir()
            logs.chmod(0o755)

        for name, prepare in (("shared directory", shared), ("plain file", logs.touch)):
            with self.subTest(name):
                prepare()
                self.assertEqual(self.serve(FakeServer), 0)
                self.assertEqual(served.pop(), 1)
                self.assertFalse(self.log_path().exists(), "a refused directory must stay unused")
                logs.rmdir() if logs.is_dir() else logs.unlink()

    def test_detached_node_writes_its_log_records_to_the_data_directory(self):
        test = self

        class FakeServer:
            started = True

            def __init__(self, config):
                pass

            def run(self, sockets):
                test.assertEqual(len(sockets), 1)
                logging.getLogger("ratatoss.agent").warning(
                    "TX batch %d stopped: reason=%s", 3, "DIRECT_PATH_UNAVAILABLE")

        self.assertEqual(self.serve(FakeServer), 0)

        self.assertIn("WARNING ratatoss.agent TX batch 3 stopped: reason=DIRECT_PATH_UNAVAILABLE",
                      self.read_log())
        mode = stat.S_IMODE(self.log_path().parent.stat().st_mode)
        self.assertEqual(mode & 0o077, 0, oct(mode))

    def test_exception_records_keep_location_but_not_message_text(self):
        self.launcher.configure_file_log(self.data_dir)
        try:
            raise OSError("/Users/someone/private/report.pdf code=7-alpha-beta-gamma 198.51.100.7")
        except OSError:
            logging.getLogger("ratatoss.agent").exception("Node agent tick failed")
        text = self.read_log()
        self.assertIn("Node agent tick failed", text)
        self.assertIn("OSError", text)
        self.assertIn("test_macos_launcher.py", text)
        for secret in ("report.pdf", "7-alpha-beta-gamma", "198.51.100.7", "/Users/someone"):
            self.assertNotIn(secret, text)

    def test_repeated_setup_writes_each_record_once_and_rotates_within_a_bound(self):
        self.launcher.configure_file_log(self.data_dir)
        self.launcher.configure_file_log(self.data_dir)
        logging.getLogger("ratatoss.store").warning("once")
        self.assertEqual(self.read_log().count("once"), 1)
        handler, = [item for item in logging.getLogger("ratatoss").handlers
                    if isinstance(item, logging.handlers.RotatingFileHandler)]
        self.assertGreater(handler.maxBytes, 0)
        self.assertGreater(handler.backupCount, 0)
        self.assertLessEqual(handler.maxBytes * (handler.backupCount + 1), 32 * 1024 * 1024)

    def test_rotation_keeps_a_bounded_number_of_files(self):
        self.launcher.configure_file_log(self.data_dir)
        handler, = [item for item in logging.getLogger("ratatoss").handlers
                    if isinstance(item, logging.handlers.RotatingFileHandler)]
        handler.maxBytes = 200
        for index in range(100):
            logging.getLogger("ratatoss.agent").warning("record %03d reason=%s", index, "TRANSPORT_TIMEOUT")
        names = sorted(path.name for path in self.log_path().parent.iterdir())
        self.assertEqual(names, ["node.log", *(f"node.log.{n}" for n in range(1, handler.backupCount + 1))])


if __name__ == "__main__":
    unittest.main()
