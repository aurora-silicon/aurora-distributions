#!/usr/bin/env python3
"""Validate a delivery set with its model cohort before the workflow commits."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from firstboot_qa_gate import neo_is_held, report_known_gaps, require_both_neos, validate_adoption_qa  # noqa: E402
MAX_DELIVERY_SET = 15
TAG_PROFILE_RE = re.compile(r'payload-(.+)-[0-9]+(?:-models(?:58|65)|-stage1b23|-edge-alpha\.[1-9][0-9]*)?')


def adopt_set(items, cohort, root=ROOT, run=subprocess.run, qa_receipt=None):
    if (cohort not in ('current', 'models58', 'models65') or not isinstance(items, list)
            or not 1 <= len(items) <= MAX_DELIVERY_SET
            or any(not isinstance(item, dict) or set(item) != {'repository', 'tag'}
                   or not isinstance(item['repository'], str) or not isinstance(item['tag'], str)
                   for item in items)):
        raise ValueError('invalid delivery set or model cohort')
    if len({(item['repository'], item['tag']) for item in items}) != len(items):
        raise ValueError('duplicate delivery in set')
    if cohort != 'models65':
        seen_profiles = set()
        for item in items:
            match = TAG_PROFILE_RE.fullmatch(item['tag'])
            if match:
                profile = match[1]
                if profile in seen_profiles:
                    raise ValueError('duplicate profile in set: ' + profile)
                seen_profiles.add(profile)
    testing_root_profile = None
    current = root / 'keys/supported-models.json'
    manifest_target = None
    if cohort == 'models65':
        required = {('aurora-silicon/' + repository, prefix + '-' + desktop)
                    for prefix, repository in [('fedora', 'fedora-aurora'), ('arch', 'alarm-aurora'),
                                               ('nixos', 'nixos-aurora')]
                    for desktop in ('kde', 'gnome', 'minimal')}
        actual = set()
        for item in items:
            core = re.fullmatch(r'payload-((?:fedora|arch|nixos)-(?:kde|gnome|minimal))-'
                                r'[1-9][0-9]*-models65', item['tag'])
            if core:
                actual.add((item['repository'], core[1]))
        if len(items) != len(required) or actual != required:
            raise ValueError('65-model adoption requires the complete nine-profile variant set')
        installer = root / 'site/installer'
        status = json.loads((installer / 'profile-builds.json').read_bytes())
        expected = {(item['repository'], item['tag']) for item in items}
        existing = {(repository, f"payload-{profile}-{row['run'].rsplit('/', 1)[-1]}-models65")
                    for repository, profile in required for row in status['profiles']
                    if row['profile'] == profile and row.get('delivery') == 'signed'
                    and row.get('run', '').startswith(f'https://github.com/{repository}/actions/runs/')}
        if existing != expected:
            raise ValueError('65-model variants must refresh the currently adopted image runs')
        root_models = json.loads((installer / 'catalog.json').read_bytes())['models']
        root_profiles = {model.get('installationProfile') for model in root_models}
        if len(root_profiles) != 1 or not root_profiles <= {profile for _, profile in required}:
            raise ValueError('the current Testing root must identify one adopted profile')
        testing_root_profile, = root_profiles
        manifest_target = root / 'keys/supported-models-65.json'
        before, after = json.loads(current.read_text()), json.loads(manifest_target.read_text())
        if (len(after['supported']) != 65 or len(set(after['supported'])) != 65
                or not set(before['supported']) <= set(after['supported'])
                or not set(before.get('stage1_caution', {})) <= set(after.get('stage1_caution', {}))):
            raise ValueError('65-model cohort drops an existing model or caution')
    if cohort == 'models58':
        if len(items) != 9 or any(not item['tag'].endswith('-models58') for item in items):
            raise ValueError('58-model adoption requires the complete nine-profile variant set')
        manifest_target = root / 'keys/supported-models-58.json'
        before, after = json.loads(current.read_text()), json.loads(manifest_target.read_text())
        if (len(after['supported']) != 58
                or len(set(after['supported'])) != 58
                or not set(before['supported']) <= set(after['supported'])
                or not set(before.get('stage1_caution', {})) <= set(after.get('stage1_caution', {}))):
            raise ValueError('58-model cohort drops an existing model or caution')
    site_dir = root / 'site'
    site_backup_temp = None
    site_backup = None
    restore_manifest = None
    try:
        if qa_receipt is not None:
            gaps = []
            validate_adoption_qa(qa_receipt, items, gaps)
            held = root / 'keys/held-models.json'
            if not all(neo_is_held(TAG_PROFILE_RE.fullmatch(item['tag'])[1], held) for item in items):
                require_both_neos(qa_receipt)
            report_known_gaps(gaps)
        backup = None
        if site_dir.is_dir():
            site_backup_temp = tempfile.TemporaryDirectory(prefix='aurora-adopt-set-backup-')
            backup = Path(site_backup_temp.name) / 'site'
            shutil.copytree(site_dir, backup, symlinks=True)
        if manifest_target is not None:
            restore_manifest = (current, current.read_bytes())
            shutil.copyfile(manifest_target, current)
        # Only deliveries can change the site. Never restore a partial backup.
        site_backup = backup
        for item in items:
            run(['python3', str(root / 'scripts/adopt-delivery.py'), '--repository', item['repository'],
                 '--tag', item['tag']], check=True)
        if testing_root_profile is not None:
            source = installer / 'Profiles' / testing_root_profile
            for name in ('catalog.json', 'catalog.json.sig', 'trust-root.ed25519.pub'):
                shutil.copyfile(source / name, installer / name)
            for channel in ('testing', 'edge'):
                target = installer / 'channels' / channel
                target.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / 'channels/testing/catalog.signed.json', target / 'catalog.signed.json')
        run(['bash', str(root / 'scripts/verify-catalogs')], check=True)
    except Exception:
        if site_backup is not None:
            if site_dir.exists():
                shutil.rmtree(site_dir)
            shutil.copytree(site_backup, site_dir, symlinks=True)
        if restore_manifest is not None:
            path, previous = restore_manifest
            path.write_bytes(previous)
        raise
    finally:
        if site_backup_temp is not None:
            site_backup_temp.cleanup()



if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deliveries', required=True)
    parser.add_argument('--model-cohort', choices=['current', 'models58', 'models65'], default='current')
    parser.add_argument('--qa-receipt', type=Path, required=True,
                        help='First-boot QA receipt covering all required chip families for the delivery set')
    args = parser.parse_args()
    adopt_set(json.loads(args.deliveries), args.model_cohort, qa_receipt=args.qa_receipt)
