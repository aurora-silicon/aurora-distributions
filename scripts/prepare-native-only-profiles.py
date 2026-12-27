#!/usr/bin/env python3
"""Re-sign the image deliveries as native-only catalogs for an installer release.

Deliveries are schema 5 and name no engine. Schema 4 deliveries built before
that are still accepted, and their engine pins are dropped. The empty stable
and rc channel catalogs are re-signed as schema 5 as well, so an installer that
reads only schema 5 sees those channels as having no release yet. A published
Stable or Beta (rc) release is carried over byte for byte, never re-signed empty.
"""

import argparse
import base64
import datetime
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.request

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from channel_policy import descriptor as channel_descriptor, validate_catalog, legacy_development_catalog
import edge_train
import first_start
from firstboot_qa_gate import ALLOWED_LABS, load_qa_receipt, require_both_neos

ROOT = Path(__file__).resolve().parents[1]
CORE_PROFILES = tuple(f'{distribution}-{desktop}' for distribution in ('fedora', 'arch', 'nixos')
                      for desktop in ('kde', 'gnome', 'minimal'))
PROFILES = CORE_PROFILES + ('omarchy-hyprland',)
DEBIAN_PROFILES = tuple(f'debian-{desktop}' for desktop in ('kde', 'gnome', 'minimal'))
UBUNTU_PROFILES = tuple(f'ubuntu-{desktop}' for desktop in ('gnome', 'minimal'))
FILES = ('release.json', 'trust-root.ed25519.pub', 'catalog.json', 'catalog.json.sig',
         'delivery.json', 'image-build.json')
VM_CHECKS = ('boot', 'encryption', 'temporary_key_rejected', 'owner', 'sudo', 'second_boot',
             'desktop', 'shell', 'terminal', 'network', 'original_unchanged', 'package_trust')
PUBLIC_DER_PREFIX = bytes.fromhex('302a300506032b6570032100')
EXECUTION_FIELDS = ('engineVersion', 'engineDigest', 'engineArtifact',
                    'repairManifestDigest', 'repairManifestArtifact')
EMPTY_CHANNELS = ('stable', 'rc')
INSTALLER_RELEASE = 'https://github.com/aurora-silicon/aurora-installer/releases/tag/'
INSTALLER_RELEASE_TAG = re.compile(r'v([0-9]+\.[0-9]+\.[0-9]+)(?:-(?:alpha|rc)\.[1-9][0-9]*)?')
# Boards that boot only their own board Stage 2, never the combined one: the
# Neo and the M4 and later Macs (the installer's assemble-distribution-payload.py).
BOARD_STAGE2_REQUIRED = ('j700ap', 'j604ap', 'j623ap', 'j624ap', 'j713ap', 'j715ap', 'j773gap',
                         'j614sap', 'j614cap', 'j616sap', 'j616cap', 'j773sap', 'j575cap',
                         'j813ap', 'j873gap', 'j704ap', 'j815ap', 'j804ap', 'j833ctap',
                         'j714cap', 'j714sap', 'j716cap', 'j716sap', 'j775cap', 'j775dap', 'j873sap',
                         'k114cap', 'k114sap', 'k116cap', 'k116sap')


def verify(catalog, signature, public):
    with tempfile.TemporaryDirectory(prefix='aurora-native-signature-') as temporary:
        directory = Path(temporary)
        (directory/'key.der').write_bytes(PUBLIC_DER_PREFIX + public)
        (directory/'catalog').write_bytes(catalog)
        (directory/'signature').write_bytes(signature)
        subprocess.run(['openssl', 'pkeyutl', '-verify', '-pubin', '-keyform', 'DER',
                        '-inkey', str(directory/'key.der'), '-rawin', '-in', str(directory/'catalog'),
                        '-sigfile', str(directory/'signature')], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def fetch_metadata(url):
    with urllib.request.urlopen(url, timeout=45) as response:
        data = response.read(1048577)
    if len(data) > 1048576:
        raise ValueError('metadata artifact exceeds the size limit')
    return data


def read_stable_catalog(directory, profile, public, channel='stable'):
    path = directory/'channels'/channel/'catalog.signed.json'
    if path.is_symlink():
        raise ValueError(f'unsafe {channel} catalog envelope: {profile}')
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 1500000:
        raise ValueError(f'unsafe {channel} catalog envelope: {profile}')
    envelope_bytes = path.read_bytes()
    envelope = json.loads(envelope_bytes)
    if (not isinstance(envelope, dict) or set(envelope) != {'schema_version', 'catalog', 'signature'}
            or type(envelope['schema_version']) is not int or envelope['schema_version'] != 1):
        raise ValueError(f'invalid {channel} catalog envelope: {profile}')
    raw = base64.b64decode(envelope['catalog'], validate=True)
    signature = base64.b64decode(envelope['signature'], validate=True)
    verify(raw, signature, public)
    catalog = json.loads(raw)
    validate_catalog(catalog, channel)
    if not catalog['models']:
        return None
    if catalog.get('channel') != channel or any(
            model.get('installationProfile') != profile for model in catalog['models']):
        raise ValueError(f'{channel} catalog does not identify its channel and profile: {profile}')
    return raw, signature, envelope_bytes


def read_published_rc(source, profiles, public):
    """Each profile's published Beta (rc) catalog, or None where none is published.

    A published Beta is carried over byte for byte. Any sign of one that is
    not fully and consistently present (a raw catalog or signature without
    its envelope or differing from it, a promotion record naming a profile
    whose catalog is missing or different, a root fallback that differs from
    Fedora GNOME's) is refused rather than re-signed empty.
    """
    published = {}
    for profile in profiles:
        directory = source/'Profiles'/profile/'channels/rc'
        envelope = directory/'catalog.signed.json'
        raw_paths = [directory/'catalog.json', directory/'catalog.json.sig']
        present = [path for path in raw_paths if path.exists() or path.is_symlink()]
        if not envelope.exists() and not envelope.is_symlink():
            if present:
                raise ValueError(f'Beta catalog without its envelope: {profile}')
            published[profile] = None
            continue
        catalog = read_stable_catalog(source/'Profiles'/profile, profile, public, 'rc')
        if present:
            served = json.loads(envelope.read_bytes())
            raw = base64.b64decode(served['catalog'], validate=True)
            signature = base64.b64decode(served['signature'], validate=True)
            if (len(present) != 2 or any(path.is_symlink() or not path.is_file() for path in present)
                    or raw_paths[0].read_bytes() != raw or raw_paths[1].read_bytes() != signature):
                raise ValueError(f'Beta envelope and raw catalog differ: {profile}')
        published[profile] = catalog
    record_path = source/'rc-promotion.json'
    if record_path.exists() or record_path.is_symlink():
        if record_path.is_symlink() or not record_path.is_file() or record_path.stat().st_size > 1048576:
            raise ValueError('unsafe Beta promotion record')
        record = json.loads(record_path.read_bytes())
        named = record.get('profiles') if isinstance(record, dict) else None
        if record.get('channel') != 'rc' or not isinstance(named, dict) or not named:
            raise ValueError('invalid Beta promotion record')
        for profile, entry in named.items():
            catalog = published.get(profile)
            if (catalog is None or not isinstance(entry, dict)
                    or hashlib.sha256(catalog[0]).hexdigest() != entry.get('rc_catalog_sha256')):
                raise ValueError(f'the Beta promotion record names a catalog that is not published: {profile}')
    root = source/'channels/rc/catalog.signed.json'
    root_models = False
    if root.exists() or root.is_symlink():
        if root.is_symlink() or not root.is_file() or root.stat().st_size > 1500000:
            raise ValueError('unsafe Beta root fallback')
        served = json.loads(root.read_bytes())
        raw = base64.b64decode(served['catalog'], validate=True)
        verify(raw, base64.b64decode(served['signature'], validate=True), public)
        validate_catalog(json.loads(raw), 'rc')
        root_models = bool(json.loads(raw)['models'])
        if root_models and (published.get('fedora-gnome') is None
                            or published['fedora-gnome'][2] != root.read_bytes()):
            raise ValueError('the Beta root fallback differs from Fedora GNOME')
    if published.get('fedora-gnome') is not None and not root_models:
        raise ValueError('the Beta root fallback differs from Fedora GNOME')
    return published


def prepare_stable_baseline(source, profile, release_tag, public, sequence, issued):
    directory = source/'Profiles'/profile
    if directory.is_symlink():
        raise ValueError(f'unsafe Stable baseline catalog: {profile}')
    if not directory.exists():
        return None
    payload = directory/'catalog.json'
    detached = directory/'catalog.json.sig'
    if (payload.is_symlink() or detached.is_symlink()
            or not payload.is_file() or not detached.is_file()
            or payload.stat().st_size > 1048576 or detached.stat().st_size != 64):
        raise ValueError(f'unsafe Stable baseline catalog: {profile}')
    raw = payload.read_bytes()
    verify(raw, detached.read_bytes(), public)
    catalog = json.loads(raw)
    validate_catalog(catalog, 'testing')
    models = catalog['models']
    if (catalog.get('schemaVersion') != 5 or catalog.get('channel') != 'testing' or not models
            or catalog.get('installer', {}).get('downloadURL') != INSTALLER_RELEASE + release_tag
            or any(model.get('installationProfile') != profile or set(model) & set(EXECUTION_FIELDS)
                   for model in models)):
        raise ValueError(f'Stable baseline differs from the selected native installer release: {profile}')
    catalog.update(channel='stable', sequence=sequence, issuedAt=issued)
    return (json.dumps(catalog, indent=2) + '\n').encode(), hashlib.sha256(raw).hexdigest()


def prepare(source, output, signing_key, release_tag, source_revision, fetch=fetch_metadata, *,
            stable_source=None, stable_release_tag=None, stable_source_revision=None,
            qa_receipt=None, stable_qa=None):
    match = INSTALLER_RELEASE_TAG.fullmatch(release_tag)
    if match is None or output.exists() or not re.fullmatch(r'[0-9a-f]{40}', source_revision):
        raise ValueError('expected a source revision, new output and immutable installer tag')
    if any(value is not None for value in (stable_source, stable_release_tag, stable_source_revision)):
        if (stable_source is None
                or INSTALLER_RELEASE_TAG.fullmatch(stable_release_tag or '') is None
                or not re.fullmatch(r'[0-9a-f]{40}', stable_source_revision or '')):
            raise ValueError('Stable baseline requires a source directory, revision and immutable installer tag')
    if qa_receipt is not None and stable_source is not None and stable_qa is None:
        raise ValueError('Stable baseline requires --stable-qa when first-start verification is enabled')
    testing_qa_profiles = load_qa_receipt(qa_receipt)[0]['profiles'] if qa_receipt is not None else None
    stable_qa_profiles = load_qa_receipt(stable_qa)[0]['profiles'] if stable_qa is not None else None
    log_payloads = {}
    stable_neo = {}
    version = match.group(1)
    public = (ROOT/'keys/catalog.ed25519.pub').read_bytes()
    if len(public) != 32:
        raise ValueError('invalid pinned catalog root')
    key_der = subprocess.check_output(['openssl', 'pkey', '-in', str(signing_key),
                                       '-pubout', '-outform', 'DER'])
    if key_der != PUBLIC_DER_PREFIX + public:
        raise ValueError('catalog signing key differs from the pinned root')
    manifest = json.loads((ROOT/'keys/supported-models.json').read_text())
    allowed = set(manifest['supported'])
    legacy_models = set(json.loads((ROOT/'keys/supported-models-58.json').read_text())['supported'])
    expanded_models = set(json.loads((ROOT/'keys/supported-models-65.json').read_text())['supported'])
    if allowed not in (legacy_models, expanded_models):
        raise ValueError('published model manifest does not match a release cohort')
    profiles = CORE_PROFILES
    optional_profile = source/'Profiles/omarchy-hyprland'
    if allowed == expanded_models and (optional_profile.exists() or optional_profile.is_symlink()):
        profiles = PROFILES
    has_debian = any((source/'Profiles'/profile).exists() or (source/'Profiles'/profile).is_symlink()
                     for profile in DEBIAN_PROFILES)
    if has_debian:
        if allowed != expanded_models:
            raise ValueError('Debian profiles require the 65-model release cohort')
        profiles = profiles + DEBIAN_PROFILES
    has_ubuntu = any((source/'Profiles'/profile).exists() or (source/'Profiles'/profile).is_symlink()
                     for profile in UBUNTU_PROFILES)
    if has_ubuntu:
        if allowed != expanded_models:
            raise ValueError('Ubuntu profiles require the 65-model release cohort')
        profiles = profiles + UBUNTU_PROFILES
    profile_paths = list((source/'Profiles').iterdir())
    if ({path.name for path in profile_paths} != set(profiles)
            or any(path.is_symlink() or not path.is_dir() for path in profile_paths)):
        raise ValueError('profiles do not contain the complete published model cohort')
    testing_root = 'fedora-gnome'
    root_catalog = source/'catalog.json'
    if allowed == expanded_models and (root_catalog.exists() or root_catalog.is_symlink()):
        detached = source/'catalog.json.sig'
        if (root_catalog.is_symlink() or detached.is_symlink()
                or not root_catalog.is_file() or not detached.is_file()
                or root_catalog.stat().st_size > 1048576 or detached.stat().st_size != 64):
            raise ValueError('unsafe current Testing root catalog')
        raw = root_catalog.read_bytes()
        verify(raw, detached.read_bytes(), public)
        model_profiles = {model.get('installationProfile') for model in json.loads(raw)['models']}
        if len(model_profiles) != 1 or not model_profiles <= set(profiles):
            raise ValueError('the current Testing root must identify one adopted profile')
        testing_root, = model_profiles
    stage1_unqualified = set(manifest.get('stage1_unqualified', {})) & allowed
    now = int(time.time())
    issued = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    url = INSTALLER_RELEASE + release_tag
    prepared = {}
    edge_catalogs = {}
    stable_catalogs = {}
    receipt = {'schema': 1, 'source_revision': source_revision, 'source_catalog_schemas': [],
               'output_catalog_schema': 5, 'release_tag': release_tag, 'profiles': {}}
    stable_inputs = {}
    if stable_source is not None:
        receipt['stable_baseline'] = {'release_tag': stable_release_tag,
                                      'source_revision': stable_source_revision, 'profiles': stable_inputs}
    for profile in profiles:
        directory = source/'Profiles'/profile
        stable_catalogs[profile] = read_stable_catalog(directory, profile, public)
        if stable_source is not None:
            baseline = prepare_stable_baseline(stable_source, profile, stable_release_tag, public, now, issued)
            if baseline is not None:
                existing = stable_catalogs[profile]
                if existing is not None and json.loads(existing[0])['sequence'] >= now:
                    raise ValueError(f'Stable baseline sequence does not advance: {profile}')
                raw, source_digest = baseline
                if stable_qa_profiles is not None:
                    stable_catalog = json.loads(raw)
                    entry = stable_qa_profiles.get(profile)
                    if not isinstance(entry, dict):
                        raise ValueError(f'stable/{profile}: missing from first-boot QA receipt')
                    first_start.validate_first_start(
                        profile, entry, ALLOWED_LABS, stable_catalog, log_payloads=log_payloads)
                    if any(row.get('deviceIdentifier') == 'apple,j700' and row.get('status') != 'disabled'
                           for row in stable_catalog['models']):
                        stable_neo[profile] = (b'', stable_catalog)
                stable_catalogs[profile] = (raw, None, None)
                stable_inputs[profile] = {'source_catalog_sha256': source_digest,
                                          'catalog_sha256': hashlib.sha256(raw).hexdigest()}
        data = {}
        names = FILES + (('vm-result.json',) if profile == 'omarchy-hyprland' else ())
        for name in names:
            path = directory/name
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1048576:
                raise ValueError(f'unsafe or missing profile file: {profile}/{name}')
            data[name] = path.read_bytes()
        if profile == 'omarchy-hyprland':
            vm = json.loads(data['vm-result.json'])
            if not all(vm.get(check) is True for check in VM_CHECKS):
                raise ValueError('Omarchy release requires complete passing VM qualification')
        if data['trust-root.ed25519.pub'] != public or len(data['catalog.json.sig']) != 64:
            raise ValueError(f'{profile} has a different signing root')
        verify(data['catalog.json'], data['catalog.json.sig'], public)
        catalog = json.loads(data['catalog.json'])
        source_image = json.loads(data['image-build.json'])
        legacy_development = (source_image.get('head_branch') == 'main'
                              and source_image.get('path') == '.github/workflows/images.yml'
                              and source_image.get('conclusion') == 'success'
                              and legacy_development_catalog(catalog))
        validate_catalog(catalog, 'testing', legacy_development=legacy_development)
        models = catalog['models']
        if (catalog['schemaVersion'] not in (4, 5) or catalog['sequence'] >= now
                or len(models) != len(allowed)
                or {model['deviceIdentifier'] for model in models} != allowed
                or any(model['status'] != 'enabled' or model['installationProfile'] != profile
                       or model.get('repairManifestArtifact') is not None
                       or model.get('repairManifestDigest') is not None for model in models)):
            raise ValueError(f'{profile} is not a complete public profile')
        if catalog['schemaVersion'] == 5 and any(field in model for model in models
                                                 for field in EXECUTION_FIELDS):
            raise ValueError(f'{profile} is schema 5 but names an engine')
        if any(not all(key in model for key in ('metadataArtifact', 'metadataDigest',
                                               'payloadArtifact', 'payloadDigest')) for model in models):
            raise ValueError(f'{profile} is missing an authenticated delivery field')
        if catalog['schemaVersion'] not in receipt['source_catalog_schemas']:
            receipt['source_catalog_schemas'].append(catalog['schemaVersion'])
        metadata = {(model['metadataArtifact']['sourceURL'], model['metadataDigest'])
                    for model in models}
        if len(metadata) != 1:
            raise ValueError(f'{profile} does not share one metadata artifact')
        metadata_url, metadata_digest = next(iter(metadata))
        raw = fetch(metadata_url)
        if 'sha256:' + hashlib.sha256(raw).hexdigest() != metadata_digest:
            raise ValueError(f'{profile} metadata digest differs from the signed catalog')
        template = json.loads(raw)['os_list'][0]
        policy = template.get('aurora_stage1')
        boards = {model['deviceIdentifier'].removeprefix('apple,') + 'ap' for model in models}
        # A board whose iBoot is known to refuse the common Stage 1 is listed in
        # stage1_unqualified may be left out of the qualification (the installer
        # then stops before any disk change); a payload built before it was marked
        # may still qualify it. Every other board needs it.
        unqualified = {identifier.removeprefix('apple,') + 'ap' for identifier in stage1_unqualified}
        if (not isinstance(policy, dict) or set(policy) != {'kind', 'qualified_machines'}
                or policy['kind'] != 'common-raw-v1'
                or not boards - unqualified <= set(policy['qualified_machines']) <= boards
                or any(not versions for versions in policy['qualified_machines'].values())):
            raise ValueError(f'{profile} lacks native Stage 1 policy for a supported board')
        # Every supported board must be admitted by the shared template. The
        # MacBook Neo and the M4 and later Macs boot only their own board Stage 2.
        admitted = template.get('allowed_device_classes')
        excluded = set(template.get('excluded_device_classes') or [])
        stage2 = template.get('aurora_stage2') or {}
        members = (stage2.get('board_members') or {}) if stage2.get('kind') == 'board-file-v1' else {}
        if (boards & excluded or (admitted is not None and not boards <= set(admitted))
                or any(board in boards and not members.get(board) for board in BOARD_STAGE2_REQUIRED)):
            raise ValueError(f'{profile} metadata does not admit every supported board')
        edge_path = directory/'channels/edge-alpha/catalog.signed.json'
        if edge_path.exists() or edge_path.is_symlink():
            if edge_path.is_symlink() or edge_path.stat().st_size > 1500000:
                raise ValueError('unsafe Edge catalog envelope')
            envelope = json.loads(edge_path.read_text())
            if (set(envelope) != {'schema_version', 'catalog', 'signature'}
                    or type(envelope['schema_version']) is not int or envelope['schema_version'] != 1):
                raise ValueError('invalid Edge catalog envelope')
            edge_raw = base64.b64decode(envelope['catalog'], validate=True)
            edge_signature = base64.b64decode(envelope['signature'], validate=True)
            verify(edge_raw, edge_signature, public)
            edge_catalog = json.loads(edge_raw)
            if edge_catalog.get('channel') != 'edge' or edge_catalog.get('schemaVersion') != 5:
                raise ValueError('legacy/testing data cannot occupy the Edge endpoint')
            validate_catalog(edge_catalog, 'edge')
            report = None
            if edge_catalog['models']:
                report_path = edge_path.parent/'edge-qualification.json'
                if report_path.is_symlink() or not report_path.is_file() or report_path.stat().st_size > 1048576:
                    raise ValueError('Edge has no bounded qualification evidence')
                report = report_path.read_bytes()
                proof = edge_catalog['edgeQualification']
                if ('sha256:' + hashlib.sha256(report).hexdigest() != proof['evidenceDigest']
                        or json.loads(report) != {k: v for k, v in proof.items() if k != 'evidenceDigest'}):
                    raise ValueError('Edge qualification differs')
                if any(model['payloadDigest'] == proof['payloadDigest'] for model in models):
                    raise ValueError('an existing testing payload cannot be relabelled as Edge')
            records = {}
            # A train delivery also carries its image proof and install policy.
            devices = sorted(path.name for path in edge_path.parent.glob('edge-device-*.json'))
            for name in FILES + ('vm-result.json', 'edge-image-proof.json', f'installer-data-{profile}.json',
                                 *devices):
                path = edge_path.parent/name
                if path.exists() or path.is_symlink():
                    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1048576:
                        raise ValueError('unsafe Edge delivery record: '+name)
                    records[name] = path.read_bytes()
            if (records.get('catalog.json', edge_raw) != edge_raw
                    or records.get('catalog.json.sig', edge_signature) != edge_signature
                    or records.get('trust-root.ed25519.pub', public) != public):
                raise ValueError('Edge envelope and delivery records differ')
            # Every Mac the catalog proves keeps its exact detached record (installer#176).
            if edge_catalog['models'] and 'devices' in edge_catalog['edgeQualification']:
                edge_train.verify_devices(edge_catalog, records)
            edge_catalogs[profile] = (edge_raw, edge_signature, report, records)
        previous = hashlib.sha256(data['catalog.json']).hexdigest()
        catalog['schemaVersion'] = 5
        catalog['channel'] = 'testing'
        catalog['sequence'] = now
        catalog['issuedAt'] = issued
        catalog['installer'] = {'minimumVersion': version, 'latestVersion': version,
                                'downloadURL': url}
        for model in models:
            for field in EXECUTION_FIELDS:
                model.pop(field, None)
        if testing_qa_profiles is not None:
            entry = testing_qa_profiles.get(profile)
            if not isinstance(entry, dict):
                raise ValueError(f'testing/{profile}: missing from first-boot QA receipt')
            first_start.validate_first_start(
                profile, entry, ALLOWED_LABS, catalog, log_payloads=log_payloads)
        data['catalog.json'] = (json.dumps(catalog, indent=2) + '\n').encode()
        data['release.json'] = channel_descriptor(data['release.json'])
        prepared[profile] = data
        receipt['profiles'][profile] = {
            'previous_catalog_sha256': previous,
            'catalog_sha256': hashlib.sha256(data['catalog.json']).hexdigest(),
            'metadata_sha256': hashlib.sha256(raw).hexdigest(), 'models': len(models)}
    rc_catalogs = read_published_rc(source, profiles, public)
    if stable_neo and stable_qa is not None:
        require_both_neos(stable_qa, stable_neo)
    if stable_source is not None and 'fedora-gnome' not in stable_inputs:
        raise ValueError('the Stable baseline has no Fedora GNOME root fallback')

    def empty_catalog(channel):
        return (json.dumps({'schemaVersion': 5, 'sequence': now, 'issuedAt': issued,
                            'channel': channel, 'models': []}, indent=2) + '\n').encode()

    def write_stable_and_rc(directory, stable, rc):
        for channel in EMPTY_CHANNELS:
            target = directory/'channels'/channel
            target.mkdir(parents=True)
            published = stable if channel == 'stable' else rc
            if published is not None:
                raw, signature, envelope_bytes = published
            else:
                raw, signature, envelope_bytes = empty_catalog(channel), None, None
            (target/'catalog.json').write_bytes(raw)
            signature_path = target/'catalog.json.sig'
            if signature is None:
                subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(signing_key), '-rawin',
                                '-in', str(target/'catalog.json'), '-out', str(signature_path)], check=True)
                signature = signature_path.read_bytes()
                verify(raw, signature, public)
            else:
                signature_path.write_bytes(signature)
            if envelope_bytes is None:
                envelope_bytes = (json.dumps({
                    'schema_version': 1, 'catalog': base64.b64encode(raw).decode(),
                    'signature': base64.b64encode(signature).decode()}, separators=(',', ':')) + '\n').encode()
            (target/'catalog.signed.json').write_bytes(envelope_bytes)

    with tempfile.TemporaryDirectory(prefix='aurora-native-profiles-', dir=output.parent) as temporary:
        staged = Path(temporary)/'signed'
        staged.mkdir()
        for profile, data in prepared.items():
            directory = staged/'Profiles'/profile
            directory.mkdir(parents=True)
            for name, content in data.items():
                if name != 'catalog.json.sig':
                    (directory/name).write_bytes(content)
            subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(signing_key), '-rawin',
                            '-in', str(directory/'catalog.json'),
                            '-out', str(directory/'catalog.json.sig')], check=True)
            signature = (directory/'catalog.json.sig').read_bytes()
            verify(data['catalog.json'], signature, public)
            channel = directory/'channels/testing'
            channel.mkdir(parents=True)
            (channel/'catalog.signed.json').write_text(json.dumps({
                'schema_version': 1, 'catalog': base64.b64encode(data['catalog.json']).decode(),
                'signature': base64.b64encode(signature).decode()}, separators=(',', ':')) + '\n')
            legacy = directory/'channels/edge'
            legacy.mkdir(parents=True)
            (legacy/'catalog.signed.json').write_bytes((channel/'catalog.signed.json').read_bytes())
            write_stable_and_rc(directory, stable_catalogs[profile], rc_catalogs[profile])
            edge = directory/'channels/edge-alpha'
            edge.mkdir(parents=True)
            if profile in edge_catalogs:
                raw, signature, report, records = edge_catalogs[profile]
                for name, content in records.items():
                    (edge/name).write_bytes(content)
                if report is not None:
                    (edge/'edge-qualification.json').write_bytes(report)
                (edge/'catalog.json').write_bytes(raw)
                (edge/'catalog.json.sig').write_bytes(signature)
            else:
                raw = empty_catalog('edge')
                (edge/'catalog.json').write_bytes(raw)
                subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(signing_key), '-rawin',
                                '-in', str(edge/'catalog.json'), '-out', str(edge/'catalog.json.sig')], check=True)
                signature = (edge/'catalog.json.sig').read_bytes()
            verify(raw, signature, public)
            (edge/'catalog.signed.json').write_text(json.dumps({
                'schema_version': 1, 'catalog': base64.b64encode(raw).decode(),
                'signature': base64.b64encode(signature).decode()}, separators=(',', ':')) + '\n')
        write_stable_and_rc(staged, stable_catalogs['fedora-gnome'], rc_catalogs['fedora-gnome'])
        receipt_rc = source/'rc-promotion.json'
        if receipt_rc.exists() or receipt_rc.is_symlink():
            if receipt_rc.is_symlink() or not receipt_rc.is_file() or receipt_rc.stat().st_size > 1048576:
                raise ValueError('unsafe Beta promotion record')
            (staged/'rc-promotion.json').write_bytes(receipt_rc.read_bytes())
        for name in ('release.json', 'trust-root.ed25519.pub'):
            content = (source/name).read_bytes()
            (staged/name).write_bytes(channel_descriptor(content) if name == 'release.json' else content)
        for name in ('catalog.json', 'catalog.json.sig'):
            (staged/name).write_bytes((staged/'Profiles'/testing_root/name).read_bytes())
        for lane, profile in (('testing', testing_root), ('edge-alpha', 'fedora-gnome')):
            (staged/'channels'/lane).mkdir(parents=True)
            (staged/'channels'/lane/'catalog.signed.json').write_bytes(
                (staged/'Profiles'/profile/'channels'/lane/'catalog.signed.json').read_bytes())
        fedora_edge_proof = staged/'Profiles/fedora-gnome/channels/edge-alpha/edge-qualification.json'
        if fedora_edge_proof.is_file():
            (staged/'channels/edge-alpha/edge-qualification.json').write_bytes(fedora_edge_proof.read_bytes())
        for record in sorted(fedora_edge_proof.parent.glob('edge-device-*.json')):
            (staged/'channels/edge-alpha'/record.name).write_bytes(record.read_bytes())
        (staged/'channels/edge').mkdir(parents=True)
        (staged/'channels/edge/catalog.signed.json').write_bytes(
            (staged/'channels/testing/catalog.signed.json').read_bytes())
        # The adopted Edge train record stays with the Edge catalogs it names.
        train_record = source/'edge-train.json'
        if train_record.exists() or train_record.is_symlink():
            if train_record.is_symlink() or not train_record.is_file() or train_record.stat().st_size > 1048576:
                raise ValueError('unsafe Edge train record')
            (staged/'edge-train.json').write_bytes(train_record.read_bytes())
        (staged/'native-only-catalogs.json').write_text(json.dumps(receipt, indent=2) + '\n')
        staged.rename(output)
    print(f'Prepared {len(prepared)} signed native-only profiles; live feeds unchanged')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--signing-key', type=Path, required=True)
    parser.add_argument('--release-tag', required=True)
    parser.add_argument('--source-revision', required=True)
    parser.add_argument('--qa-receipt', type=Path, required=True)
    parser.add_argument('--stable-source', type=Path)
    parser.add_argument('--stable-release-tag')
    parser.add_argument('--stable-source-revision')
    parser.add_argument('--stable-qa', type=Path)
    arguments = parser.parse_args()
    prepare(arguments.source, arguments.output, arguments.signing_key,
            arguments.release_tag, arguments.source_revision, stable_source=arguments.stable_source,
            stable_release_tag=arguments.stable_release_tag,
            stable_source_revision=arguments.stable_source_revision,
            qa_receipt=arguments.qa_receipt, stable_qa=arguments.stable_qa)
