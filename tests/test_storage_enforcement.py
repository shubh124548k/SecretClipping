"""Focused checks for the writable storage policy."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import storage


class StorageEnforcementTests(unittest.TestCase):
    def test_managed_roots_are_inside_storage_root(self):
        self.assertTrue(storage.STORAGE_ROOT.is_absolute())
        self.assertEqual(storage.PROJECT_ROOT, storage.STORAGE_ROOT)
        # ROOT is the installed application directory used for index.html,
        # static assets and updater payloads; it is not the user data root.
        self.assertEqual(storage.ROOT, storage.SOURCE_ROOT)
        for label, path in (
            ('data', storage.DATA),
            ('temp', storage.TMP_ROOT),
            ('cache', storage.CACHE_ROOT),
            ('logs', storage.LOG_ROOT),
            ('models', storage.MODEL_ROOT),
            ('hf_hub', storage.HF_HUB_CACHE),
        ):
            with self.subTest(label=label):
                self.assertTrue(path.is_relative_to(storage.STORAGE_ROOT), path)

    def test_storage_policy_has_no_fixed_drive(self):
        source = (ROOT / 'storage.py').read_text(encoding='utf-8')
        self.assertNotIn('REQUIRED_DRIVE', source)
        self.assertNotIn('ensure_b_available', source)
        self.assertNotIn('must be on drive', source)
        self.assertNotIn('B:\\SecretClipping', source)

    def test_process_cache_environment_is_pinned_to_storage_root(self):
        storage.apply_environment()
        expected = {
            'TEMP': storage.TMP_ROOT,
            'TMP': storage.TMP_ROOT,
            'TMPDIR': storage.TMP_ROOT,
            'PIP_CACHE_DIR': storage.PIP_CACHE_ROOT,
            'XDG_CACHE_HOME': storage.XDG_CACHE_ROOT,
            'HF_HOME': storage.HF_HOME,
            'HUGGINGFACE_HUB_CACHE': storage.HF_HUB_CACHE,
            'NEONCLIPPING_DATA_DIR': storage.DATA,
        }
        for name, path in expected.items():
            with self.subTest(name=name):
                actual = Path(os.environ[name]).resolve()
                self.assertTrue(actual.is_relative_to(storage.STORAGE_ROOT), actual)
                self.assertEqual(actual, path.resolve())

    def test_data_override_outside_storage_root_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix='sc-forbidden-') as folder:
            outside = Path(folder).resolve()
            if outside.is_relative_to(storage.STORAGE_ROOT):
                self.skipTest('system temp is inside the active storage root')
            forbidden = outside / 'data'
            self.assertFalse(forbidden.exists())
            with mock.patch.dict(os.environ, {'NEONCLIPPING_DATA_DIR': str(forbidden)}):
                with self.assertRaises(storage.StorageError):
                    storage._data_root()
            self.assertFalse(forbidden.exists())

    def test_model_and_temp_code_uses_managed_paths(self):
        captions = (ROOT / 'captions.py').read_text(encoding='utf-8')
        facecam = (ROOT / 'facecam_detect.py').read_text(encoding='utf-8')
        self.assertNotIn('Path.home()', captions)
        self.assertIn('storage.hf_hub_dir()', captions)
        self.assertIn('dir=str(storage.TMP_ROOT)', facecam)

    def test_saved_choice_is_persisted_and_can_be_cleared(self):
        config = ROOT.parent / f'.test-storage-config-{uuid.uuid4().hex}.json'
        with tempfile.TemporaryDirectory(dir=storage.TMP_ROOT, prefix='sc-choice-') as folder:
            chosen = Path(folder) / 'My Storage ü'
            try:
                with mock.patch.dict(os.environ, {'NEONCLIPPING_STORAGE_CONFIG': str(config)}):
                    saved_config, saved_root = storage.save_storage_root(chosen)
                    self.assertEqual(saved_config, config.resolve())
                    self.assertEqual(saved_root, chosen.resolve())
                    self.assertEqual(storage.read_storage_config(), chosen.resolve())
                    self.assertTrue(storage.clear_storage_root())
                    self.assertIsNone(storage.read_storage_config())
            finally:
                config.unlink(missing_ok=True)


if __name__ == '__main__':
    unittest.main()
