"""Portable storage tests: any writable location, one validated storage root."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import storage

APP_DIR = Path(storage.SOURCE_ROOT)
LOCAL = Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData' / 'Local'))


def run_storage(
    env_overrides: dict[str, str],
    *,
    module_dir: Path | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for name in (
        'NEONCLIPPING_PROJECT_ROOT',
        'NEONCLIPPING_STORAGE_ROOT',
        'NEONCLIPPING_DATA_DIR',
        'NEONCLIPPING_STORAGE_CONFIG',
    ):
        env.pop(name, None)
    env.update(env_overrides)
    env['PYTHONPATH'] = str(module_dir or APP_DIR)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    code = (
        "import json,os,storage;"
        "print(json.dumps({**storage.describe(),"
        "'config_info':storage.config_info(),"
        "'env_temp':os.environ['TEMP'],"
        "'env_storage':os.environ['NEONCLIPPING_STORAGE_ROOT']}))"
    )
    return subprocess.run(
        [sys.executable, '-B', '-c', code],
        cwd=str(cwd or LOCAL),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def data_from(result: subprocess.CompletedProcess[str]) -> dict:
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


class PortableStorageTests(unittest.TestCase):
    def test_custom_writable_root_with_spaces_and_unicode_is_used(self) -> None:
        with tempfile.TemporaryDirectory(dir=LOCAL, prefix='Portable Storage ü ') as name:
            root = Path(name).resolve()
            result = run_storage({'NEONCLIPPING_STORAGE_ROOT': str(root)})
            data = data_from(result)
            self.assertEqual(Path(data['storage_root']), root)
            for key in ('data', 'temp', 'cache', 'logs', 'models', 'hf_hub', 'env_temp', 'env_storage'):
                self.assertTrue(Path(data[key]).is_relative_to(root), (key, data[key]))
            self.assertTrue((root / 'data').is_dir())
            self.assertTrue((root / 'runtime' / 'cache' / 'tmp').is_dir())

    def test_custom_root_on_another_drive_is_supported(self) -> None:
        other = Path('A:/SecretClippingPortableTests')
        if not other.drive or not os.path.exists(other.drive + '\\'):
            self.skipTest('A: is not available on this computer')
        root = other / ('unicode ü ' + uuid.uuid4().hex)
        try:
            result = run_storage({'NEONCLIPPING_STORAGE_ROOT': str(root)})
            data = data_from(result)
            self.assertEqual(Path(data['storage_root']), root.resolve())
            self.assertTrue((root / 'data').is_dir())
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_first_run_extracted_package_without_saved_choice_uses_actual_folder(self) -> None:
        with tempfile.TemporaryDirectory(dir=LOCAL, prefix='SC Extract ü ') as name:
            install = Path(name) / 'My Different App'
            app = install / 'app'
            app.mkdir(parents=True)
            shutil.copy2(APP_DIR / 'storage.py', app / 'storage.py')
            config = Path(name) / 'no-such-config' / 'storage-location.json'
            result = run_storage(
                {'NEONCLIPPING_STORAGE_CONFIG': str(config)},
                module_dir=app,
                cwd=LOCAL,
            )
            data = data_from(result)
            self.assertEqual(Path(data['install_root']), install.resolve())
            self.assertEqual(Path(data['storage_root']), install.resolve())
            self.assertEqual(Path(data['data']), (install / 'data').resolve())
            self.assertFalse(config.exists())

    def test_saved_choice_persists_across_restarts(self) -> None:
        with tempfile.TemporaryDirectory(dir=LOCAL, prefix='sc-choice-') as name:
            base = Path(name)
            config = base / 'storage-location.json'
            chosen = base / 'Chosen Storage ü'
            with mock.patch.dict(os.environ, {'NEONCLIPPING_STORAGE_CONFIG': str(config)}):
                saved_config, saved_root = storage.save_storage_root(chosen)
                self.assertEqual(saved_config, config.resolve())
                self.assertEqual(saved_root, chosen.resolve())
            first = data_from(run_storage({'NEONCLIPPING_STORAGE_CONFIG': str(config)}))
            second = data_from(run_storage({'NEONCLIPPING_STORAGE_CONFIG': str(config)}))
            for data in (first, second):
                self.assertEqual(Path(data['storage_root']), chosen.resolve())
                self.assertTrue(data['config_info']['has_saved_choice'])
                self.assertFalse(data['config_info']['environment_override'])

    def test_missing_configured_folder_is_recreated(self) -> None:
        with tempfile.TemporaryDirectory(dir=LOCAL, prefix='sc-recover-') as name:
            base = Path(name)
            config = base / 'storage-location.json'
            chosen = base / 'Recreated' / 'Nested Storage'
            config.write_text(json.dumps({'storage_root': str(chosen)}), encoding='utf-8')
            data = data_from(run_storage({'NEONCLIPPING_STORAGE_CONFIG': str(config)}))
            self.assertEqual(Path(data['storage_root']), chosen.resolve())
            self.assertTrue(chosen.is_dir())

    def test_invalid_saved_config_fails_with_clear_recovery_message(self) -> None:
        with tempfile.TemporaryDirectory(dir=LOCAL, prefix='sc-bad-config-') as name:
            config = Path(name) / 'storage-location.json'
            config.write_text('{not json', encoding='utf-8')
            result = run_storage({'NEONCLIPPING_STORAGE_CONFIG': str(config)})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Storage configuration is unreadable', result.stderr)
            self.assertIn(str(config), result.stderr)

    def test_data_dir_outside_storage_root_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory(dir=LOCAL, prefix='sc-bad-data-') as name:
            base = Path(name)
            root = base / 'root'
            root.mkdir()
            result = run_storage({
                'NEONCLIPPING_STORAGE_ROOT': str(root),
                'NEONCLIPPING_DATA_DIR': str(base / 'outside'),
            })
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('NEONCLIPPING_DATA_DIR must be inside', result.stderr)


if __name__ == '__main__':
    unittest.main()
