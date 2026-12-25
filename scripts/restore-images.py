#!/usr/bin/env python3
"""Offer the images again that main served at an earlier commit.

For new images that have to go. Every served Beta and Testing catalog of the
named profiles is replaced by the one at the same path in the earlier tree. Its
rows stay exactly as they were, Macs held back then included. Only its sequence
and date are new, because installers refuse a sequence below one they have seen.

`sign` runs in the catalog-signing environment and holds no write token.
`apply` runs without the key: it authenticates the catalogs against the pinned
root and accepts only that change. rc-promotion.json stays as it is, so the next
Beta still has to be newer than the images that were taken off.
"""

import argparse
import datetime
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('withhold_models', ROOT/'scripts/withhold-models.py')
hold = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hold)
rc = hold.rc


def by_path(tree, profiles, public):
    """{path: (digest, catalog)} of the named profiles' served copies."""
    return {path.relative_to(tree): (digest, catalog)
            for digest, (catalog, paths) in hold.served(tree, public).items()
            if catalog['models'] and {row.get('installationProfile') for row in catalog['models']} <= set(profiles)
            for path in paths}


def plan(current, source, profiles, public):
    """{earlier digest: (earlier catalog, served sequence, paths)} for every copy that differs."""
    now, then = by_path(current, profiles, public), by_path(source, profiles, public)
    for profile in profiles:
        for name, copies in (('main', now), ('the earlier commit', then)):
            if Path('Profiles')/profile/'channels/rc/catalog.signed.json' not in copies:
                raise ValueError(f'{profile}: no Beta images at {name}')
    if set(now) != set(then):
        raise ValueError('main and the earlier commit serve these profiles at different paths')
    result = {}
    for path, (digest, catalog) in then.items():
        served = now[path][1]
        if served['channel'] != catalog['channel']:
            raise ValueError(f'{path}: another channel at the earlier commit')
        old, sequence, paths = result.get(digest, (catalog, 0, []))
        result[digest] = (old, max(sequence, served['sequence'], catalog['sequence']), paths + [path])
    if all(now[path][1]['models'] == catalog['models'] for path, (_, catalog) in then.items()):
        raise ValueError('main already serves these images')
    return result


def sign(current, source, profiles, signing_key, output, now=None):
    public = rc.pinned_public()
    key_der = subprocess.check_output(['openssl', 'pkey', '-in', str(signing_key), '-pubout', '-outform', 'DER'])
    if key_der != rc.PUBLIC_DER_PREFIX + public:
        raise ValueError('catalog signing key differs from the pinned root')
    now = int(time.time()) if now is None else now
    issued = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    signed = {}
    with tempfile.TemporaryDirectory(prefix='aurora-restore-') as temporary:
        plain, detached = Path(temporary)/'catalog', Path(temporary)/'signature'
        for digest, (catalog, served, _) in plan(current, source, profiles, public).items():
            raw = (json.dumps({**catalog, 'sequence': max(now, served + 1), 'issuedAt': issued}, indent=2) + '\n').encode()
            plain.write_bytes(raw)
            subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(signing_key), '-rawin',
                            '-in', str(plain), '-out', str(detached)], check=True)
            signature = detached.read_bytes()
            rc.verify(raw, signature, public)
            signed[digest] = json.loads(rc.envelope_bytes(raw, signature))
    with output.open('x') as stream:
        json.dump(signed, stream)
    print(f'Signed {len(signed)} earlier catalogs of {" ".join(profiles)}')


def apply(current, source, profiles, signed):
    public = rc.pinned_public()
    targets = plan(current, source, profiles, public)
    envelopes = json.loads(rc._bounded(signed, 64 << 20))
    if set(envelopes) != set(targets):
        raise ValueError('the signed set was made for other catalogs')
    writes = []
    with tempfile.TemporaryDirectory(prefix='aurora-restore-') as temporary:
        for digest, (catalog, served, paths) in targets.items():
            envelope = Path(temporary)/digest
            envelope.write_text(json.dumps(envelopes[digest]))
            raw, signature = rc.read_envelope(envelope, public)
            new = json.loads(raw)
            if new != {**catalog, 'sequence': new.get('sequence'), 'issuedAt': new.get('issuedAt')}:
                raise ValueError('a signed catalog is not the earlier one')
            if type(new['sequence']) is not int or new['sequence'] <= served:
                raise ValueError('a signed catalog does not advance above the served sequence')
            for path in paths:
                if path.name == 'catalog.json':
                    writes += [(current/path, raw), ((current/path).with_name('catalog.json.sig'), signature)]
                else:
                    writes.append((current/path, rc.envelope_bytes(raw, signature)))
    for path, content in writes:
        path.write_bytes(content)
    print(f'Restored {len(targets)} catalogs ({len(writes)} files)')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('sign', 'apply'):
        command = commands.add_parser(name)
        command.add_argument('--current', type=Path, required=True, help='site/installer on main')
        command.add_argument('--source', type=Path, required=True, help='site/installer at the earlier commit')
        command.add_argument('--profiles', type=rc.selected_profiles, required=True)
    commands.choices['sign'].add_argument('--signing-key', type=Path, required=True)
    commands.choices['sign'].add_argument('--output', type=Path, required=True)
    commands.choices['apply'].add_argument('--signed', type=Path, required=True)
    arguments = parser.parse_args()
    if not arguments.profiles:
        parser.error('name the profiles')
    if arguments.command == 'sign':
        sign(arguments.current, arguments.source, arguments.profiles, arguments.signing_key, arguments.output)
    else:
        apply(arguments.current, arguments.source, arguments.profiles, arguments.signed)
