#!/usr/bin/env python3
"""Publish an authenticated Testing delivery set on the Beta (rc) channel.

Beta carries tagged beta releases. A beta is an exact Testing delivery set that
main already adopted: the same models, payload URLs, digests and metadata. Only
the signed `channel` becomes `rc`, the sequence advances above the served Beta
floor, and optionally the installer link names the beta's installer release.
`--profiles` publishes only the named profiles; the rest of Beta stays as served.

`sign` runs in the catalog-signing environment and holds no write token: it
authenticates every profile's Testing catalog at the selected main revision and
signs the rc catalogs. `apply` runs without the key: it authenticates the signed
rc catalogs against the pinned root, checks them against the same Testing set
and the served rc floors, and writes only the rc channel paths. Neither step
touches Testing, Stable or Edge, and Edge can never be fed from here.
"""

import argparse
import base64
import copy
import datetime
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from channel_policy import validate_catalog  # noqa: E402
from firstboot_qa_gate import neo_tested, report_known_gaps, validate_promotion_qa  # noqa: E402

HELD_LIST = ROOT/'keys/held-models.json'

PUBLIC_DER_PREFIX = bytes.fromhex('302a300506032b6570032100')
EXECUTION_FIELDS = ('engineVersion', 'engineDigest', 'engineArtifact',
                    'repairManifestDigest', 'repairManifestArtifact')
ROOT_PROFILE = 'fedora-gnome'
LABEL = re.compile(r'(?:beta|rc)\.[1-9][0-9]{0,3}')
INSTALLER_TAG = re.compile(r'v([0-9]+\.[0-9]+\.[0-9]+)(?:-(?:alpha|beta|rc)\.[1-9][0-9]*)?')
INSTALLER_RELEASE = 'https://github.com/aurora-silicon/aurora-installer/releases/tag/'
REVISION = re.compile(r'[0-9a-f]{40}')
RECEIPT = 'rc-promotion.json'
# Fields a Beta catalog may differ from its Testing source in.
RESIGNED_FIELDS = ('channel', 'sequence', 'issuedAt', 'installer')


def verify(raw, signature, public):
    with tempfile.TemporaryDirectory(prefix='aurora-rc-verify-') as temporary:
        work = Path(temporary)
        (work/'key.der').write_bytes(PUBLIC_DER_PREFIX + public)
        (work/'catalog').write_bytes(raw)
        (work/'signature').write_bytes(signature)
        subprocess.run(['openssl', 'pkeyutl', '-verify', '-pubin', '-keyform', 'DER',
                        '-inkey', str(work/'key.der'), '-rawin', '-in', str(work/'catalog'),
                        '-sigfile', str(work/'signature')], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _bounded(path, limit=1500000):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f'unsafe or missing file: {path}')
    return path.read_bytes()


def read_envelope(path, public):
    envelope = json.loads(_bounded(path))
    if (not isinstance(envelope, dict) or set(envelope) != {'schema_version', 'catalog', 'signature'}
            or type(envelope['schema_version']) is not int or envelope['schema_version'] != 1):
        raise ValueError(f'invalid catalog envelope: {path}')
    raw = base64.b64decode(envelope['catalog'], validate=True)
    signature = base64.b64decode(envelope['signature'], validate=True)
    if not 0 < len(raw) <= 1048576 or len(signature) != 64:
        raise ValueError(f'invalid catalog size: {path}')
    verify(raw, signature, public)
    return raw, signature


def envelope_bytes(raw, signature):
    return (json.dumps({'schema_version': 1, 'catalog': base64.b64encode(raw).decode(),
                        'signature': base64.b64encode(signature).decode()},
                       separators=(',', ':')) + '\n').encode()


def pinned_public():
    public = (ROOT/'keys/catalog.ed25519.pub').read_bytes()
    if len(public) != 32:
        raise ValueError('invalid pinned catalog root')
    return public


def profiles_of(installer):
    directory = installer/'Profiles'
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('no profile directory')
    names = []
    for path in sorted(directory.iterdir()):
        if path.is_symlink() or not path.is_dir() or re.fullmatch(r'[a-z0-9]+-[a-z0-9]+', path.name) is None:
            raise ValueError(f'unsafe profile entry: {path.name}')
        names.append(path.name)
    if ROOT_PROFILE not in names:
        raise ValueError('the Testing set has no Fedora GNOME root profile')
    return names


def selected_profiles(text):
    """The named profiles, or None for every profile."""
    names = text.split()
    if len(set(names)) != len(names):
        raise ValueError('name each profile once')
    return sorted(names) or None


def testing_set(source, models_manifest, public, selected=None):
    """Each selected profile's authenticated, complete Testing catalog at the source revision."""
    allowed = set(json.loads(_bounded(models_manifest))['supported'])
    if not allowed:
        raise ValueError('empty supported model manifest')
    result = {}
    available = profiles_of(source)
    unknown = set(selected or ()) - set(available)
    if unknown:
        raise ValueError('no such Testing profile: ' + ', '.join(sorted(unknown)))
    for profile in selected or available:
        directory = source/'Profiles'/profile
        raw, signature = read_envelope(directory/'channels/testing/catalog.signed.json', public)
        if (_bounded(directory/'catalog.json') != raw or _bounded(directory/'catalog.json.sig') != signature):
            raise ValueError(f'{profile}: served Testing envelope differs from the adopted catalog')
        catalog = json.loads(raw)
        # Only a catalog signed for Testing qualifies; an unchannelled legacy
        # catalog or one signed for any other channel (Edge included) does not.
        if catalog.get('channel') != 'testing' or catalog.get('schemaVersion') != 5:
            raise ValueError(f'{profile}: source is not a signed schema 5 Testing catalog')
        validate_catalog(catalog, 'testing')
        models = catalog['models']
        if (len(models) != len(allowed) or {model.get('deviceIdentifier') for model in models} != allowed
                or any(model.get('status') != 'enabled' or model.get('installationProfile') != profile
                       or set(model) & set(EXECUTION_FIELDS)
                       or not all(key in model for key in ('metadataArtifact', 'metadataDigest',
                                                          'payloadArtifact', 'payloadDigest'))
                       for model in models)):
            raise ValueError(f'{profile}: Testing is not a complete public delivery for every supported Mac')
        result[profile] = (raw, catalog)
    return result


def _served_sequence(path, channel, public, label):
    if not path.exists() and not path.is_symlink():
        return 0
    raw, _ = read_envelope(path, public)
    catalog = json.loads(raw)
    validate_catalog(catalog, channel)
    if catalog.get('channel') != channel:
        raise ValueError(f'{label}: served catalog does not declare {channel}')
    return catalog['sequence']


def served_rc_sequence(current, profile, public):
    """The Beta rollback floor for `profile`: the highest sequence among every
    authenticated served copy adoption overwrites (the Fedora GNOME profile is
    also served as the root fallback)."""
    paths = [current/'Profiles'/profile/'channels/rc/catalog.signed.json']
    if profile == ROOT_PROFILE:
        paths.append(current/'channels/rc/catalog.signed.json')
    return max(_served_sequence(path, 'rc', public, profile) for path in paths)


def served_testing_sequence(current, profile, public):
    return _served_sequence(current/'Profiles'/profile/'channels/testing/catalog.signed.json',
                            'testing', public, profile)


def served_receipt(current):
    path = current/RECEIPT
    if not path.exists() and not path.is_symlink():
        return {}
    receipt = json.loads(_bounded(path, 1048576))
    if receipt.get('schema') != 1 or receipt.get('channel') != 'rc':
        raise ValueError('invalid served Beta promotion record')
    return receipt


def with_kept_profiles(receipt, previous):
    """The new promotion record plus the records of the profiles it leaves as served."""
    origin = {key: previous[key] for key in ('label', 'source_revision', 'installer_release_tag',
                                            'qa_receipt_sha256') if key in previous}
    kept = {profile: {**origin, **record} for profile, record in previous.get('profiles', {}).items()
            if profile not in receipt['profiles']}
    gaps = [gap for gap in previous.get('qa_known_gaps', []) if gap['profile'] in kept]
    merged = {**receipt, 'profiles': dict(sorted({**kept, **receipt['profiles']}.items()))}
    if gaps:
        merged['qa_known_gaps'] = gaps + receipt.get('qa_known_gaps', [])
    return merged


def previous_promotion(current):
    """Per-profile Testing sequences the served Beta was promoted from."""
    receipt = served_receipt(current)
    floors = {}
    for profile, record in receipt.get('profiles', {}).items():
        sequence = record.get('testing_sequence', 0)
        if type(sequence) is not int or sequence < 0:
            raise ValueError('invalid served Beta promotion record')
        floors[profile] = sequence
    return floors


def beta_catalog(testing, sequence, issued, installer_release_tag):
    catalog = copy.deepcopy(testing)
    catalog.update(channel='rc', sequence=sequence, issuedAt=issued)
    if installer_release_tag is not None:
        version = INSTALLER_TAG.fullmatch(installer_release_tag).group(1)
        installer = dict(catalog.get('installer') or {})
        installer.update(latestVersion=version, downloadURL=INSTALLER_RELEASE + installer_release_tag)
        catalog['installer'] = installer
    return catalog


def check_source_age(sources, current, public, allow_older):
    """Never promote a Testing set older than the one the served Beta came
    from; older than main's current Testing needs an explicit allow_older."""
    promoted = previous_promotion(current)
    for profile, (_, testing) in sources.items():
        if testing['sequence'] < promoted.get(profile, 0):
            raise ValueError(f'{profile}: Testing set is older than the one the served Beta came from')
        if not allow_older and testing['sequence'] < served_testing_sequence(current, profile, public):
            raise ValueError(f'{profile}: Testing set is older than main\'s Testing; pass allow-older to promote it')


def check_inputs(label, source_revision, installer_release_tag):
    if LABEL.fullmatch(label or '') is None:
        raise ValueError('label must be beta.N or rc.N')
    if REVISION.fullmatch(source_revision or '') is None:
        raise ValueError('source revision must be a full commit hash')
    if installer_release_tag is not None and INSTALLER_TAG.fullmatch(installer_release_tag) is None:
        raise ValueError('installer release tag must be vX.Y.Z or vX.Y.Z-(alpha|beta|rc).N')


def sign(source, models_manifest, current, signing_key, output, label, source_revision,
         installer_release_tag=None, now=None, allow_older=False, qa_receipt=None, selected=None):
    check_inputs(label, source_revision, installer_release_tag)
    if output.exists():
        raise ValueError('output must be new')
    public = pinned_public()
    key_der = subprocess.check_output(['openssl', 'pkey', '-in', str(signing_key), '-pubout', '-outform', 'DER'])
    if key_der != PUBLIC_DER_PREFIX + public:
        raise ValueError('catalog signing key differs from the pinned root')
    sources = testing_set(source, models_manifest, public, selected)
    if set(profiles_of(current)) != set(profiles_of(source)):
        raise ValueError('the Testing set at the source revision names other profiles than main serves')
    qa_gaps = []
    qa_digest = validate_promotion_qa(qa_receipt, sources, qa_gaps)
    neo = neo_tested(qa_receipt, sources, HELD_LIST)
    check_source_age(sources, current, public, allow_older)
    now = int(time.time()) if now is None else now
    issued = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    receipt = {'schema': 1, 'channel': 'rc', 'label': label, 'source_revision': source_revision,
               'installer_release_tag': installer_release_tag, 'allow_older': bool(allow_older),
               'profiles': {}}
    receipt['qa_receipt_sha256'] = qa_digest
    receipt['qa_known_gaps'] = qa_gaps
    report_known_gaps(qa_gaps)
    with tempfile.TemporaryDirectory(prefix='aurora-rc-', dir=output.parent) as temporary:
        staged = Path(temporary)/'signed'
        for profile, (testing_raw, testing) in sources.items():
            floor = served_rc_sequence(current, profile, public)
            sequence = max(now, floor + 1)
            raw = (json.dumps(beta_catalog(testing, sequence, issued, installer_release_tag), indent=2)
                   + '\n').encode()
            target = staged/'Profiles'/profile/'channels/rc'
            target.mkdir(parents=True)
            (target/'catalog.json').write_bytes(raw)
            subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(signing_key), '-rawin',
                            '-in', str(target/'catalog.json'), '-out', str(target/'catalog.json.sig')],
                           check=True)
            signature = (target/'catalog.json.sig').read_bytes()
            verify(raw, signature, public)
            (target/'catalog.signed.json').write_bytes(envelope_bytes(raw, signature))
            receipt['profiles'][profile] = {
                'testing_catalog_sha256': hashlib.sha256(testing_raw).hexdigest(),
                'rc_catalog_sha256': hashlib.sha256(raw).hexdigest(),
                'sequence': sequence, 'testing_sequence': testing['sequence'],
                'models': len(testing['models']), 'neo_tested': neo}
            if neo:
                receipt['profiles'][profile]['neo_payload_digest'] = testing['models'][0]['payloadDigest']
        if ROOT_PROFILE in sources:
            root = staged/'channels/rc'
            root.mkdir(parents=True)
            for name in ('catalog.json', 'catalog.json.sig', 'catalog.signed.json'):
                (root/name).write_bytes((staged/'Profiles'/ROOT_PROFILE/'channels/rc'/name).read_bytes())
        (staged/RECEIPT).write_text(json.dumps(receipt, indent=2) + '\n')
        staged.rename(output)
    print(f'Signed Beta ({label}) catalogs for {len(sources)} profiles from Testing at {source_revision}')


def apply(signed, source, models_manifest, current, expected, qa_receipt=None, selected=None):
    """Authenticate the signed Beta set and write only the rc channel paths into `current`.

    `expected` holds the dispatch inputs (label, source_revision,
    installer_release_tag, allow_older); the signed receipt must name exactly
    them, and `source` must be that revision's tree.
    """
    public = pinned_public()
    receipt = json.loads(_bounded(signed/RECEIPT))
    check_inputs(receipt.get('label'), receipt.get('source_revision'), receipt.get('installer_release_tag'))
    for key in ('label', 'source_revision', 'installer_release_tag', 'allow_older'):
        if receipt.get(key) != expected.get(key):
            raise ValueError(f'the signed Beta set was made for another {key} than this dispatch requested')
    sources = testing_set(source, models_manifest, public, selected)
    qa_gaps = []
    qa_digest = validate_promotion_qa(qa_receipt, sources, qa_gaps)
    neo = neo_tested(qa_receipt, sources, HELD_LIST)
    if any(record.get('neo_tested') is not neo for record in receipt.get('profiles', {}).values()):
        raise ValueError('the signed Beta set was made while the MacBook Neo was held differently')
    if receipt.get('qa_receipt_sha256') != qa_digest:
        raise ValueError('the signed Beta set was made with a different first-boot QA receipt')
    if receipt.get('qa_known_gaps', []) != qa_gaps:
        raise ValueError('the signed Beta set notes other first-boot QA known gaps than the receipt')
    report_known_gaps(qa_gaps)
    served = set(profiles_of(current))
    profiles = served if selected is None else set(selected)
    if not profiles <= served or receipt.get('channel') != 'rc' or set(receipt.get('profiles', {})) != profiles or set(sources) != profiles:
        raise ValueError('the signed Beta set does not cover exactly the requested profiles')
    # The apply job checks out main again. A delivery or a hold can advance
    # Testing while this signed set is waiting to be adopted.
    check_source_age(sources, current, public, expected['allow_older'])
    writes = []
    for profile in sorted(profiles):
        directory = signed/'Profiles'/profile/'channels/rc'
        raw, signature = read_envelope(directory/'catalog.signed.json', public)
        if _bounded(directory/'catalog.json') != raw or _bounded(directory/'catalog.json.sig') != signature:
            raise ValueError(f'{profile}: signed Beta envelope and raw catalog differ')
        catalog = json.loads(raw)
        validate_catalog(catalog, 'rc')
        testing_raw, testing = sources[profile]
        record = receipt['profiles'][profile]
        if record.get('neo_payload_digest') != (testing['models'][0]['payloadDigest'] if neo else None):
            raise ValueError(f'{profile}: Neo promotion record differs from the selected Testing image')
        stripped = {key: value for key, value in catalog.items() if key not in RESIGNED_FIELDS}
        wanted_fields = {key: value for key, value in testing.items() if key not in RESIGNED_FIELDS}
        if (catalog.get('channel') != 'rc' or stripped != wanted_fields
                or record.get('testing_sequence') != testing['sequence']
                or record.get('testing_catalog_sha256') != hashlib.sha256(testing_raw).hexdigest()
                or record.get('rc_catalog_sha256') != hashlib.sha256(raw).hexdigest()
                or record.get('sequence') != catalog['sequence']):
            raise ValueError(f'{profile}: signed Beta catalog is not the selected Testing delivery set')
        tag = receipt.get('installer_release_tag')
        wanted = testing.get('installer') if tag is None else beta_catalog(testing, 0, '', tag)['installer']
        if catalog.get('installer') != wanted:
            raise ValueError(f'{profile}: signed Beta installer link differs from the request')
        if catalog['sequence'] <= served_rc_sequence(current, profile, public):
            raise ValueError(f'{profile}: Beta sequence does not advance above the served floor')
        target = current/'Profiles'/profile/'channels/rc'
        writes += [(target/'catalog.json', raw), (target/'catalog.json.sig', signature),
                   (target/'catalog.signed.json', envelope_bytes(raw, signature))]
        if profile == ROOT_PROFILE:
            root = current/'channels/rc'
            writes += [(root/'catalog.json', raw), (root/'catalog.json.sig', signature),
                       (root/'catalog.signed.json', envelope_bytes(raw, signature))]
    record = with_kept_profiles(receipt, served_receipt(current))
    writes.append((current/RECEIPT, (json.dumps(record, indent=2) + '\n').encode()))
    for path, content in writes:
        if path.is_symlink():
            raise ValueError(f'unsafe target: {path}')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    print(f'Applied Beta ({receipt["label"]}) to {len(profiles)} profiles')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('sign', 'apply'):
        command = commands.add_parser(name)
        command.add_argument('--source', type=Path, required=True,
                             help='site/installer tree at the selected Testing revision')
        command.add_argument('--models', type=Path, required=True,
                             help='keys/supported-models.json at the selected Testing revision')
        command.add_argument('--current', type=Path, required=True, help='site/installer on main')
    commands.choices['sign'].add_argument('--signing-key', type=Path, required=True)
    commands.choices['sign'].add_argument('--output', type=Path, required=True)
    commands.choices['sign'].add_argument('--label', required=True)
    commands.choices['sign'].add_argument('--source-revision', required=True)
    for name in ('sign', 'apply'):
        commands.choices[name].add_argument('--installer-release-tag')
        commands.choices[name].add_argument('--allow-older', action='store_true')
        commands.choices[name].add_argument('--profiles', type=selected_profiles, default=None,
                                            help='publish only these, for example "arch-gnome arch-kde"')
        commands.choices[name].add_argument('--qa-receipt', type=Path, required=True,
                                            help='QA receipt with seven families and image first starts per profile')
    commands.choices['apply'].add_argument('--signed', type=Path, required=True)
    commands.choices['apply'].add_argument('--label', required=True)
    commands.choices['apply'].add_argument('--source-revision', required=True)
    arguments = parser.parse_args()
    if arguments.command == 'sign':
        sign(arguments.source, arguments.models, arguments.current, arguments.signing_key, arguments.output,
             arguments.label, arguments.source_revision, arguments.installer_release_tag or None,
             allow_older=arguments.allow_older, qa_receipt=arguments.qa_receipt, selected=arguments.profiles)
    else:
        apply(arguments.signed, arguments.source, arguments.models, arguments.current,
              {'label': arguments.label, 'source_revision': arguments.source_revision,
               'installer_release_tag': arguments.installer_release_tag or None,
               'allow_older': arguments.allow_older},
              qa_receipt=arguments.qa_receipt, selected=arguments.profiles)
