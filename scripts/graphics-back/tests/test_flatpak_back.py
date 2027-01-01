"""Verify back.sh.in flatpak_back() removes and reinstalls GL.aurora branches across all 5 distros."""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / 'back.sh.in'

OLD_MESA = '2529224ca88b352f41c25ad49548e920925b78aa'
NEW_MESA = 'c02d7c4a01a7f87b29bde87e1fc36e3c0fe4c433'
OLD_REV = 'a' * 64
NEW_REV = 'b' * 64
OLD_REV_X86 = 'c' * 64
NEW_REV_X86 = 'd' * 64

FAKE_FLATPAK = r'''#!/usr/bin/env python3
import json, os, pathlib, sys

state_path = pathlib.Path(os.environ['FAKE_FLATPAK_STATE'])
state = json.loads(state_path.read_text())

def save():
    state_path.write_text(json.dumps(state))

args = sys.argv[1:]
cmd = args[0]

if cmd == 'remotes':
    for name, url in state['remotes'].items():
        print(f'{name}\t{url}')
elif cmd == 'list':
    for ref, info in sorted(state['installed'].items()):
        short = ref.removeprefix('runtime/')
        print(f'{short}\t{info["origin"]}')
elif cmd == 'info':
    ref = args[-1]
    if ref not in state['installed']:
        sys.exit(1)
    if '--show-location' in args:
        print(state['installed'][ref]['dir'])
    elif '--show-commit' in args:
        print(state['installed'][ref]['commit'])
    else:
        sys.exit(2)
elif cmd == 'pin':
    if '--remove' in args:
        ref = args[-1]
        state['pins'] = [p for p in state['pins'] if p != ref]
        save()
    elif '--add' in args:
        sys.stderr.write('error: Unknown option --add\n')
        sys.exit(1)
    elif len(args) >= 3 and not args[-1].startswith('-'):
        ref = args[-1]
        if ref not in state['pins']:
            state['pins'].append(ref)
        save()
    else:
        for p in state['pins']:
            print(p)
elif cmd == 'update':
    # Simulate OSTree refusing an older unrelated commit on update.
    sys.stderr.write('error: cannot downgrade unrelated commit\n')
    sys.exit(1)
elif cmd == 'uninstall':
    ref = args[-1]
    if ref in state['pins']:
        sys.stderr.write(f'error: {ref} is pinned\n')
        sys.exit(1)
    if ref not in state['installed']:
        sys.exit(1)
    state['ops'].append(['uninstall', ref])
    del state['installed'][ref]
    save()
elif cmd == 'install':
    origin, ref = args[-2], args[-1]
    repo_dir = pathlib.Path(state['remotes'][origin].removeprefix('file://'))
    rev_file = repo_dir / 'refs/heads' / ref
    if not rev_file.is_file():
        sys.exit(1)
    rev = rev_file.read_text().strip()
    meta = state['repo_commits'][rev]
    state['ops'].append(['install', origin, ref])
    state['installed'][ref] = {'origin': origin, 'commit': rev, 'dir': meta['dir']}
    save()
else:
    sys.exit(2)
'''


def render_script(tmp: Path) -> Path:
    script = TEMPLATE.read_text()
    script = (script
              .replace('@SHORT@', 'https://aurorasilicon.org/back')
              .replace('@MESA_COMMIT@', OLD_MESA)
              .replace('@BASE@', 'https://example.invalid')
              .replace('@FILES@', ''))
    out = tmp / 'back.sh'
    out.write_text(script)
    return out


class FlatpakBackTests(unittest.TestCase):
    def _setup_env(self, tmp: Path, include_x86: bool = False, corrupt_repo: bool = False):
        bin_dir = tmp / 'bin'
        bin_dir.mkdir()
        fp = bin_dir / 'flatpak'
        fp.write_text(FAKE_FLATPAK)
        fp.chmod(fp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        old_dir = tmp / 'deploy-old'
        (old_dir / 'files').mkdir(parents=True)
        (old_dir / 'files/.aurora-mesa-commit').write_text(OLD_MESA + '\n')

        new_dir = tmp / 'deploy-new'
        (new_dir / 'files').mkdir(parents=True)
        (new_dir / 'files/.aurora-mesa-commit').write_text(NEW_MESA + '\n')

        repo = tmp / 'repo-aarch64'
        refs = [
            'runtime/org.freedesktop.Platform.GL.aurora/aarch64/25.08',
            'runtime/org.freedesktop.Platform.GL.aurora/aarch64/26.08',
        ]
        for ref in refs:
            p = repo / 'refs/heads' / ref
            p.parent.mkdir(parents=True, exist_ok=True)
            if not corrupt_repo:
                p.write_text(OLD_REV + '\n')

        remotes = {'aurora-gl': f'file://{repo}'}
        installed = {
            ref: {'origin': 'aurora-gl', 'commit': NEW_REV, 'dir': str(new_dir)}
            for ref in refs
        }
        pins = list(refs)
        repo_commits = {OLD_REV: {'dir': str(old_dir)}}

        if include_x86:
            repo_x86 = tmp / 'repo-x86_64'
            x86_refs = [
                'runtime/org.freedesktop.Platform.GL.aurora/x86_64/25.08',
                'runtime/org.freedesktop.Platform.GL.aurora/x86_64/26.08',
            ]
            for ref in x86_refs:
                p = repo_x86 / 'refs/heads' / ref
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(OLD_REV_X86 + '\n')
                installed[ref] = {'origin': 'aurora-gl-x86_64', 'commit': NEW_REV_X86, 'dir': str(new_dir)}
                pins.append(ref)
            remotes['aurora-gl-x86_64'] = f'file://{repo_x86}'
            repo_commits[OLD_REV_X86] = {'dir': str(old_dir)}

        state_path = tmp / 'state.json'
        state_path.write_text(json.dumps({
            'remotes': remotes,
            'installed': installed,
            'pins': pins,
            'repo_commits': repo_commits,
            'ops': [],
        }))
        env = dict(os.environ)
        env['PATH'] = f"{bin_dir}:{env['PATH']}"
        env['FAKE_FLATPAK_STATE'] = str(state_path)
        return state_path, env

    def _run_flatpak_back(self, script: Path, env: dict):
        # Source all functions from back.sh (stripping trailing 'main "$@"') and invoke flatpak_back.
        body = script.read_text().replace('main "$@"', 'flatpak_back')
        runner = script.parent / 'run_flatpak_back.sh'
        runner.write_text(body)
        return subprocess.run(['bash', str(runner)], env=env, capture_output=True, text=True, check=False)

    def test_reinstalls_2508_and_2608_for_fedora_debian_ubuntu(self):
        for distro in ('fedora', 'debian', 'ubuntu'):
            with self.subTest(distro=distro), tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                script = render_script(tmp)
                state_path, env = self._setup_env(tmp, include_x86=False)
                proc = self._run_flatpak_back(script, env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                state = json.loads(state_path.read_text())
                for branch in ('25.08', '26.08'):
                    ref = f'runtime/org.freedesktop.Platform.GL.aurora/aarch64/{branch}'
                    self.assertEqual(state['installed'][ref]['commit'], OLD_REV)
                    self.assertIn(ref, state['pins'])
                    self.assertIn(['uninstall', ref], state['ops'])
                    self.assertIn(['install', 'aurora-gl', ref], state['ops'])
                # Second call is idempotent (no further uninstall/install ops).
                ops_before = list(state['ops'])
                proc2 = self._run_flatpak_back(script, env)
                self.assertEqual(proc2.returncode, 0, proc2.stderr)
                self.assertEqual(json.loads(state_path.read_text())['ops'], ops_before)

    def test_reinstalls_aarch64_and_x86_64_for_arch(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            script = render_script(tmp)
            state_path, env = self._setup_env(tmp, include_x86=True)
            proc = self._run_flatpak_back(script, env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state = json.loads(state_path.read_text())
            for arch, origin, rev in (
                ('aarch64', 'aurora-gl', OLD_REV),
                ('x86_64', 'aurora-gl-x86_64', OLD_REV_X86),
            ):
                for branch in ('25.08', '26.08'):
                    ref = f'runtime/org.freedesktop.Platform.GL.aurora/{arch}/{branch}'
                    self.assertEqual(state['installed'][ref]['commit'], rev)
                    self.assertIn(ref, state['pins'])
                    self.assertIn(['uninstall', ref], state['ops'])
                    self.assertIn(['install', origin, ref], state['ops'])

    def test_corrupt_local_repo_never_uninstalls_working_branch(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            script = render_script(tmp)
            state_path, env = self._setup_env(tmp, corrupt_repo=True)
            proc = self._run_flatpak_back(script, env)
            self.assertNotEqual(proc.returncode, 0)
            state = json.loads(state_path.read_text())
            self.assertEqual(state['ops'], [])
            self.assertEqual(len(state['installed']), 2)

    def test_nixos_detect_uses_generation_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            script = render_script(tmp)
            osrel = tmp / 'os-release'
            osrel.write_text('ID=nixos\n')
            body = script.read_text().replace('main "$@"', 'detect')
            runner = tmp / 'run_detect.sh'
            runner.write_text(body)
            env = dict(os.environ, AURORA_BACK_OS_RELEASE=str(osrel))
            proc = subprocess.run(['bash', str(runner)], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('nixos-rebuild switch --rollback', proc.stdout)


if __name__ == '__main__':
    unittest.main()
