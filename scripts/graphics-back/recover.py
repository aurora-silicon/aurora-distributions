"""Restore a single installed group from signed distribution archives."""
import hashlib
import lzma
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

MANIFEST = {}
GUARD = 'speakerguardd-v2.service'
KEYRING = '/usr/share/keyrings/aurora-archive-keyring.gpg'


def require(ok, message):
    if not ok:
        raise ValueError(message)


def run(*argv):
    proc = subprocess.run(argv, stdout=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, timeout=180)
    require(proc.returncode == 0, f'{argv[0]} could not complete its check')
    return proc.stdout


def inventory(system):
    if system == 'fedora':
        text = run('rpm', '-qa', '--qf', r'%{NAME} %{EPOCHNUM}:%{VERSION}-%{RELEASE}\n')
    elif system == 'arch':
        text = run('pacman', '-Q')
    else:
        require(not run('dpkg', '--audit').strip(), 'run sudo dpkg --configure -a before retrying')
        text = run('dpkg-query', '-W', '-f', r'${Package} ${Version} ${db:Status-Abbrev}\n')
    versions = {}
    for line in text.splitlines():
        if system in ('debian', 'ubuntu'):
            fields = line.split()
            if len(fields) != 3 or fields[2] in ('rc', 'un', 'pn'):
                continue
            name, version, status = fields
            if status != 'ii':
                version = 'held or incomplete'
        else:
            name, version = line.split()
        versions[name] = version if name not in versions else 'multiple versions'
    require(versions, 'the installed package list is empty')
    return versions


def select(rows, installed):
    result = {}
    for name, (old, new, filename) in rows.items():
        if name not in installed or installed[name] == old:
            continue
        require(installed[name] == new, f'{name} does not match this update')
        result[name] = (old, filename)
    if result and 'speakerguardd-v2' in rows:
        require('speakerguardd-v2' in installed, 'speaker protection is missing')
    return result


def checksum(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def fetch(base, name, hashes, root):
    path = root / name
    run('curl', '--disable', '--proto', '=https', '--proto-redir', '=https', '--max-time', '150',
        '--fail', '--silent', '--show-error', '--location', '--output', path, base + '/' + name)
    require(checksum(path) == hashes[name], f'wrong checksum for {name}')
    return path


def apt_proof(system, download, root):
    # Verify the frozen archive receipt as a historical document, never as an
    # active apt source. Every file including the receipt is pinned by digest.
    receipt = download(system + '-InRelease')
    verified = root / 'signed'
    if shutil.which('sqv'):
        run('sqv', '--keyring', KEYRING, '--cleartext', '--output', verified, receipt)
    else:
        run('gpgv', '--keyring', KEYRING, '--output', verified, receipt)
    lines = [line.split() for line in verified.read_text().splitlines()]
    accepted = set()
    for suffix, arch in [('Packages.xz', 'arm64'), ('all.xz', 'all')]:
        index = download(system + '-' + suffix)
        row = [checksum(index), str(index.stat().st_size), f'main/binary-{arch}/Packages.xz']
        require(row in lines, 'unsigned package index')
        content = lzma.decompress(index.read_bytes()).decode()
        accepted.update(re.findall(r'^SHA256: ([0-9a-f]{64})$', content, re.M))
    return accepted


def apt_command(files, expected, approved):
    for name, path in files.items():
        require(checksum(path) in approved and run('dpkg-deb', '-f', path, 'Package').strip() == name
                and run('dpkg-deb', '-f', path, 'Version').strip() == expected[name],
                f'unverified archive for {name}')
    plan = run('apt-get', '-s', 'install', '--no-remove', '--allow-downgrades', '--only-upgrade',
               '--no-install-recommends', *files.values())
    changes = {}
    for line in plan.splitlines():
        words = line.split()
        if not words or words[0] not in ('Inst', 'Remv', 'Purg', 'Conf'):
            continue
        name = words[1].split(':')[0]
        require(name in expected and words[0] in ('Inst', 'Conf'), 'another package would change')
        if words[0] == 'Inst':
            changes[name] = line.partition('(')[2].split()[0]
    require(changes == expected, 'the transaction differs from the requested return')
    # Install only the verified local archives, with no second dependency solve.
    options = ['--force-confdef', '--force-confold', '--install']
    run('dpkg', '--no-act', *options, *files.values())
    return ['dpkg', *options, *files.values()]


def rpm_command(files, expected, installed):
    for name, path in files.items():
        proof = run('rpmkeys', '--checksig', '--verbose', path)
        require(re.search(r'signature.*:\s*OK\s*$', proof, re.I | re.M),
                f'signature verification failed for {name}')
        label = run('rpm', '-qp', '--qf', '%{NAME} %{EPOCHNUM}:%{VERSION}-%{RELEASE}', path)
        require(label == f'{name} {expected[name]}', f'unexpected version of {name}')
        for row in run('rpm', '-qp', '--obsoletes', path).splitlines():
            require(row.split()[0] not in installed, 'another package could be replaced')
    cmd = ['rpm', '-F', '--oldpackage', *files.values()]
    run(*cmd, '--test')
    return cmd


def arch_command(files, expected, download, root):
    for path in files.values():
        run('pacman-key', '--verify', download(path.name + '.sig'), path)
    plan = run('pacman', '-Up', '--noconfirm', '--print-format', '%n %v', *files.values())
    require(dict(line.split() for line in plan.splitlines()) == expected,
            'another package would change')
    # Check again under pacman's transaction lock. Installation of an extra
    # dependency and removal of an installed package both abort the transaction.
    guard = root / 'scope.py'
    guard.write_text('import sys\nsys.exit(set(sys.stdin.read().split()) != ' + repr(set(files)) + ')\n')
    for op, command in [('Upgrade', f'/usr/bin/python3 -I {guard}'),
                        ('Install\nOperation = Remove', '/usr/bin/false')]:
        hook = root / ('00-aurora-' + op.splitlines()[0] + '.hook')
        hook.write_text(f'[Trigger]\nOperation = {op}\nType = Package\nTarget = *\n\n'
                        f'[Action]\nWhen = PreTransaction\nExec = {command}\n'
                        'NeedsTargets\nAbortOnFail\n')
    return ['pacman', '--hookdir', root, '-U', '--noconfirm', *files.values()]


class GuardUnavailable(ValueError):
    """Package versions are correct but speaker protection is unconfirmed."""


def guard_running():
    try:
        text = run('systemctl', 'show', '--property=LoadState,ActiveState,SubState,MainPID', GUARD)
        state = dict(line.split('=', 1) for line in text.splitlines())
        if state['LoadState'] == 'loaded':
            if state['ActiveState'] == 'inactive':
                return False
            if (state['ActiveState'] == 'active' and state['SubState'] == 'running'
                    and int(state['MainPID']) > 0):
                return True
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        pass
    raise ValueError(f'cannot verify {GUARD}. Keep the speakers muted and check the service')


def guard_needed():
    # Only a positively inactive unit should be left alone. A crash loop or
    # unavailable manager must not prevent installation of the working version.
    try:
        return guard_running()
    except ValueError:
        return True


def check_guard(was_running):
    if was_running:
        # A package script can queue a nonblocking try-restart. A synchronous
        # start waits for the notify service without stopping a healthy process.
        try:
            run('systemctl', 'start', GUARD)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError(f'could not start {GUARD}. Keep the speakers muted and check the service') from exc
    # systemctl start can succeed even when a unit condition prevented startup.
    require(guard_running(), f'{GUARD} is not running. Keep the speakers muted and check the service')


def restore(system, group, base):
    groups, hashes = MANIFEST[system]
    before = inventory(system)
    selected = select(groups[group], before)
    if not selected:
        if group == 'speakers' and 'speakerguardd-v2' in before:
            try:
                check_guard(False)
            except ValueError as exc:
                raise GuardUnavailable(f'No packages needed restoring. {exc}') from exc
        print('No installed packages in this group need restoring.')
        return
    with tempfile.TemporaryDirectory(prefix='aurora-return-', dir='/var/lib') as tmp:
        root = Path(tmp)

        def download(name):
            return fetch(base, name, hashes, root)

        expected = {name: old for name, (old, _) in selected.items()}
        files = {name: download(filename) for name, (_, filename) in selected.items()}
        if system == 'fedora':
            cmd = rpm_command(files, expected, before)
        elif system == 'arch':
            cmd = arch_command(files, expected, download, root)
        else:
            cmd = apt_command(files, expected, apt_proof(system, download, root))
        require(inventory(system) == before, 'another package transaction ran during verification')
        was_running = group == 'speakers' and guard_needed()
        transaction_error = None
        print('Restoring ' + ', '.join(sorted(expected)) + '.', flush=True)
        # Leave the native transaction in control of its own locks and timing.
        try:
            subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)
            require(inventory(system) == {**before, **expected},
                    'the package manager finished with unexpected versions')
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            advice = ('run sudo dpkg --configure -a, then repeat the same recovery command'
                      if system in ('debian', 'ubuntu') else 'repeat the same recovery command')
            if group == 'speakers':
                advice = 'keep sound muted and ' + advice
            transaction_error = f'the package transaction did not finish, {advice}'
            raise ValueError(transaction_error) from exc
        finally:
            if group == 'speakers':
                try:
                    check_guard(was_running)
                except ValueError as exc:
                    if transaction_error:
                        raise ValueError(f'{transaction_error}. {exc}') from exc
                    msg = 'The previous packages are back.'
                    if not was_running:
                        msg += ' Speaker protection was already inactive before recovery.'
                    raise GuardUnavailable(f'{msg} {exc}') from exc
    if group == 'speakers':
        print('Restart now before using the speakers.')
    print('Restored the previous packages. The next update may offer the newer packages again.')


if __name__ == '__main__':
    try:
        restore(*sys.argv[1:])
    except GuardUnavailable as exc:
        sys.exit(f'{exc}.')
    except (ValueError, OSError, KeyError, IndexError, lzma.LZMAError, subprocess.SubprocessError) as exc:
        sys.exit(f'Stopped. {exc}.')
