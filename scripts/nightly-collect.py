#!/usr/bin/env python3
"""Collect the Nightly delivery sets: the newest tested payload per profile.

For each profile in site/installer/profile-builds.json, find the newest
non-draft `payload-<profile>-<run>` release in its distribution repository that
is newer than the adopted run and has a valid first-boot QA receipt in
qa/nightly. `adopt-set.yml` takes one receipt per run, so deliveries are grouped
by receipt. Payloads newer than that without a receipt are reported on stderr
and left alone. An empty list means there is nothing to adopt.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
REPOSITORIES = {
    'arch': 'aurora-silicon/alarm-aurora',
    'debian': 'aurora-silicon/debian-aurora',
    'fedora': 'aurora-silicon/fedora-aurora',
    'nixos': 'aurora-silicon/nixos-aurora',
    'omarchy': 'aurora-silicon/omarchy-aurora',
    'ubuntu': 'aurora-silicon/ubuntu-aurora',
}
sys.path.insert(0, str(ROOT / 'scripts'))
from firstboot_qa_gate import validate_adoption_qa  # noqa: E402

RUN_RE = re.compile(r'/actions/runs/([0-9]+)$')
# Payloads that must never be adopted, even when newer than the adopted run.
# omarchy-aurora images 50676678784 and 50677090612 were built before
# omarchy-aurora#102: their UKI exceeds the installer's 64 MiB ESP file limit.
# 50732012260 and 50796421007 carry linux-aurora 7.3.0.aurora1-84, whose
# linux#7095 leaves Hyprland frozen or black.
EXCLUDED_PAYLOADS = frozenset({
    'payload-omarchy-hyprland-50676678784',
    'payload-omarchy-hyprland-50677090612',
    'payload-omarchy-hyprland-50732012260',
    'payload-omarchy-hyprland-50796421007',
})


def repository(profile):
    return REPOSITORIES[profile.split('-', 1)[0]]


def adopted_runs(profile_builds):
    runs = {}
    for row in profile_builds['profiles']:
        match = RUN_RE.search(row.get('run', ''))
        runs[row['profile']] = int(match[1]) if match else 0
    return runs


def newer_payloads(profile, releases, adopted_run):
    """Tags of eligible payloads newer than the adopted run, newest first."""
    pattern = re.compile(r'^payload-' + re.escape(profile) + r'-([0-9]+)$')
    found = []
    for release in releases:
        match = pattern.fullmatch(release.get('tagName') or '')
        if (match and not release.get('isDraft') and int(match[1]) > adopted_run
                and release['tagName'] not in EXCLUDED_PAYLOADS):
            found.append((int(match[1]), release['tagName']))
    return [tag for _, tag in sorted(found, reverse=True)]


def find_receipt(item, receipts):
    """The first receipt that the adoption gate accepts for this delivery."""
    for receipt in receipts:
        try:
            validate_adoption_qa(receipt, [item])
        except ValueError:
            continue
        return receipt
    return None


def collect(adopted, releases_by_repository, receipts):
    """Return ([(receipt, deliveries)], tags that were passed over untested)."""
    groups, untested = {}, []
    for profile in sorted(adopted):
        repo = repository(profile)
        for tag in newer_payloads(profile, releases_by_repository.get(repo, []), adopted[profile]):
            item = {'repository': repo, 'tag': tag}
            receipt = find_receipt(item, receipts)
            if receipt is not None:
                groups.setdefault(receipt, []).append(item)
                break
            untested.append(tag)
    # Individual candidates can pass yet reuse a capture for different ZIPs
    # within their set. Never dispatch a partial or conflicting group.
    ready = []
    for receipt, items in sorted(groups.items()):
        try:
            validate_adoption_qa(receipt, items)
        except ValueError:
            untested.extend(item['tag'] for item in items)
        else:
            ready.append((receipt, items))
    return ready, untested


def releases(repo):
    out = subprocess.check_output(
        ['gh', 'release', 'list', '--repo', repo, '--limit', '100',
         '--json', 'tagName,isDraft'], text=True)
    return json.loads(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile-builds', type=Path,
                        default=ROOT / 'site/installer/profile-builds.json')
    parser.add_argument('--receipts', type=Path, default=ROOT / 'qa/nightly')
    args = parser.parse_args(argv)
    adopted = adopted_runs(json.loads(args.profile_builds.read_text()))
    repos = sorted({repository(profile) for profile in adopted})
    groups, untested = collect(adopted, {repo: releases(repo) for repo in repos},
                               sorted(args.receipts.glob('*.json')))
    for tag in untested:
        print(f'no valid first-boot QA receipt: {tag}', file=sys.stderr)
    print(json.dumps([{'receipt': str(receipt.resolve().relative_to(ROOT)), 'deliveries': deliveries}
                      for receipt, deliveries in groups]))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
