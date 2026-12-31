#!/usr/bin/env python3
"""gen.py RPM_DIR DEB_DEBIAN DEB_UBUNTU OUT SYSTEM=VERSION...: collect the old packages under plain names and write back.sh.

VERSION is the new driver's, without the epoch, for fedora, arch, debian and ubuntu.
"""
import hashlib, pathlib, re, shutil, subprocess, sys
rel, deb, ubu, out = map(pathlib.Path, sys.argv[1:5])
here = pathlib.Path(__file__).resolve().parent
new = dict(a.split('=', 1) for a in sys.argv[5:])
assert set(new) == {'fedora', 'arch', 'debian', 'ubuntu'} and all(new.values()), 'name the new version of all four systems'
out.mkdir(parents=True, exist_ok=True)
rows = []
def add(system, name, version, path, suffix):
    file = f'{system}-{name}{suffix}'
    shutil.copyfile(path, out / file)
    # All graphics packages of a system share the version, but not the epoch.
    epoch = version.split(':')[0] + ':' if ':' in version else ''
    assert epoch + new[system] != version, f'{system} {name}: old and new are the same'
    rows.append((system, name, version, epoch + new[system], hashlib.sha256(path.read_bytes()).hexdigest(), file))
def run(*cmd): return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
# Name and version, with the epoch, come from the packages themselves: one of
# Fedora's has another epoch than the rest.
rpms = run('docker', 'run', '--rm', '-v', f'{rel.resolve()}:/r:ro', 'registry.fedoraproject.org/fedora:45', 'bash', '-c',
           "for f in /r/*.rpm; do rpm -qp --qf '%{NAME} %{EPOCHNUM}:%{VERSION}-%{RELEASE}' \"$f\" 2>/dev/null; echo \" ${f##*/}\"; done")
for line in rpms.splitlines():
    name, version, file = line.split()
    add('fedora', name, version, rel / file, '.rpm')
for p in sorted(rel.glob('*.pkg.tar.*')):
    if p.suffix == '.sig': continue
    info = dict(l.split(' = ', 1) for l in run('bsdtar', 'xOf', str(p), '.PKGINFO').splitlines() if ' = ' in l)
    add('arch', info['pkgname'], info['pkgver'], p, '.pkg.tar' + p.suffix)
for system, d in (('debian', deb), ('ubuntu', ubu)):
    for p in sorted(d.glob('*.deb')):
        member = next(m for m in run('bsdtar', 'tf', str(p)).split() if m.startswith('control.tar'))
        control = subprocess.run(['bash', '-c', 'bsdtar xOf "$1" "$2" | bsdtar xOf - ./control', '_', str(p), member], check=True, capture_output=True, text=True).stdout
        field = dict(l.split(': ', 1) for l in control.splitlines() if re.match(r'[A-Z][A-Za-z-]*: ', l))
        add(system, field['Package'], field['Version'], p, '.deb')
text = (here / 'back.sh.in').read_text()
for key, value in dict(SHORT='https://aurorasilicon.org/back', MESA_COMMIT='6e98bc6c8765cdc25fcf0a51d140827123203449',
        BASE='https://github.com/aurora-silicon/aurora-distributions/releases/download/graphics-20261229', FILES='\n'.join(' '.join(r) for r in rows)).items():
    text = text.replace(f'@{key}@', value)
assert not re.search(r'@[A-Z_]+@', text)
(out / 'back.sh').write_text(text)
print(len(rows), 'files')
