import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ratatoss.link import LINK_VERSION, LINK_WINDOWS_X64_SHA256
from ratatoss.transport import DIRECT_ONLY_VERSION, DIRECT_ONLY_WINDOWS_X64_SHA256

BUILD = Path(__file__).resolve().parents[1] / "packaging" / "windows" / "build.py"
if not BUILD.is_file():
    raise unittest.SkipTest("Packaging scripts are kept outside the installed wheel")
SPEC = importlib.util.spec_from_file_location("ratatoss_windows_build", BUILD)
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)


class DirectOnlyCrocBundleTests(unittest.TestCase):
    """The installer ships the direct-only Croc of #89 as croc-direct.exe (#9)."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.distribution = self.root / "Ratatoss"
        self.distribution.mkdir()
        self.source = self.root / "croc.exe"
        self.source.write_bytes(b"synthetic direct-only croc")
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()

    def test_rejects_a_binary_other_than_the_pinned_build(self):
        self.assertNotEqual(self.digest, DIRECT_ONLY_WINDOWS_X64_SHA256)
        with self.assertRaisesRegex(ValueError, "differs from the adapter's pin"):
            build.bundle_direct_croc(self.source, self.distribution)
        self.assertFalse((self.distribution / "croc-direct.exe").exists())

    def test_rejects_a_pinned_binary_reporting_another_version(self):
        with (
            patch.object(build, "DIRECT_ONLY_WINDOWS_X64_SHA256", self.digest),
            patch.object(build.subprocess, "check_output", return_value="croc version 11.6.5\n"),
        ):
            with self.assertRaisesRegex(ValueError, "unexpected version"):
                build.bundle_direct_croc(self.source, self.distribution)

    def test_copies_the_pinned_binary_beside_upstream_croc_and_records_it(self):
        output = f"croc version {DIRECT_ONLY_VERSION}\n"
        with (
            patch.object(build, "DIRECT_ONLY_WINDOWS_X64_SHA256", self.digest),
            patch.object(build.subprocess, "check_output", return_value=output) as version,
        ):
            record = build.bundle_direct_croc(self.source, self.distribution)
        target = self.distribution / "croc-direct.exe"
        self.assertEqual(target.read_bytes(), self.source.read_bytes())
        self.assertEqual(version.call_args.args[0], [target, "--version"])
        self.assertEqual(record, {
            "version": DIRECT_ONLY_VERSION, "version_output": output.strip(),
            "executable_sha256": self.digest, "executable": "croc-direct.exe",
            "recipe": "packaging/croc-direct",
        })


class LinkSidecarBundleTests(unittest.TestCase):
    """The installer ships the ratatoss-link sidecar of #98 as ratatoss-link.exe."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.distribution = self.root / "Ratatoss"
        self.distribution.mkdir()
        self.source = self.root / "ratatoss-link.exe"
        self.source.write_bytes(b"synthetic ratatoss-link")
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()

    def test_rejects_a_binary_other_than_the_pinned_build(self):
        self.assertNotEqual(self.digest, LINK_WINDOWS_X64_SHA256)
        with self.assertRaisesRegex(ValueError, "differs from the Node's pin"):
            build.bundle_link(self.source, self.distribution)
        self.assertFalse((self.distribution / "ratatoss-link.exe").exists())

    def test_rejects_a_pinned_binary_reporting_another_version(self):
        with (
            patch.object(build, "LINK_WINDOWS_X64_SHA256", self.digest),
            patch.object(build.subprocess, "check_output", return_value="ratatoss-link version 0.0.0\n"),
        ):
            with self.assertRaisesRegex(ValueError, "unexpected version"):
                build.bundle_link(self.source, self.distribution)

    def test_copies_the_pinned_sidecar_and_records_it(self):
        output = f"ratatoss-link version {LINK_VERSION}\n"
        with (
            patch.object(build, "LINK_WINDOWS_X64_SHA256", self.digest),
            patch.object(build.subprocess, "check_output", return_value=output) as version,
        ):
            record = build.bundle_link(self.source, self.distribution)
        target = self.distribution / "ratatoss-link.exe"
        self.assertEqual(target.read_bytes(), self.source.read_bytes())
        self.assertEqual(version.call_args.args[0], [target, "--version"])
        self.assertEqual(record, {
            "version": LINK_VERSION, "version_output": output.strip(),
            "executable_sha256": self.digest, "executable": "ratatoss-link.exe",
            "recipe": "packaging/croc-direct",
        })


if __name__ == "__main__":
    unittest.main()


class DemoDataExcludedTests(unittest.TestCase):
    """Demo scenarios in ratatoss/static/preview/ stay in the checkout, as in the wheel."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.distribution = Path(directory.name) / "Ratatoss"
        self.static = self.distribution / "_internal" / "ratatoss" / "static"
        self.static.mkdir(parents=True)
        (self.static / "transfer-flow.js").write_text("export {}", encoding="utf-8")

    def test_accepts_a_bundle_without_demo_data(self):
        build.check_no_samples(self.distribution)

    def test_rejects_a_bundle_with_demo_data(self):
        (self.static / "preview").mkdir()
        (self.static / "preview" / "transfer-flow-demo.js").write_text("export {}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "transfer-flow-demo.js"):
            build.check_no_samples(self.distribution)

    def test_spec_skips_the_preview_directory(self):
        spec = BUILD.with_name("Ratatoss.spec").read_text(encoding="utf-8")
        self.assertNotIn('(str(root / "ratatoss" / "static"), "ratatoss/static")', spec)
        self.assertIn('parts[0] != "preview"', spec)
