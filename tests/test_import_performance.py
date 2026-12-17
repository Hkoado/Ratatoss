import asyncio
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from starlette.datastructures import Headers

import test_node_agent as api_tests
from ratatoss.app import create_app
from ratatoss.store import NodeStore, StagedUpload, StoreError


class UploadImportTests(api_tests.EnrolledLab):
    def test_loopback_upload_needs_space_for_one_copy(self):
        source, target = asyncio.run(self.enrolled("source", "target"))
        self.connect(source, target)
        server = api_tests.NodeServer(lambda: source)
        self.addCleanup(server.close)
        client = api_tests.Browser(server.port).open()
        payload = b"local synthetic upload" * 512
        headers = {
            "X-Ratatoss-File-Name": "fixture.bin",
            "X-Ratatoss-Targets": json.dumps([target.credentials.device_id]),
        }

        with (
            patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=len(payload))),
            patch.object(source.store, "_read_blocks", side_effect=AssertionError("Uploaded file copied")),
        ):
            status, created, _ = client.request("POST", "/api/jobs/upload", payload, extra_headers=headers)

        self.assertEqual(status, 200, created)
        self.assertTrue(created["published"])
        job = source.store.local_job(created["job_id"])
        self.assertEqual(job["manifest"].sha256, hashlib.sha256(payload).hexdigest())
        snapshot = source.store.jobs / created["job_id"] / "source.bin"
        self.assertEqual(snapshot.read_bytes(), payload)
        self.assertEqual(snapshot.stat().st_nlink, 1)
        self.assertEqual(list(source.store.jobs.glob(".upload-*")), [])

    def test_disk_full_after_upload_returns_507_and_cleans_staging(self):
        source, target = asyncio.run(self.enrolled("source", "target"))
        self.connect(source, target)
        server = api_tests.NodeServer(lambda: source)
        self.addCleanup(server.close)
        client = api_tests.Browser(server.port).open()
        payload = b"local synthetic upload with a simulated full disk"
        headers = {
            "X-Ratatoss-File-Name": "fixture.bin",
            "X-Ratatoss-Targets": json.dumps([target.credentials.device_id]),
        }
        fsync = os.fsync

        def fail_upload_fsync(fd):
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_size == len(payload):
                raise OSError(errno.ENOSPC, "disk full")
            return fsync(fd)

        faults = {
            "prepare publication": patch.object(
                source, "prepare_publication", side_effect=OSError(errno.ENOSPC, "disk full"),
            ),
            "flush staged upload": patch.object(os, "fsync", side_effect=fail_upload_fsync),
        }
        sqlite_full = sqlite3.OperationalError("database or disk is full")
        sqlite_full.sqlite_errorcode = sqlite3.SQLITE_FULL
        faults["register snapshot"] = patch.object(source.store, "_set_batch", side_effect=sqlite_full)
        for stage, fault in faults.items():
            with self.subTest(stage=stage), fault:
                status, error, _ = client.request("POST", "/api/jobs/upload", payload, extra_headers=headers)
                self.assertEqual((status, error["error"]["code"]), (507, "NO_SPACE"))
                self.assertEqual(source.store.list_jobs(), ())
                self.assertEqual(list(source.store.jobs.glob(".upload-*")), [])


class StagedUploadTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = self.enterContext(NodeStore(self.root / "store"))
        self.job_id, self.device_id = str(uuid4()), str(uuid4())

    def import_upload(self, upload):
        return self.store.import_source(self.job_id, self.device_id, upload, max_bytes=1024)

    def test_restart_removes_current_and_legacy_upload_staging(self):
        # A crashed process closes its store lock without cleaning its upload.
        pending = [
            self.store.root / ".upload-legacy",
            self.store.jobs / ".upload-current",
        ]
        for directory in pending:
            directory.mkdir()
            (directory / "fixture.bin").write_bytes(b"interrupted upload")
        keep = self.store.jobs / "unrelated"
        keep.mkdir()
        self.store.close()

        with NodeStore(self.root / "store"):
            self.assertTrue(all(not directory.exists() for directory in pending))
            self.assertTrue(keep.is_dir())

    def test_only_active_store_uploads_can_be_adopted(self):
        external = self.root / "user.bin"
        external.write_bytes(b"user data")
        with self.assertRaisesRegex(StoreError, "^SOURCE_NOT_AVAILABLE$"):
            self.import_upload(StagedUpload(external, external.stat().st_size))
        with self.assertRaisesRegex(ValueError, "upload filename"):
            with self.store.stage_upload(str(external), external.stat().st_size):
                self.fail("Absolute upload filename accepted")
        self.assertEqual(external.read_bytes(), b"user data")

    def test_rejects_hardlinks_and_wrong_sizes(self):
        external = self.root / "user.bin"
        external.write_bytes(b"user data")
        with self.store.stage_upload("fixture.bin", external.stat().st_size) as upload:
            os.link(external, upload.path)
            with self.assertRaisesRegex(StoreError, "^SOURCE_CHANGED$"):
                self.import_upload(upload)
        with self.store.stage_upload("fixture.bin", 3) as upload:
            upload.path.write_bytes(b"four")
            with self.assertRaisesRegex(StoreError, "^SOURCE_CHANGED$"):
                self.import_upload(upload)
        self.assertEqual(external.read_bytes(), b"user data")
        self.assertEqual(external.stat().st_nlink, 1)
        self.assertIsNone(self.store.local_job(self.job_id))
        self.assertEqual(list(self.store.jobs.glob(".upload-*")), [])

    def test_cancelled_upload_keeps_staging_until_import_closes_it(self):
        async def send():
            started, finish = asyncio.Event(), asyncio.Event()
            payload = b"fixture"
            staging = None

            async def create_job(upload, _targets):
                nonlocal staging
                staging = upload.path
                with staging.open("rb") as stream:
                    started.set()
                    await finish.wait()
                    self.assertEqual(stream.read(), payload)
                return {"published": True}

            async def body():
                yield payload

            agent = SimpleNamespace(
                store=self.store, create_job=create_job, credentials=object(), max_source_bytes=1024,
            )
            app = create_app(agent=agent)
            endpoint = next(route.endpoint for route in app.routes if route.path == "/api/jobs/upload")
            headers = Headers({
                "x-ratatoss-file-name": "fixture.bin",
                "x-ratatoss-targets": json.dumps([str(uuid4())]),
                "content-length": str(len(payload)),
                "content-type": "application/octet-stream",
            })
            request = asyncio.create_task(endpoint(SimpleNamespace(headers=headers, stream=body)))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                request.cancel()
                await asyncio.sleep(0)
                self.assertFalse(request.done())
                self.assertTrue(staging.is_file())
            finally:
                finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await request
            self.assertFalse(staging.exists())
            self.assertEqual(list(self.store.jobs.glob(".upload-*")), [])

        asyncio.run(send())
