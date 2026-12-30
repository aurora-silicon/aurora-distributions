#!/usr/bin/env python3
"""Attach the two package recovery actions to an already generated back.sh."""
import argparse
import csv
import hashlib
import json
import re
import shutil
from pathlib import Path

GAMES = {'steam', 'aurora-steam-native', 'aurora-proton', 'fex-emu', 'fex-emu-steam'}
SPEAKERS = {'speakerguardd-v2', 'aurora-speaker-upgrade'}
EXTRA = {
    'alarm': set(),
    'debian': {'fex-emu-config'},
    'ubuntu': {'fex-emu-config'},
    'fedora': {'fex-emu-devel', 'fex-emu-filesystem', 'fex-emu-thunks', 'fex-emu-utils',
               'speakerguardd-v2-selinux'},
}


def collect(root, output, distro):
    source = root / distro
    files = {}
    groups = {'games': {}, 'speakers': {}}
    expected = GAMES | SPEAKERS | EXTRA[distro]

    def save(path, target, expected_hash=None):
        if not path.is_file() or path.is_symlink() or not re.fullmatch(r'[-A-Za-z0-9_.]+', target):
            raise ValueError(f'Invalid recovery file {path.name}')
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if expected_hash is not None and expected_hash != digest:
            raise ValueError(f'Checksum mismatch for {target}')
        files[target] = digest
        shutil.copyfile(path, output / target)

    with (source / 'packages.tsv').open() as stream:
        for row in csv.DictReader(stream, delimiter='\t'):
            name = row['package']
            if name not in expected:
                continue
            group = 'speakers' if name.startswith(('speakerguardd-', 'aurora-speaker-')) else 'games'
            if name in groups[group] or not row['old'] or not row['new'] or row['old'] == row['new']:
                raise ValueError(f'Invalid versions for {name}')
            previous = source / row['previous']
            if previous.parent != source / 'previous':
                raise ValueError(f'Invalid archive location for {name}')
            ext = {'fedora': '.rpm', 'alarm': '.pkg.tar.xz'}.get(distro, '.deb')
            if not previous.name.endswith(ext):
                raise ValueError(f'Unexpected format for {name}')
            asset = f'{distro}-{name}{ext}'
            save(previous, asset, row['oldSHA256'])
            if distro == 'alarm':
                save(Path(str(previous) + '.sig'), asset + '.sig')
            groups[group][name] = [row['old'], row['new'], asset]

    if set(groups['games']) | set(groups['speakers']) != expected:
        raise ValueError(f'Incomplete recovery data for {distro}')
    if distro in ('debian', 'ubuntu'):
        for suffix in ('InRelease', 'Packages.xz', 'all.xz'):
            asset = f'{distro}-{suffix}'
            save(source / 'public' / asset, asset)
    return groups, files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('packages', type=Path)
    parser.add_argument('driver_script', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    script = args.driver_script.read_text()
    anchor = '\tdetect\n\tcase '
    if script.count(anchor) != 1 or '@FILES@' in script:
        parser.error('Expected one completed graphics recovery script')
    args.output.mkdir()
    data = {('arch' if d == 'alarm' else d): collect(args.packages, args.output, d)
            for d in EXTRA}
    code = Path(__file__).with_name('recover.py').read_text()
    if code.count('MANIFEST = {}') != 1:
        parser.error('Missing manifest location')
    code = code.replace('MANIFEST = {}', 'MANIFEST = ' + json.dumps(data, sort_keys=True))
    dispatch = """\tif [[ ${1-} == games || ${1-} == speakers ]]; then
\t\t(( $# == 1 )) || die 'choose just games or speakers.'
\t\tcommand -v python3 >/dev/null || die 'Python 3 is needed to restore these packages.'
\t\tpython3 -I - "$system" "$1" "$BASE" <<'AURORA_RETURN'
""" + code + """AURORA_RETURN
\t\treturn $?
\tfi
"""
    (args.output / 'back.sh').write_text(script.replace(anchor, '\tdetect\n' + dispatch + '\tcase '))


if __name__ == '__main__':
    main()
