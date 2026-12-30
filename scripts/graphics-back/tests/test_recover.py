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

    running = 'LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=15\n'
    stopped = 'LoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n'
    guard = 'speakerguardd-v2'

    def transaction(self, states, *, group='speakers', version='2', error=None):
        name = self.guard if group == 'speakers' else 'steam'
        groups = {group: {name: ('1', '2', 'old.deb')}}
        before = {name: version}
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict(recover.MANIFEST, {'ubuntu': (groups, {})}),
              patch.object(recover.tempfile, 'TemporaryDirectory') as root,
              patch.object(recover, 'inventory', side_effect=[before, before, {name: '1'}]),
              patch.object(recover, 'fetch'), patch.object(recover, 'apt_proof'),
              patch.object(recover, 'apt_command', return_value=['dpkg']),
              patch.object(recover, 'run', side_effect=states) as self.calls,
              patch.object(subprocess, 'run', side_effect=error) as self.install):
            root.return_value.__enter__.return_value = tmp
            recover.restore('ubuntu', group, 'unused')

    def test_wait_for_previous_guard_and_verify(self):
        self.transaction([self.running, '', self.running])
        self.assertEqual([c.args[1] for c in self.calls.call_args_list], ['show', 'start', 'show'])
        self.assertEqual(self.calls.call_args_list[1].args, ('systemctl', 'start', recover.GUARD))

    def test_inactive_guard_is_never_started(self):
        with self.assertRaisesRegex(recover.GuardUnavailable, 'packages are back.*already inactive.*muted'):
            self.transaction([self.stopped, self.stopped])
        self.assertEqual([c.args[1] for c in self.calls.call_args_list], ['show', 'show'])

    def test_repeat_cannot_hide_failed_start(self):
        with self.assertRaisesRegex(ValueError, 'not running'):
            self.transaction([self.stopped], version='1')
        self.install.assert_not_called()
        self.calls.assert_called_once()

    def test_broken_service_cannot_prevent_package_return(self):
        for state in ('', self.running.replace('loaded', 'not-found'),
                      self.running.replace('active', 'activating'),
                      self.stopped.replace('inactive', 'failed'),
                      FileNotFoundError(), subprocess.TimeoutExpired('systemctl', 5)):
            with self.subTest(state=state):
                self.transaction([state, '', self.running])
                self.install.assert_called_once()
                self.assertEqual([c.args[1] for c in self.calls.call_args_list], ['show', 'start', 'show'])

    def test_skip_exit_or_failed_start_is_not_success(self):
        for state in (self.stopped, self.running.replace('running', 'exited'),
                      self.running.replace('15', '0'), subprocess.TimeoutExpired('systemctl', 5)):
            with self.subTest(state=state), self.assertRaisesRegex(recover.GuardUnavailable, 'packages are back.*muted'):
                self.transaction([self.running, '', state])
        with self.assertRaisesRegex(ValueError, 'could not start'):
            self.transaction([self.running, ValueError('job failed')])

    def test_package_error_still_checks_guard(self):
        with self.assertRaisesRegex(ValueError, 'dpkg --configure -a'):
            self.transaction([self.running, '', self.running], error=subprocess.CalledProcessError(1, 'dpkg'))
        self.assertEqual([c.args[1] for c in self.calls.call_args_list], ['show', 'start', 'show'])

    def test_package_and_service_failure_report_both(self):
        with self.assertRaisesRegex(ValueError, 'dpkg --configure -a.*could not start.*muted'):
            self.transaction([self.running, ValueError('failed')], error=OSError())
        with self.assertRaisesRegex(ValueError, 'dpkg --configure -a.*not running') as failure:
            self.transaction([self.stopped, self.stopped], error=OSError())
        self.assertNotIn('packages are back', str(failure.exception))

    def test_games_leave_guard_alone(self):
        self.transaction([], group='games')
        self.calls.assert_not_called()


if __name__ == '__main__':
    unittest.main()
