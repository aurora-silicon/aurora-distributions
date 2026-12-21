#!/usr/bin/env python3
"""Take one profile off the Edge channel by publishing a signed empty catalog.

An empty Edge catalog is what a profile without a qualified Edge image serves,
so installers fall back to the profile's other channels. The withdrawn catalog
and its evidence stay in the Git history.

`sign` runs in the catalog-signing environment and holds no write token.
`apply` runs without the key: it authenticates the catalog against the pinned
root and writes only that profile's Edge directory and, when the root fallback
serves the same profile, the fallback's.
"""

import argparse
import datetime
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('promote_rc', ROOT/'scripts/promote-rc.py')
rc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rc)

PROFILE = re.compile(r'[a-z0-9]+-[a-z0-9]+')
NAMES = ('catalog.json', 'catalog.json.sig', 'catalog.signed.json')
FIELDS = {'schemaVersion', 'sequence', 'issuedAt', 'channel', 'models'}


def edge_catalog(directory, public):
    """An Edge directory's authenticated catalog; the directory must hold only plain files."""
    if any(path.is_symlink() for path in (directory, *directory.parents)) or not directory.is_dir():
        raise ValueError(f'unsafe Edge directory: {directory}')
    if any(path.is_symlink() or not path.is_file() for path in directory.iterdir()):
        raise ValueError(f'unsafe entry in the Edge directory: {directory}')
    raw, _ = rc.read_envelope(directory/'catalog.signed.json', public)
    catalog = json.loads(raw)
    rc.validate_catalog(catalog, 'edge')
    return catalog


def served_edge(current, profile, public):
    """Every Edge directory that offers `profile`, and the highest sequence among them.

    The root fallback serves one profile's catalog, so it is withdrawn with it.
    """
    if PROFILE.fullmatch(profile or '') is None:
        raise ValueError('invalid profile name')
    record = current/'edge-train.json'
    if record.exists() or record.is_symlink():
        raise ValueError('an Edge train is adopted; withdraw Macs through the train instead')
    directory = current/'Profiles'/profile/'channels/edge-alpha'
    served = edge_catalog(directory, public)
    if not served['models']:
        raise ValueError(f'{profile}: Edge is already empty')
    targets, sequence = [directory], served['sequence']
    root = current/'channels/edge-alpha'
    if root.exists() or root.is_symlink():
        fallback = edge_catalog(root, public)
        if profile in {model.get('installationProfile') for model in fallback['models']}:
            targets.append(root)
            sequence = max(sequence, fallback['sequence'])
    return targets, sequence


def sign(current, profile, signing_key, output, now=None):
    public = rc.pinned_public()
    key_der = subprocess.check_output(['openssl', 'pkey', '-in', str(signing_key), '-pubout', '-outform', 'DER'])
    if key_der != rc.PUBLIC_DER_PREFIX + public:
        raise ValueError('catalog signing key differs from the pinned root')
    _, floor = served_edge(current, profile, public)
    now = int(time.time()) if now is None else now
    issued = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    raw = (json.dumps({'schemaVersion': 5, 'sequence': max(now, floor + 1),
                       'issuedAt': issued, 'channel': 'edge', 'models': []}, indent=2) + '\n').encode()
    with tempfile.TemporaryDirectory(prefix='aurora-edge-') as temporary:
        plain, detached = Path(temporary)/'catalog', Path(temporary)/'signature'
        plain.write_bytes(raw)
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(signing_key), '-rawin',
                        '-in', str(plain), '-out', str(detached)], check=True)
        signature = detached.read_bytes()
    rc.verify(raw, signature, public)
    with output.open('xb') as stream:
        stream.write(rc.envelope_bytes(raw, signature))
    print(f'Signed an empty Edge catalog for {profile}')


def apply(current, profile, signed):
    public = rc.pinned_public()
    targets, floor = served_edge(current, profile, public)
    raw, signature = rc.read_envelope(signed, public)
    catalog = json.loads(raw)
    if (set(catalog) != FIELDS or catalog['schemaVersion'] != 5 or catalog['channel'] != 'edge'
            or catalog['models'] != [] or type(catalog['sequence']) is not int):
        raise ValueError('the signed catalog is not an empty Edge catalog')
    if catalog['sequence'] <= floor:
        raise ValueError('the empty catalog does not advance above the served Edge sequence')
    content = dict(zip(NAMES, (raw, signature, rc.envelope_bytes(raw, signature))))
    for directory in targets:
        for path in sorted(directory.iterdir()):
            if path.name in content:
                path.write_bytes(content[path.name])
            else:
                # The evidence describes the withdrawn image, so it goes with it.
                path.unlink()
    print(f'Withdrew {profile} from Edge in {len(targets)} place(s)')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('sign', 'apply'):
        command = commands.add_parser(name)
        command.add_argument('--current', type=Path, required=True, help='site/installer on main')
        command.add_argument('--profile', required=True)
    commands.choices['sign'].add_argument('--signing-key', type=Path, required=True)
    commands.choices['sign'].add_argument('--output', type=Path, required=True)
    commands.choices['apply'].add_argument('--signed', type=Path, required=True)
    arguments = parser.parse_args()
    if arguments.command == 'sign':
        sign(arguments.current, arguments.profile, arguments.signing_key, arguments.output)
    else:
        apply(arguments.current, arguments.profile, arguments.signed)
