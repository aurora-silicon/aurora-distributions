#!/usr/bin/env python3
"""Collect the Nightly delivery set: the newest signed payload per profile.

For each profile in site/installer/profile-builds.json, find the newest
non-draft `payload-<profile>-<run>` release in its distribution repository.
Profiles whose newest run is newer than the adopted run form the delivery set
that `adopt-set.yml` verifies and adopts. An empty set means nothing new.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
REPOSITORIES = {
    'arch': 'aurora-silicon/alarm-aurora',
    'debian': 'aurora-silicon/debian-aurora',
    'fedora': 'aurora-silicon/fedora-aurora',
    'nixos': 'aurora-silicon/nixos-aurora',
    'omarchy': 'aurora-silicon/omarchy-aurora',
    'ubuntu': 'aurora-silicon/ubuntu-aurora',
}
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


def newest_payload(profile, releases):
    pattern = re.compile(r'^payload-' + re.escape(profile) + r'-([0-9]+)$')
    best = None
    for release in releases:
        match = pattern.fullmatch(release.get('tagName') or '')
        if match and not release.get('isDraft') and release['tagName'] not in EXCLUDED_PAYLOADS:
            run = int(match[1])
            if best is None or run > best[0]:
                best = (run, release['tagName'])
    return best


def collect(adopted, releases_by_repository):
    deliveries = []
    for profile in sorted(adopted):
        repo = repository(profile)
        found = newest_payload(profile, releases_by_repository.get(repo, []))
        if found and found[0] > adopted[profile]:
            deliveries.append({'repository': repo, 'tag': found[1]})
    return deliveries


def releases(repo):
    out = subprocess.check_output(
        ['gh', 'release', 'list', '--repo', repo, '--limit', '100',
         '--json', 'tagName,isDraft'], text=True)
    return json.loads(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile-builds', type=Path,
                        default=ROOT / 'site/installer/profile-builds.json')
    args = parser.parse_args(argv)
    adopted = adopted_runs(json.loads(args.profile_builds.read_text()))
    repos = sorted({repository(profile) for profile in adopted})
    print(json.dumps(collect(adopted, {repo: releases(repo) for repo in repos})))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
