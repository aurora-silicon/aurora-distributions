#!/usr/bin/env python3
"""Stop offering the served Beta and Testing images to named Macs.

Every served copy of a Beta or Testing catalog that enables one of the Macs is
replaced by the same catalog with those rows `disabled`. The installer then
refuses the Mac before it changes the disk. Nothing else in a catalog changes
but its sequence and date. Adopting a new delivery set, whose rows are enabled,
ends the hold; publishing a Beta is refused until then. `--profiles` limits the
hold to the images of those profiles, for an image that fails on some Macs only.
A hold that leaves no Mac in a catalog needs `--whole-image` as well.

`--offer` is the way back for an image that turned out to be fine: the same
catalog with those rows `enabled`. It is refused for a Mac and profile that
keys/held-models.json still holds back, so the list is changed and reviewed first.

The MacBook Neo comes back in Testing only. In Beta it takes `--qa-receipt`, with
both halves of the Neo passed on one of these images (firstboot_qa_gate.py).

`sign` runs in the catalog-signing environment and holds no write token.
`apply` runs without the key: it authenticates the catalogs against the pinned
root and accepts only that change to exactly the catalogs being served.
`check` refuses to publish the site while an image is offered to a Mac that
keys/held-models.json holds back. `fixed_profiles` names the profiles whose
images fix the reason and may offer that Mac again. It also refuses a Beta image
offered to the MacBook Neo without a recorded pass of both halves.
"""

import argparse
import datetime
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
HELD_LIST = ROOT/'keys/held-models.json'
_spec = importlib.util.spec_from_file_location('promote_rc', ROOT/'scripts/promote-rc.py')
rc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rc)
from firstboot_qa_gate import require_both_neos  # noqa: E402  (promote-rc.py adds scripts/ to the path)

MODEL = re.compile(r'apple,[a-z0-9]+')
NEO = 'apple,j700'


def requested(text):
    models = text.split()
    if not models or len(set(models)) != len(models) or any(MODEL.fullmatch(name) is None for name in models):
        raise ValueError('name each Mac once, as apple,<board>')
    return set(models)


def served(current, public):
    """Authenticated Beta and Testing catalogs by digest, with every file that serves each."""
    found = {}
    for path in sorted(current.rglob('catalog*.json')):
        if path.name == 'catalog.signed.json':
            raw, _ = rc.read_envelope(path, public)
        elif path.name == 'catalog.json':
            raw = rc._bounded(path)
            rc.verify(raw, rc._bounded(path.with_name('catalog.json.sig')), public)
        else:
            continue
        catalog = json.loads(raw)
        if catalog.get('channel') in ('rc', 'testing'):
            found.setdefault(hashlib.sha256(raw).hexdigest(), (catalog, []))[1].append(path)
    return found


def allowed(models, catalogs, held_file):
    """Refuse to offer an image to a Mac the committed list still holds back."""
    holds = json.loads(rc._bounded(held_file))
    kept = sorted({(row['deviceIdentifier'], str(row.get('installationProfile')))
                   for catalog, _ in catalogs.values() for row in catalog['models']
                   if row['deviceIdentifier'] in models & set(holds)
                   and row.get('installationProfile') not in holds[row['deviceIdentifier']]['fixed_profiles']})
    if kept:
        raise ValueError('keys/held-models.json still holds back ' + ', '.join('/'.join(entry) for entry in kept))


def held(catalog, models, sequence, issued, offer=False, whole=False):
    if not models <= {row['deviceIdentifier'] for row in catalog['models']}:
        raise ValueError('a served catalog does not list every named Mac')
    rows = [{**row, 'status': 'enabled' if offer else 'disabled'} if row['deviceIdentifier'] in models else row
            for row in catalog['models']]
    if not whole and all(row['status'] == 'disabled' for row in rows):
        raise ValueError('refusing to hold every Mac in a catalog')
    return {**catalog, 'sequence': sequence, 'issuedAt': issued, 'models': rows}


def affected(current, models, public, profiles=None, offer=False, held_file=HELD_LIST, qa_receipt=None):
    catalogs = served(current, public)
    if offer and NEO in models:
        if models != {NEO}:
            raise ValueError('offer the MacBook Neo on its own: it has its own rule')
        if qa_receipt is None:
            catalogs = {digest: entry for digest, entry in catalogs.items() if entry[0]['channel'] == 'testing'}
    elif qa_receipt is not None:
        raise ValueError('a first-boot QA receipt is only for offering the MacBook Neo again')
    offered = {row.get('installationProfile') for catalog, _ in catalogs.values() for row in catalog['models']}
    if profiles and set(profiles) - offered:
        raise ValueError('no such served profile: ' + ', '.join(sorted(set(profiles) - offered)))
    result = {digest: entry for digest, entry in catalogs.items()
              if any(row['deviceIdentifier'] in models and (row['status'] == 'disabled') == offer
                     and (not profiles or row.get('installationProfile') in profiles)
                     for row in entry[0]['models'])}
    if not result:
        raise ValueError('no served Beta or Testing catalog ' + ('holds back' if offer else 'offers') + ' these Macs')
    if offer:
        allowed(models, result, held_file)
    if qa_receipt is not None:
        beta = {row['installationProfile']: (b'', catalog) for catalog, _ in result.values()
                if catalog['channel'] == 'rc' for row in catalog['models']}
        if not beta:
            raise ValueError('no served Beta catalog holds back the MacBook Neo')
        require_both_neos(qa_receipt, beta)
    return result


def whole_image(whole, profiles, offer):
    if whole and (offer or not profiles):
        raise ValueError('holding an image from every Mac needs its profile by name')


def sign(current, models, signing_key, output, now=None, profiles=None, offer=False, held_file=HELD_LIST, whole=False,
         qa_receipt=None):
    whole_image(whole, profiles, offer)
    public = rc.pinned_public()
    key_der = subprocess.check_output(['openssl', 'pkey', '-in', str(signing_key), '-pubout', '-outform', 'DER'])
    if key_der != rc.PUBLIC_DER_PREFIX + public:
        raise ValueError('catalog signing key differs from the pinned root')
    now = int(time.time()) if now is None else now
    issued = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    signed = {}
    with tempfile.TemporaryDirectory(prefix='aurora-hold-') as temporary:
        plain, detached = Path(temporary)/'catalog', Path(temporary)/'signature'
        for digest, (catalog, _) in affected(current, models, public, profiles, offer, held_file,
                                                     qa_receipt).items():
            sequence = max(now, catalog['sequence'] + 1)
            raw = (json.dumps(held(catalog, models, sequence, issued, offer, whole), indent=2) + '\n').encode()
            plain.write_bytes(raw)
            subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(signing_key), '-rawin',
                            '-in', str(plain), '-out', str(detached)], check=True)
            signature = detached.read_bytes()
            rc.verify(raw, signature, public)
            signed[digest] = json.loads(rc.envelope_bytes(raw, signature))
    with output.open('x') as stream:
        json.dump(signed, stream)
    print(f'Signed {len(signed)} catalogs that {"offer to" if offer else "hold"} {len(models)} Macs')


def apply(current, models, signed, profiles=None, offer=False, held_file=HELD_LIST, whole=False, qa_receipt=None):
    whole_image(whole, profiles, offer)
    public = rc.pinned_public()
    targets = affected(current, models, public, profiles, offer, held_file, qa_receipt)
    envelopes = json.loads(rc._bounded(signed, 64 << 20))
    if set(envelopes) != set(targets):
        raise ValueError('the signed set was made for other catalogs than main serves')
    writes = []
    with tempfile.TemporaryDirectory(prefix='aurora-hold-') as temporary:
        for digest, (catalog, paths) in targets.items():
            envelope = Path(temporary)/digest
            envelope.write_text(json.dumps(envelopes[digest]))
            raw, signature = rc.read_envelope(envelope, public)
            new = json.loads(raw)
            if new != held(catalog, models, new.get('sequence'), new.get('issuedAt'), offer, whole):
                raise ValueError('a signed catalog changes more than the named Macs')
            if type(new['sequence']) is not int or new['sequence'] <= catalog['sequence']:
                raise ValueError('a signed catalog does not advance above the served sequence')
            for path in paths:
                if path.name == 'catalog.json':
                    writes += [(path, raw), (path.with_name('catalog.json.sig'), signature)]
                else:
                    writes.append((path, rc.envelope_bytes(raw, signature)))
    if qa_receipt is not None:
        record = rc.served_receipt(current)
        for catalog, _ in targets.values():
            if catalog['channel'] == 'rc':
                record['profiles'][catalog['models'][0]['installationProfile']]['neo_tested'] = True
        writes.append((current/rc.RECEIPT, (json.dumps(record, indent=2) + '\n').encode()))
    for path, content in writes:
        path.write_bytes(content)
    print(f'{"Offered to" if offer else "Held"} {len(models)} Macs in {len(targets)} catalogs ({len(writes)} files)')


def check(current, held_file):
    holds = json.loads(rc._bounded(held_file))
    for model, hold in holds.items():
        requested(model)
        if (set(hold) != {'reason', 'fixed_profiles'} or not isinstance(hold['reason'], str) or not hold['reason']
                or not isinstance(hold['fixed_profiles'], list)
                or not all(isinstance(name, str) for name in hold['fixed_profiles'])):
            raise ValueError(f'{model}: a hold needs a reason and a list of fixed profiles')
    offered, untested = set(), set()
    promoted = rc.served_receipt(current).get('profiles', {})
    for catalog, _ in served(current, rc.pinned_public()).values():
        for row in catalog['models']:
            if (catalog['channel'] == 'rc' and row['deviceIdentifier'] == NEO and row['status'] != 'disabled'
                    and promoted.get(row.get('installationProfile'), {}).get('neo_tested') is not True):
                untested.add(str(row.get('installationProfile')))
            hold = holds.get(row['deviceIdentifier'])
            if hold and row['status'] != 'disabled' and row.get('installationProfile') not in hold['fixed_profiles']:
                offered.add((row['deviceIdentifier'], str(row.get('installationProfile')), catalog['channel']))
    if offered:
        raise ValueError('images are offered to Macs held back in keys/held-models.json. Run withhold-models.yml for '
                         + ' '.join(sorted({model for model, _, _ in offered})) + ': '
                         + ', '.join('/'.join(entry) for entry in sorted(offered)))
    if untested:
        raise ValueError('Beta offers the MacBook Neo images that did not pass on both halves of it: '
                         + ', '.join(sorted(untested)))
    print('Held back and not offered: ' + (' '.join(sorted(holds)) or 'no Mac'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('sign', 'apply'):
        command = commands.add_parser(name)
        command.add_argument('--current', type=Path, required=True, help='site/installer on main')
        command.add_argument('--profiles', type=rc.selected_profiles, default=None,
                             help='hold only in these, for example "arch-gnome arch-kde"')
        command.add_argument('--models', type=requested, required=True, help='for example "apple,j414s apple,j416s"')
        command.add_argument('--offer', action='store_true', help='offer the images to these Macs again')
        command.add_argument('--whole-image', action='store_true',
                             help='allow a hold that leaves no Mac in the named profiles')
        command.add_argument('--qa-receipt', type=Path, default=None,
                             help='with --offer for apple,j700: both halves passed, so Beta offers it too')
    commands.choices['sign'].add_argument('--signing-key', type=Path, required=True)
    commands.choices['sign'].add_argument('--output', type=Path, required=True)
    commands.choices['apply'].add_argument('--signed', type=Path, required=True)
    command = commands.add_parser('check')
    command.add_argument('--current', type=Path, required=True, help='site/installer on main')
    command.add_argument('--held', type=Path, default=HELD_LIST)
    arguments = parser.parse_args()
    if arguments.command == 'check':
        check(arguments.current, arguments.held)
    elif arguments.command == 'sign':
        sign(arguments.current, arguments.models, arguments.signing_key, arguments.output,
             profiles=arguments.profiles, offer=arguments.offer, whole=arguments.whole_image,
             qa_receipt=arguments.qa_receipt)
    else:
        apply(arguments.current, arguments.models, arguments.signed, profiles=arguments.profiles,
              offer=arguments.offer, whole=arguments.whole_image, qa_receipt=arguments.qa_receipt)
