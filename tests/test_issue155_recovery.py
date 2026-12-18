import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from ratatoss.pair_credentials import PairCredentials
from ratatoss.store import NodeStore


class UploadRecoveryTests(unittest.TestCase):
    def test_restart_reclaims_browser_upload_under_exclusive_store_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with NodeStore(root):
                interrupted = Path(tempfile.mkdtemp(prefix=".upload-", dir=root))
                (interrupted / "fixture.bin").write_bytes(b"partial")
                unrelated = root / "unrelated-directory"
                unrelated.mkdir()
                non_directory = root / ".upload-not-a-directory"
                non_directory.write_bytes(b"preserve")
                with self.assertRaises(OSError):
                    NodeStore(root)
                self.assertTrue(interrupted.is_dir())
            with NodeStore(root):
                self.assertFalse(interrupted.exists())
                self.assertTrue(unrelated.is_dir())
                self.assertEqual(non_directory.read_bytes(), b"preserve")


@unittest.skipUnless(os.name == "nt", "Windows DACL regression")
class WindowsPairCredentialTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.device = str(uuid4())
        self.token = "b" * 64

    def assert_private(self, path):
        output = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference = 'Stop'; $acl = [System.IO.File]::GetAccessControl($env:RATATOSS_TEST_ACL_PATH); "
             "$current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value; "
             "$rules = $acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]); "
             "[bool]($acl.AreAccessRulesProtected -and $rules.Count -eq 1 "
             "-and $rules[0].IdentityReference.Value -eq $current "
             "-and $rules[0].AccessControlType -eq 'Allow')"],
            env={**os.environ, "RATATOSS_TEST_ACL_PATH": str(path)}, text=True,
        )
        self.assertEqual(output.strip(), "True")

    def test_startup_restricts_existing_credentials_and_interrupted_replacement(self):
        credentials = PairCredentials(self.root)
        data = {"format": 1, "bearers": {self.device: self.token}, "pending_revocations": {}}
        credentials.path.write_text(json.dumps(data), encoding="utf-8")
        part = credentials.path.with_suffix(".part")
        part.write_text(json.dumps(data), encoding="utf-8")

        reopened = PairCredentials(self.root)
        self.assert_private(reopened.path)
        self.assert_private(part)
        self.assertTrue(reopened.bearer(self.device) == self.token)

    def test_write_restricts_staging_before_atomic_replacement(self):
        credentials = PairCredentials(self.root)
        real_replace = os.replace

        def replace(source, destination):
            self.assert_private(source)
            real_replace(source, destination)

        with patch("ratatoss.pair_credentials.os.replace", side_effect=replace):
            credentials.store(self.device, self.token)
        self.assert_private(credentials.path)
        self.assertTrue(credentials.bearer(self.device) == self.token)
