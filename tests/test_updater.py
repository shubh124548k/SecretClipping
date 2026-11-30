"""Unit tests for the staged SecretClipping updater (draft replacement).

These tests never contact an external network. Synthetic app trees and work
roots are created below the draft directory on a writable drive. The real helper CLI
is exercised by tests/integration_updater_real.py.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

DRAFT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DRAFT_ROOT))

import update_helper  # noqa: E402
import updater  # noqa: E402

V_OLD = "3.0.0"
V_NEW = "3.1.0"


def release(version: str = V_NEW, sha: str | None = None, size: int | None = None) -> dict:
    payload = sha or "a" * 64
    return {
        "version": version, "release_id": version, "released_on": "2026-11-29",
        "previous_version": V_OLD, "notes": ["Stability fixes."],
        "artifact_url": "https://releases.example.invalid/packages/secretclipping-" + version + ".zip",
        "artifact_filename": "secretclipping-" + version + ".zip",
        "artifact_sha256": payload, "artifact_size": size if size is not None else 16,
        "manifest_sha256": "b" * 64,
    }


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200, headers: dict | None = None):
        super().__init__(data)
        self.status = status
        self.headers = headers or {"Content-Length": str(len(data))}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False

    def getcode(self):
        return self.status


class UpdaterUnitTests(unittest.TestCase):
    def setUp(self):
        tmp_base = Path(r"B:\SecretClipping\release_prep\20261129T154850Z\evidence\integrated_tmp\updater_unit")
        tmp_base.mkdir(exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(dir=os.fspath(tmp_base)))
        self.root = self.tmp / "app"
        self.root.mkdir()
        (self.root / "app.py").write_text("old app\n", encoding="utf-8")
        (self.root / "index.html").write_text("old page\n", encoding="utf-8")
        (self.root / "update_helper.py").write_text("# helper\n", encoding="utf-8")
        (self.root / ".neon_version").write_text(V_OLD + "\n", encoding="utf-8")
        (self.root / "data").mkdir()
        (self.root / "data" / "keep.txt").write_text("mine\n", encoding="utf-8")

        self.work = self.tmp / "work"
        self.env_patch = mock.patch.dict(os.environ, {
            "NEONCLIPPING_UPDATE_WORK_ROOT": str(self.work),
            "NEONCLIPPING_UPDATE_ROOT": str(self.root),
            "NEONCLIPPING_UPDATE_TEST_NO_EXIT": "1",
        }, clear=False)
        self.env_patch.start()
        updater._catalog_cache.update(url="", data=None, at=0.0)
        updater._cancel_event.clear()
        updater._state.update({
            "stage": "", "error": "", "running": False, "done": False,
            "phase": "idle", "progress": 0, "bytes_downloaded": 0, "bytes_total": 0,
            "cancelable": False, "cancel_requested": False, "target_version": "",
            "current_version": "", "release_id": "", "updated_at": 0.0,
        })
        updater._parent_lock_handle = None

    def tearDown(self):
        self.env_patch.stop()
        handle = getattr(updater, "_parent_lock_handle", None)
        if handle is not None:
            try:
                if sys.platform == "win32":
                    updater.ctypes.windll.kernel32.CloseHandle(handle)
                else:
                    handle.close()
            except Exception:
                pass
            updater._parent_lock_handle = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_no_update_when_same_version_or_offline(self):
        with mock.patch.object(updater, "load_catalog", return_value=[release(V_OLD)]):
            self.assertFalse(updater.status(self.root)["available"])
        with mock.patch.object(updater, "load_catalog", side_effect=updater.UpdateError("No update catalog is configured.")):
            state = updater.status(self.root)
        self.assertFalse(state["available"])
        self.assertIn("catalog", state["catalog_error"].lower())

    def test_update_available_reports_semver_and_progress_fields(self):
        with mock.patch.object(updater, "load_catalog", return_value=[release(V_NEW)]):
            state = updater.status(self.root, busy=True)
        self.assertTrue(state["available"])
        self.assertEqual((state["current"], state["latest"]), (V_OLD, V_NEW))
        for key in ("phase", "progress", "bytes_downloaded", "bytes_total", "cancelable", "stage"):
            self.assertIn(key, state)

    def test_legacy_sha_version_is_not_treated_as_semver(self):
        (self.root / ".neon_version").write_text("a" * 40 + "\n", encoding="utf-8")
        self.assertEqual(updater.current(self.root), "")
        self.assertTrue(updater.is_legacy_version(self.root))
        ok, message = updater.apply(self.root, lambda: False)
        self.assertFalse(ok)
        self.assertIn("reinstall", message.lower())

    def test_git_checkout_and_busy_jobs_refuse_update(self):
        (self.root / ".git").mkdir()
        with mock.patch.object(updater, "load_catalog", return_value=[release()]):
            ok, message = updater.apply(self.root, lambda: False)
        self.assertFalse(ok)
        self.assertIn("git", message.lower())
        (self.root / ".git").rmdir()
        with mock.patch.object(updater, "load_catalog", return_value=[release()]):
            ok, message = updater.apply(self.root, lambda: True)
        self.assertFalse(ok)
        self.assertIn("running", message.lower())

    def test_concurrent_apply_is_refused(self):
        with mock.patch.object(updater, "load_catalog", return_value=[release()]), \
             mock.patch.object(updater, "_work"):
            ok1, _ = updater.apply(self.root, lambda: False)
            ok2, message2 = updater.apply(self.root, lambda: False)
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertIn("already running", message2.lower())

    def test_cancel_is_accepted_only_during_download(self):
        updater._state.update(running=True, phase="downloading", cancelable=True)
        ok, message = updater.cancel()
        self.assertTrue(ok)
        self.assertIn("cancelling", message.lower())
        self.assertTrue(updater.cancel_flag_path(self.root).is_file())
        updater._state.update(phase="swapping", cancelable=False, cancel_requested=False)
        updater._cancel_event.clear()
        ok, message = updater.cancel()
        self.assertFalse(ok)
        self.assertIn("no longer available", message.lower())

    def test_cancel_before_install_deletes_part_file(self):
        rel = release()
        rel["artifact_sha256"] = "c" * 64
        class SlowResponse(FakeResponse):
            def read(self, size=-1):
                if updater._cancel_requested(self.root):
                    raise OSError("cancelled")
                updater.cancel()
                return b"x" * 8
        with mock.patch.object(updater, "_open_url", return_value=SlowResponse(b"x" * 8)):
            with self.assertRaises(Exception):
                updater._download(self.root, rel, self.work / rel["artifact_filename"])
        self.assertFalse((self.work / (rel["artifact_filename"] + ".part")).exists())
        self.assertFalse((self.root / "app.py").read_text(encoding="utf-8") != "old app\n")

    def test_download_integrity_mismatch_is_rejected(self):
        rel = release(size=8)
        part = self.work / rel["artifact_filename"]
        with mock.patch.object(updater, "_open_url", return_value=FakeResponse(b"payload!")):
            with self.assertRaises(updater.UpdateError) as ctx:
                updater._download(self.root, rel, part)
        self.assertIn("sha-256", str(ctx.exception).lower())
        self.assertFalse(part.exists())

    def test_interrupted_download_leaves_state_failed_and_app_unchanged(self):
        rel = release(size=8)
        class Interrupted(FakeResponse):
            def read(self, size=-1):
                raise OSError("network interrupted")
        before = (self.root / "app.py").read_bytes()
        with mock.patch.object(updater, "_open_url", return_value=Interrupted(b"12345678")):
            updater._work(self.root, rel)
        self.assertEqual(updater._state["phase"], "failed")
        self.assertIn("network interrupted", updater._state["error"].lower())
        self.assertEqual((self.root / "app.py").read_bytes(), before)

    def test_version_and_url_policies(self):
        self.assertEqual(updater.parse_version("3.2.1"), (3, 2, 1))
        for bad in ("3.2", "3.2.01", "main-sha", 321, "v3.2.1"):
            with self.assertRaises(updater.UpdateError):
                updater.parse_version(bad)
        with mock.patch.dict(os.environ, {"NEONCLIPPING_UPDATE_HOSTS": "releases.example.invalid"}):
            updater.validate_update_url("https://releases.example.invalid/catalog.json")
            with self.assertRaises(updater.UpdateError):
                updater.validate_update_url("http://releases.example.invalid/catalog.json")
            with self.assertRaises(updater.UpdateError):
                updater.validate_update_url("https://evil.example.invalid/catalog.json")
        with mock.patch.dict(os.environ, {
            "NEONCLIPPING_UPDATE_HOSTS": "127.0.0.1",
            "NEONCLIPPING_UPDATE_ALLOW_LOOPBACK": "1",
        }):
            updater.validate_update_url("http://127.0.0.1:8769/catalog.json")
        with mock.patch.dict(os.environ, {
            "NEONCLIPPING_UPDATE_HOSTS": "127.0.0.1",
            "NEONCLIPPING_UPDATE_ALLOW_LOOPBACK": "0",
        }):
            with self.assertRaises(updater.UpdateError):
                updater.validate_update_url("http://127.0.0.1:8769/catalog.json")

    def test_catalog_schema_and_pinned_checksum(self):
        catalog = {
            "schema": updater.CATALOG_SCHEMA, "product_id": updater.PRODUCT_ID,
            "updated": "2026-11-29", "releases": [{
                "version": V_NEW, "release_id": V_NEW, "released_on": "2026-11-29",
                "previous_version": V_OLD, "notes": ["Fix."], "manifest_sha256": "b" * 64,
                "artifact": {"url": "https://releases.example.invalid/pkg.zip",
                             "filename": "pkg.zip", "sha256": "a" * 64, "size_bytes": 10},
            }],
        }
        raw = json.dumps(catalog).encode("utf-8")
        with mock.patch.dict(os.environ, {
            "NEONCLIPPING_UPDATE_CATALOG_URL": "https://releases.example.invalid/catalog.json",
            "NEONCLIPPING_UPDATE_HOSTS": "releases.example.invalid",
            "NEONCLIPPING_UPDATE_CATALOG_SHA256": updater.sha256_bytes(raw),
        }), mock.patch.object(updater, "_open_url", return_value=FakeResponse(raw)):
            releases = updater.load_catalog(force=True)
        self.assertEqual(releases[0]["version"], V_NEW)
        with mock.patch.dict(os.environ, {
            "NEONCLIPPING_UPDATE_CATALOG_URL": "https://releases.example.invalid/catalog.json",
            "NEONCLIPPING_UPDATE_HOSTS": "releases.example.invalid",
            "NEONCLIPPING_UPDATE_CATALOG_SHA256": "0" * 64,
        }), mock.patch.object(updater, "_open_url", return_value=FakeResponse(raw)):
            with self.assertRaises(updater.UpdateError):
                updater.load_catalog(force=True)

    def test_helper_is_copied_outside_app_tree_and_job_has_exact_metadata(self):
        rel = release()
        self.work.mkdir(parents=True, exist_ok=True)
        archive = self.work / rel["artifact_filename"]
        archive.write_bytes(b"PK\x03\x04")
        with mock.patch.object(updater.subprocess, "Popen", return_value=mock.Mock(pid=4242)) as popen:
            process = updater._start_helper(self.root, self.work, rel, archive)
        self.assertEqual(process.pid, 4242)
        copied = self.work / "helper" / "update_helper.py"
        self.assertTrue(copied.is_file())
        self.assertNotEqual(copied.resolve(), (self.root / "update_helper.py").resolve())
        job = json.loads((self.work / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(job["target_version"], V_NEW)
        self.assertEqual(job["artifact_sha256"] if "artifact_sha256" in job else job["archive_sha256"], "a" * 64)
        self.assertEqual(job["archive_size_bytes"], rel["artifact_size"])
        self.assertTrue(str(popen.call_args.args[0][1]).endswith("update_helper.py"))

    def test_process_lock_refuses_second_owner(self):
        first = updater._acquire_process_lock(self.work / "parent.lock")
        with self.assertRaises(updater.UpdateError):
            updater._acquire_process_lock(self.work / "parent.lock")
        if sys.platform == "win32":
            updater.ctypes.windll.kernel32.CloseHandle(first)
        else:
            first.close()

    def test_status_reads_persisted_state_after_restart(self):
        payload = dict(updater._state)
        payload.update(phase="done", done=True, running=False, stage="Update installed successfully.",
                       target_version=V_NEW)
        updater.write_json(updater._status_path(self.root), payload)
        state = updater.status(self.root)
        self.assertTrue(state["done"])
        self.assertEqual(state["phase"], "done")

    def test_status_merges_helper_state_after_restart(self):
        updater.write_json(updater._helper_status_path(self.root), {
            "phase": "done", "status": "updated", "running": False,
            "stage": "Update installed successfully.", "target_version": V_NEW,
            "installed_version": V_NEW,
        })
        state = updater.status(self.root)
        self.assertTrue(state["done"])
        self.assertFalse(state["running"])
        self.assertEqual(state["phase"], "done")
        self.assertEqual(state["stage"], "Update installed successfully.")

    def test_all_user_messages_are_english(self):
        updater._state.update(stage="Downloading the update...", error="")
        values = [updater._state["stage"], updater._state["error"]]
        with mock.patch.object(updater, "load_catalog", return_value=[release()]):
            state = updater.status(self.root)
        values.extend([state["stage"], state["notes"][0]])
        for value in values:
            self.assertTrue(all(ord(char) < 128 for char in value), repr(value))


class DiskSpaceFailureTests(unittest.TestCase):
    def setUp(self):
        base = Path(r"B:\SecretClipping\runtime\cache\tmp")
        base.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(dir=os.fspath(base)))
        self.root = self.tmp / "app"
        self.root.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_download_rejects_low_disk_space_before_opening_url(self):
        low = mock.Mock(free=1)
        with mock.patch.object(updater.shutil, "disk_usage", return_value=low), \
                mock.patch.object(updater, "_open_url") as opened:
            with self.assertRaises(updater.UpdateError) as raised:
                updater._download(self.root, release(size=1024), self.work / "package.zip")
        self.assertIn("Not enough free disk space", str(raised.exception))
        opened.assert_not_called()

    def test_helper_rejects_low_disk_space_before_extraction(self):
        low = mock.Mock(free=1)
        with mock.patch.object(update_helper.shutil, "disk_usage", return_value=low):
            with self.assertRaises(update_helper.HelperError) as raised:
                update_helper._check_free_space(self.root, self.work, 1024)
        self.assertIn("Not enough free disk space", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
