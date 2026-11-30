"""Focused checks for the B:-only storage policy."""
from __future__ import annotations

import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import storage


class StorageEnforcementTests(unittest.TestCase):
    def test_managed_roots_are_on_b_under_project(self):
        self.assertEqual(storage.PROJECT_ROOT.drive.upper(), 'B:')
        self.assertEqual(storage.PROJECT_ROOT.name.lower(), 'secretclipping')
        for label, path in (
            ('data', storage.DATA),
            ('temp', storage.TMP_ROOT),
            ('cache', storage.CACHE_ROOT),
            ('logs', storage.LOG_ROOT),
            ('models', storage.MODEL_ROOT),
            ('hf_hub', storage.HF_HUB_CACHE),
        ):
            with self.subTest(label=label):
                self.assertEqual(path.drive.upper(), 'B:')
                self.assertTrue(path.is_relative_to(storage.PROJECT_ROOT), path)

    def test_process_cache_environment_is_pinned_to_b(self):
        storage.apply_environment()   # other tests may have popped the override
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
                self.assertEqual(actual.drive.upper(), 'B:')
                self.assertTrue(actual.is_relative_to(storage.PROJECT_ROOT), actual)
                self.assertEqual(actual, path.resolve())

    def test_c_data_override_fails_closed_without_creating_directory(self):
        forbidden = Path('C:\\') / ('SecretClipping_Forbidden_Test_' + uuid.uuid4().hex)
        self.assertFalse(forbidden.exists())
        with mock.patch.dict(os.environ, {'NEONCLIPPING_DATA_DIR': str(forbidden)}):
            with self.assertRaises(storage.StorageError):
                storage._data_root()
        self.assertFalse(forbidden.exists(), 'failed override must not create a C: directory')

    def test_model_and_temp_code_uses_managed_paths(self):
        captions = (ROOT / 'captions.py').read_text(encoding='utf-8')
        facecam = (ROOT / 'facecam_detect.py').read_text(encoding='utf-8')
        self.assertNotIn('Path.home()', captions)
        self.assertIn('storage.hf_hub_dir()', captions)
        self.assertIn('dir=str(storage.TMP_ROOT)', facecam)


if __name__ == '__main__':
    unittest.main()
