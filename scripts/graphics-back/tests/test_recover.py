"""Checks for the package recovery entry points, with no root access."""
import hashlib
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('recover', Path(__file__).parents[1] / 'recover.py')
recover = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recover)


class RecoveryTests(unittest.TestCase):
    def test_select_known_installed_only(self):
        rows = {'steam': ['1', '2', 'steam.deb'], 'fex-emu': ['1', '2', 'fex.deb']}
        self.assertEqual(recover.select(rows, {'steam': '2'}), {'steam': ('1', 'steam.deb')})
        self.assertEqual(recover.select(rows, {'steam': '1'}), {})
        self.assertEqual(recover.select(rows, {}), {})
        for version in ('3', '0', 'multiple versions', 'held or incomplete'):
            with self.subTest(version=version), self.assertRaises(ValueError):
                recover.select(rows, {'steam': version})

    def test_incomplete_speaker_set(self):
        rows = {'aurora-speaker-upgrade': ['1', '2', 'helper'],
                'speakerguardd-v2': ['1', '2', 'guard']}
        with self.assertRaises(ValueError):
            recover.select(rows, {'aurora-speaker-upgrade': '2'})

    def test_reject_changed_download(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(recover, 'run'):
            root = Path(directory)
            (root / 'package').write_bytes(b'changed')
            with self.assertRaises(ValueError):
                recover.fetch('https://example.org', 'package',
                              {'package': hashlib.sha256(b'original').hexdigest()}, root)

    def test_arch_unrelated_dependency(self):
        files = {'steam': Path('steam.pkg.tar.xz')}
        with patch.object(recover, 'run', side_effect=['OK', 'steam 1\nother 8\n']):
            with self.assertRaises(ValueError):
                recover.arch_command(files, {'steam': '1'}, lambda n: n, Path('.'))

    def test_pacman_hooks_block_unexpected_changes(self):
        files = {'steam': Path('steam.pkg.tar.xz')}
        with tempfile.TemporaryDirectory() as directory, patch.object(
                recover, 'run', side_effect=['OK', 'steam 1\n']):
            root = Path(directory)
            cmd = recover.arch_command(files, {'steam': '1'}, lambda n: n, root)
            self.assertIn('--hookdir', cmd)
            for transaction in ('steam\n', 'steam\nother\n', 'other\n', ''):
                proc = subprocess.run(['python3', '-I', root / 'scope.py'], text=True,
                                      input=transaction, check=False)
                self.assertEqual(proc.returncode, int(transaction != 'steam\n'))
            hook = (root / '00-aurora-Install.hook').read_text()
            for field in ('Operation = Install', 'Operation = Remove', 'AbortOnFail', '/usr/bin/false'):
                self.assertIn(field, hook)

    def test_rpm_rejects_missing_signature(self):
        with patch.object(recover, 'run', return_value='Header SHA256 digest: OK'):
            with self.assertRaises(ValueError):
                recover.rpm_command({'steam': 'steam.rpm'}, {'steam': '1'}, {})

    def test_rpm_rejects_replacement(self):
        values = ['  Signature, key: OK', 'steam 1', 'another < 2']
        with patch.object(recover, 'run', side_effect=values):
            with self.assertRaises(ValueError):
                recover.rpm_command({'steam': 'steam.rpm'}, {'steam': '1'}, {'another': '1'})

    def test_apt_scope_and_downgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'p.deb'
            path.write_bytes(b'package')
            approved = {recover.checksum(path)}
            valid = 'Inst steam [2] (1 local [arm64])\nConf steam (1 local [arm64])'
            for change in ('Remv other [1]', 'Purg other', 'Conf other', 'Inst other (1 local)'):
                with self.subTest(change=change), patch.object(
                        recover, 'run', side_effect=['steam', '1', valid + '\n' + change]):
                    with self.assertRaises(ValueError):
                        recover.apt_command({'steam': path}, {'steam': '1'}, approved)
            with patch.object(recover, 'run', side_effect=['steam', '1', valid, 'OK']):
                self.assertEqual(recover.apt_command({'steam': path}, {'steam': '1'}, approved),
                                 ['dpkg', '--force-confdef', '--force-confold', '--install', path])
            with self.assertRaises(ValueError):
                recover.apt_command({'steam': path}, {'steam': '1'}, set())


if __name__ == '__main__':
    unittest.main()
