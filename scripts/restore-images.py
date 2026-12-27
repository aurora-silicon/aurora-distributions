#!/usr/bin/env python3
"""Offer the images again that main served at an earlier commit.

For new images that have to go. Every served Beta and Testing catalog of the
named profiles is replaced by the one at the same path in the earlier tree. Its
rows stay exactly as they were, Macs held back then included. Only its sequence
and date are new, because installers refuse a sequence below one they have seen.

`sign` runs in the catalog-signing environment and holds no write token.
`apply` runs without the key: it authenticates the catalogs against the pinned
root and accepts only that change. A new Beta offer to the MacBook Neo
updates the Neo pass and ZIP digest in rc-promotion.json. The promotion
sequence floors stay unchanged. Naming the current commit only signs the
served catalogs again, for a rehearsal.

Both operations check the original channel receipts for images offered again.
Pre-first-start public images recorded in `keys/legacy-rollback-images.json` may
be restored without a `first_start` receipt for the exact payload/metadata
digests and models they originally offered, while signature, sequence and
`keys/held-models.json` checks remain enforced. A rehearsal and a pure
withdrawal introduce no new offers.
"""

import argparse
import datetime
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
LEGACY_ROLLBACK = ROOT/'keys/legacy-rollback-images.json'
_spec = importlib.util.spec_from_file_location('withhold_models', ROOT/'scripts/withhold-models.py')
hold = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hold)
rc = hold.rc

SHA256_PREFIXED = re.compile(r'sha256:[0-9a-f]{64}')
COMMIT_RE = re.compile(r'[0-9a-f]{40}')
LEGACY_FIELDS = frozenset({'commit', 'payload_digest', 'metadata_digest', 'channels', 'offered_models', 'neo_pre_gate'})


def _unique_fields(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError(f'duplicate legacy rollback field: {key}')
        record[key] = value
    return record


def _reject_constant(token):
    raise ValueError(f'non-standard JSON constant in legacy rollback list: {token}')


def load_legacy_rollback(path):
    """Load and validate the tracked pre-first-start rollback allowlist."""
    if path is None:
        return {}
    raw = rc._bounded(path)
    try:
        data = json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f'invalid JSON in legacy rollback list {path}: {exc}') from exc
    if not isinstance(data, dict) or type(data.get('schema')) is not int or data['schema'] != 1:
        raise ValueError(f'legacy rollback list must have schema == 1: {path}')
    profiles = data.get('profiles')
    if not isinstance(profiles, dict):
        raise ValueError(f'legacy rollback list missing profiles map: {path}')
    validated = {}
    for profile, entries in profiles.items():
        if not isinstance(profile, str) or not profile.strip() or not isinstance(entries, list) or not entries:
            raise ValueError(f'{profile}: invalid legacy rollback entries')
        checked = []
        for idx, entry in enumerate(entries):
            label = f'{profile}[{idx}]'
            if not isinstance(entry, dict) or not set(entry) <= LEGACY_FIELDS:
                raise ValueError(f'{label}: unexpected fields in legacy rollback entry')
            commit = entry.get('commit')
            if not isinstance(commit, str) or COMMIT_RE.fullmatch(commit) is None:
                raise ValueError(f'{label}: invalid legacy rollback commit')
            payload_digest = entry.get('payload_digest')
            if not isinstance(payload_digest, str) or SHA256_PREFIXED.fullmatch(payload_digest) is None:
                raise ValueError(f'{label}: invalid legacy rollback payload_digest')
            metadata_digest = entry.get('metadata_digest')
            if metadata_digest is not None and (
                    not isinstance(metadata_digest, str) or SHA256_PREFIXED.fullmatch(metadata_digest) is None):
                raise ValueError(f'{label}: invalid legacy rollback metadata_digest')
            channels = entry.get('channels')
            if (not isinstance(channels, list) or not channels or len(set(channels)) != len(channels)
                    or not set(channels) <= {'testing', 'rc'}):
                raise ValueError(f'{label}: invalid legacy rollback channels')
            offered = entry.get('offered_models')
            if (not isinstance(offered, list) or not offered or len(set(offered)) != len(offered)
                    or any(not isinstance(m, str) or hold.MODEL.fullmatch(m) is None for m in offered)):
                raise ValueError(f'{label}: invalid legacy rollback offered_models')
            neo_pre_gate = entry.get('neo_pre_gate', False)
            if type(neo_pre_gate) is not bool:
                raise ValueError(f'{label}: neo_pre_gate must be a boolean')
            if neo_pre_gate and (hold.NEO not in offered or 'rc' not in channels):
                raise ValueError(f'{label}: neo_pre_gate requires rc channel and {hold.NEO} in offered_models')
            checked.append({
                'commit': commit,
                'payload_digest': payload_digest,
                'metadata_digest': metadata_digest,
                'channels': tuple(channels),
                'offered_models': frozenset(offered),
                'neo_pre_gate': neo_pre_gate,
            })
        validated[profile] = tuple(checked)
    return validated


def match_legacy(catalog, legacy_profiles, held_file):
    """Return the matching legacy rollback entry if this catalog is covered, else None."""
    rows = catalog.get('models')
    if not isinstance(rows, list) or not rows:
        return None
    profile = rows[0].get('installationProfile')
    if not isinstance(profile, str) or not profile.strip() or any(r.get('installationProfile') != profile for r in rows):
        return None
    channel = catalog.get('channel')
    payloads = {r.get('payloadDigest') for r in rows}
    if len(payloads) != 1:
        return None
    payload_digest = next(iter(payloads))
    has_meta = any('metadataDigest' in r or 'metadataArtifact' in r for r in rows)
    if has_meta:
        metas = {r.get('metadataDigest') for r in rows}
        if len(metas) != 1 or None in metas:
            return None
        metadata_digest = next(iter(metas))
    else:
        metadata_digest = None
    for entry in legacy_profiles.get(profile, ()):
        if (channel in entry['channels'] and payload_digest == entry['payload_digest']
                and metadata_digest == entry['metadata_digest']):
            enabled = {r['deviceIdentifier'] for r in rows if r.get('status') != 'disabled'}
            unrecorded = sorted(enabled - entry['offered_models'])
            if unrecorded:
                raise ValueError(
                    f'{profile}: legacy rollback cannot offer unrecorded models: ' + ', '.join(unrecorded)
                )
            hold.allowed(enabled, {'_': (catalog, [])}, held_file)
            return entry
    return None


def by_path(tree, profiles, public):
    """{path: (digest, catalog)} of the named profiles' served copies."""
    return {path.relative_to(tree): (digest, catalog)
            for digest, (catalog, paths) in hold.served(tree, public).items()
            if catalog['models'] and {row.get('installationProfile') for row in catalog['models']} <= set(profiles)
            for path in paths}


def plan(current, source, profiles, public, *, testing_qa=None, rc_qa=None,
         held_file=hold.HELD_LIST, legacy_file=LEGACY_ROLLBACK):
    """Return signed catalog targets and any required Neo promotion record update."""
    now, then = by_path(current, profiles, public), by_path(source, profiles, public)
    for profile in profiles:
        for name, copies in (('main', now), ('the earlier commit', then)):
            if Path('Profiles')/profile/'channels/rc/catalog.signed.json' not in copies:
                raise ValueError(f'{profile}: no Beta images at {name}')
    if set(now) != set(then):
        raise ValueError('main and the earlier commit serve these profiles at different paths')
    result, offers, neo = {}, {}, {}
    for path, (digest, catalog) in then.items():
        served = now[path][1]
        if served['channel'] != catalog['channel']:
            raise ValueError(f'{path}: another channel at the earlier commit')
        # Check each served path, including root and compatibility aliases.
        # Re-signing an unchanged model or withdrawing one needs no new row.
        changed = [row for row in catalog['models']
                   if row['status'] != 'disabled' and row not in served['models']]
        if changed:
            offers[digest] = catalog
            if catalog['channel'] == 'rc' and any(row['deviceIdentifier'] == hold.NEO for row in changed):
                neo[catalog['models'][0]['installationProfile']] = (b'', catalog)
        old, sequence, paths = result.get(digest, (catalog, 0, []))
        result[digest] = (old, max(sequence, served['sequence'], catalog['sequence']), paths + [path])
    legacy_matched = {}
    if offers:
        legacy_profiles = load_legacy_rollback(legacy_file)
        qa_offers = []
        for catalog in offers.values():
            channel = catalog['channel']
            receipt_given = (testing_qa is not None) if channel == 'testing' else (rc_qa is not None)
            if receipt_given:
                qa_offers.append(catalog)
                continue
            entry = match_legacy(catalog, legacy_profiles, held_file)
            if entry is not None:
                legacy_matched[(channel, catalog['models'][0]['installationProfile'])] = entry
            else:
                qa_offers.append(catalog)
        if qa_offers:
            hold.check_offer_qa(qa_offers, testing_qa, rc_qa)
    if neo:
        qa_neo = {profile: pair for profile, pair in neo.items()
                  if rc_qa is not None or not (legacy_matched.get(('rc', profile), {}).get('neo_pre_gate') is True)}
        if qa_neo:
            # The current Beta promotion record may refer to a different ZIP.
            hold.require_both_neos(rc_qa, qa_neo)
    update = hold.neo_record(current, (catalog for _, catalog in neo.values())) if neo else None
    return result, update


def sign(current, source, profiles, signing_key, output, now=None, *, testing_qa=None, rc_qa=None,
         held_file=hold.HELD_LIST, legacy_file=LEGACY_ROLLBACK):
    public = rc.pinned_public()
    key_der = subprocess.check_output(['openssl', 'pkey', '-in', str(signing_key), '-pubout', '-outform', 'DER'])
    if key_der != rc.PUBLIC_DER_PREFIX + public:
        raise ValueError('catalog signing key differs from the pinned root')
    now = int(time.time()) if now is None else now
    issued = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    signed = {}
    with tempfile.TemporaryDirectory(prefix='aurora-restore-') as temporary:
        plain, detached = Path(temporary)/'catalog', Path(temporary)/'signature'
        targets, _ = plan(current, source, profiles, public, testing_qa=testing_qa, rc_qa=rc_qa,
                          held_file=held_file, legacy_file=legacy_file)
        for digest, (catalog, served, _) in targets.items():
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


def apply(current, source, profiles, signed, *, testing_qa=None, rc_qa=None,
          held_file=hold.HELD_LIST, legacy_file=LEGACY_ROLLBACK):
    public = rc.pinned_public()
    targets, neo_update = plan(current, source, profiles, public, testing_qa=testing_qa, rc_qa=rc_qa,
                               held_file=held_file, legacy_file=legacy_file)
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
    if neo_update is not None:
        writes.append(neo_update)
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
        command.add_argument('--testing-qa', type=Path, help='first-start receipt for restored Testing images')
        command.add_argument('--rc-qa', type=Path, help='first-start and applicable Neo receipt for restored Beta images')
    commands.choices['sign'].add_argument('--signing-key', type=Path, required=True)
    commands.choices['sign'].add_argument('--output', type=Path, required=True)
    commands.choices['apply'].add_argument('--signed', type=Path, required=True)
    arguments = parser.parse_args()
    if not arguments.profiles:
        parser.error('name the profiles')
    if arguments.command == 'sign':
        sign(arguments.current, arguments.source, arguments.profiles, arguments.signing_key, arguments.output,
             testing_qa=arguments.testing_qa, rc_qa=arguments.rc_qa)
    else:
        apply(arguments.current, arguments.source, arguments.profiles, arguments.signed,
              testing_qa=arguments.testing_qa, rc_qa=arguments.rc_qa)
