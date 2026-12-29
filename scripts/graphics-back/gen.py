#!/usr/bin/env python3
"""gen.py RPM_DIR DEB_DEBIAN DEB_UBUNTU OUT: collect the old packages under plain names and write back.sh."""
import hashlib, pathlib, re, shutil, subprocess, sys
rel, deb, ubu, out = map(pathlib.Path, sys.argv[1:5])
here = pathlib.Path(__file__).resolve().parent
out.mkdir(parents=True, exist_ok=True)
rows = []
def add(system, name, version, path, suffix):
    file = f'{system}-{name}{suffix}'
    shutil.copyfile(path, out / file)
    rows.append((system, name, version, hashlib.sha256(path.read_bytes()).hexdigest(), file))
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
