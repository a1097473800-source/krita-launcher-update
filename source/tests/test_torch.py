from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import launcher_local as local
import launcher_repair as repair
import launcher_torch as torchfix
import launcher_dependencies as deps


class TorchRepairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.report = {'code': 'torch_missing', 'message': 'missing', 'driver': {'cuda_api': 12080},
                       'environment': {'python': '3.13.11', 'platform': 'win32', 'machine': 'AMD64', 'packages': {}}}

    def tearDown(self):
        self.temp.cleanup()

    def test_exact_missing_torch_is_not_a_driver_or_vc_runtime_message(self):
        code, message = repair.classify_environment({'torch_error': "ModuleNotFoundError: No module named 'torch'"}, {})
        self.assertEqual(code, 'torch_missing')
        self.assertNotIn('VC++', message)

    def test_present_files_but_missing_search_path_are_distinguished(self):
        code, _ = repair.classify_environment({'torch_error': "No module named 'torch'", 'package_files': {'torch': {'exists': True}}}, {})
        self.assertEqual(code, 'python_path_error')

    def test_dll_failure_is_not_classified_as_a_missing_python_module(self):
        code, _ = repair.classify_environment({'torch_error': 'OSError: [WinError 126] c10.dll', 'torch_winerror': 126}, {})
        self.assertEqual(code, 'torch_binary_error')

    def test_course_wheel_is_not_used_on_other_python_or_old_driver(self):
        torchfix.check_torch_target(self.report)
        self.report['driver']['cuda_api'] = 12060
        with self.assertRaisesRegex(local.LocalInstallError, '驱动'):
            torchfix.check_torch_target(self.report)
        self.report['driver']['cuda_api'] = 12080
        self.report['environment']['python'] = '3.12.9'
        with self.assertRaisesRegex(local.LocalInstallError, '3.13'):
            torchfix.check_torch_target(self.report)

    def test_legacy_cu130_can_migrate_to_cu128_when_driver_supports_128(self):
        legacy = {
            'code': 'driver_too_old',
            'message': 'too old for 13.0',
            'driver': {'cuda_api': 12080, 'cuda_max': '12.8'},
            'environment': {
                'python': '3.13.11', 'platform': 'win32', 'machine': 'AMD64',
                'torch_version': '2.10.0+cu130', 'packages': {'torch': '2.10.0+cu130'},
            },
        }
        self.assertTrue(torchfix.can_migrate_legacy_torch(legacy))
        torchfix.check_torch_target(legacy)
        other = {**legacy, 'environment': {**legacy['environment'], 'torch_version': '2.5.1+cu124', 'packages': {'torch': '2.5.1+cu124'}}}
        self.assertFalse(torchfix.can_migrate_legacy_torch(other))
        with self.assertRaises(local.LocalInstallError):
            torchfix.check_torch_target(other)

    def test_incomplete_source_archive_is_rejected_before_restore(self):
        (self.root / 'ComfyUI').mkdir()
        (self.root / 'ComfyUI/main.py').write_bytes(b'fixture')
        current = self.root / 'python_embeded'
        current.mkdir()
        (current / 'python.exe').write_bytes(b'old untouched runtime')
        core = self.root / 'comfyui_core.zip'
        with zipfile.ZipFile(core, 'w') as archive:
            archive.writestr('ComfyUI/main.py', b'fixture')
            archive.writestr('python_embeded/python.exe', b'new incomplete runtime')
        with self.assertRaisesRegex(local.LocalInstallError, '缺少配套 Torch'):
            local.restore_python(core, self.root)
        self.assertEqual((current / 'python.exe').read_bytes(), b'old untouched runtime')
        self.assertFalse(list(self.root.glob('python_embeded.backup-*')))

    def test_complete_directory_requires_gpu_package_files(self):
        (self.root / 'ComfyUI').mkdir()
        (self.root / 'ComfyUI/main.py').write_bytes(b'fixture')
        (self.root / 'python_embeded').mkdir()
        (self.root / 'python_embeded/python.exe').write_bytes(b'fixture')
        with self.assertRaisesRegex(local.LocalInstallError, 'Torch 文件不完整'):
            local.check_runtime_files(self.root)

    def test_verified_path_fix_retains_original_config(self):
        runtime = self.root / 'python_embeded'
        runtime.mkdir()
        config = runtime / 'python313._pth'
        config.write_bytes(b'python313.zip\n.\n#import site\n')
        self.report['code'] = 'python_path_error'
        after = {'code': 'ok', 'message': 'passed', 'environment': {'module_specs': {'torch': 'fixture/torch/__init__.py'}}}
        with mock.patch.object(repair, 'diagnose_environment', return_value=after):
            result = torchfix.repair_python_path(self.root, self.report)
        self.assertIn('Lib/site-packages', config.read_text())
        self.assertIn('\nimport site\n', config.read_text())
        self.assertTrue(Path(result['backup']).exists())

    def test_path_repair_failure_rolls_back(self):
        runtime = self.root / 'python_embeded'
        runtime.mkdir()
        config = runtime / 'python313._pth'
        previous = b'python313.zip\n.\n#import site\n'
        config.write_bytes(previous)
        self.report['code'] = 'python_path_error'
        after = {'code': 'torch_missing', 'message': 'failed', 'environment': {'module_specs': {'torch': None}}}
        with mock.patch.object(repair, 'diagnose_environment', return_value=after):
            with self.assertRaises(local.LocalInstallError):
                torchfix.repair_python_path(self.root, self.report)
        self.assertEqual(config.read_bytes(), previous)

    def test_torch_download_failure_cannot_uninstall_or_activate_anything(self):
        with mock.patch.object(repair, 'diagnose_environment', return_value=self.report), \
             mock.patch.object(repair.ResumableDownloader, 'fetch', side_effect=OSError('offline')), \
             mock.patch.object(deps, 'run_visible') as install:
            with self.assertRaises(OSError):
                torchfix.install_course_torch(self.root)
            install.assert_not_called()
        self.assertFalse((self.root / 'python_embeded/Lib/site-packages/zz_drowm_repair.pth').exists())

    def test_torch_verification_failure_restores_previous_overlay(self):
        site = self.root / 'python_embeded/Lib/site-packages'
        site.mkdir(parents=True)
        activation = site / 'zz_drowm_repair.pth'
        activation.write_bytes(b'# existing fix\n')
        after = {'code': 'cuda_unavailable', 'message': 'failed', 'environment': {}}
        with mock.patch.object(repair, 'diagnose_environment', side_effect=[self.report, after]), \
             mock.patch.object(repair.ResumableDownloader, 'fetch', return_value='fixture'), \
             mock.patch.object(torchfix, 'check_wheel'), mock.patch.object(deps, 'run_visible', return_value=(0, 'fixture')):
            with self.assertRaisesRegex(local.LocalInstallError, '已撤回'):
                torchfix.install_course_torch(self.root)
        self.assertEqual(activation.read_bytes(), b'# existing fix\n')

    def test_success_requires_torch_trio_and_actual_gpu_compute(self):
        site = self.root / 'python_embeded/Lib/site-packages'
        site.mkdir(parents=True)
        after = {'code': 'ok', 'message': 'passed', 'environment': {'torch_version': '2.10.0+cu128', 'torch_cuda': '12.8', 'kernel_ok': True, 'import_errors': {}}}
        with mock.patch.object(repair, 'diagnose_environment', side_effect=[self.report, after]), \
             mock.patch.object(repair.ResumableDownloader, 'fetch', return_value='fixture'), \
             mock.patch.object(torchfix, 'check_wheel'), mock.patch.object(deps, 'run_visible', return_value=(0, 'fixture')):
            result = torchfix.install_course_torch(self.root)
        self.assertTrue(result['ok'])
        self.assertIn('_launcher_packages', (site / 'zz_drowm_repair.pth').read_text())


if __name__ == '__main__':
    unittest.main(verbosity=2)
