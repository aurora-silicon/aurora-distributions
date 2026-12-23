#!/usr/bin/env python3
"""Check the kernel provenance and 27.2 GPU coverage of live native images."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import cache
import hashlib
import json
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
from time import sleep
import urllib.error

from channel_policy import DIGEST, REVISION, validate_catalog
from gpu_profiles import board_map, layouts
import packaged_gpu

HERE = Path(__file__).resolve().parent
FEEDS = runpy.run_path(str(HERE / 'check-feeds.py'))
PROFILES = HERE.parent / 'site/installer/Profiles'
LIVE = FEEDS['SITE'] + '/aurora-distributions/installer/Profiles'
REPOS = {'nixos': 'nixos-aurora', 'fedora': 'fedora-aurora',
         'arch': 'alarm-aurora', 'debian': 'debian-aurora', 'ubuntu': 'ubuntu-aurora'}
DESKTOPS = {'ubuntu': ('gnome', 'minimal')}
DEFAULT_DESKTOPS = ('gnome', 'kde', 'minimal')
CHANNELS = {'testing': 'testing', 'edge': 'testing', 'edge-alpha': 'edge'}
MAX_LAG = timedelta(hours=48)
LINUX = 'https://github.com/aurora-silicon/linux'


# Keep the mainline baseline from silently shrinking if a driver is reorganized.
# New registrations are discovered from main without changing this floor.
KNOWN = set("""t6000 t6001 t6020 t6021 t6030 t6040 t6041 t6050 t8103 t8112
               t8122 t8132 t8140 t8142 t8152""".split())
ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, subprocess.SubprocessError)


class AuditError(ValueError):
    """Only constant diagnostics may be printed in the public report."""


def require(ok, message):
    if not ok:
        raise AuditError(message)


def revision(value):
    require(isinstance(value, str) and REVISION.fullmatch(value), 'invalid Linux revision')
    return value


@cache
def api(repo, path):
    return json.loads(subprocess.check_output(
        ['gh', 'api', f'repos/aurora-silicon/{repo}/{path}'],
        stderr=subprocess.DEVNULL, timeout=35))


def fetch(url, limit):
    """Retry only transient reads. Verify the returned bytes exactly once."""
    for delay in (1, 2):
        try:
            return FEEDS['fetch'](url, limit)
        except urllib.error.HTTPError as exc:
            if not 500 <= exc.code < 600:
                raise
            exc.close()
        except (urllib.error.URLError, TimeoutError, ConnectionResetError) as exc:
            # urlopen wraps connect errors, while response.read can raise directly.
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if not isinstance(reason, (TimeoutError, ConnectionResetError)):
                raise
        sleep(delay)
    return FEEDS['fetch'](url, limit)


def checked(data, digest):
    require(DIGEST.fullmatch(digest) and 'sha256:' + hashlib.sha256(data).hexdigest() == digest,
            'digest mismatch')
    return data


def edge_asset(name, limit):
    release = api('linux', 'releases/tags/aurora-edge')
    asset, = [a for a in release['assets'] if a['name'] == name]
    url = LINUX + '/releases/download/aurora-edge/' + name
    require(asset['browser_download_url'] == url, 'unexpected EDGE asset')
    return checked(fetch(url, limit), asset['digest'])


def fleet_edge():
    # The tag and the release creation timestamp can outlive many rolling builds.
    raw = edge_asset('source.commit', 128)
    return revision(raw.decode('ascii').strip())


@cache
def kernel(ref):
    obj = api('linux', 'commits/' + ref)
    sha = revision(obj['sha'])
    require(ref == 'main' or ref == sha, 'unexpected commit response')
    stamp = datetime.fromisoformat(obj['commit']['committer']['date'].replace('Z', '+00:00'))
    require(stamp.tzinfo is not None, 'commit without time zone')
    return sha, stamp


@cache
def raw(repo, sha, path):
    url = f'https://raw.githubusercontent.com/aurora-silicon/{repo}/{revision(sha)}/{path}'
    return fetch(url, 4 * 1024 * 1024)


@cache
def gpu(sha, stock_only=False):
    def read(name):
        if stock_only and not name.startswith('asahi/'):
            return ''
        try:
            return raw('linux', sha, 'drivers/gpu/drm/' + name).decode()
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            return ''
    result = layouts(read)
    require(result, 'no recognizable GPU layouts')
    return result


def envelope(data, key, lane):
    obj = json.loads(data)
    require(set(obj) == {'schema_version', 'catalog', 'signature'} and obj['schema_version'] == 1,
            'invalid signed envelope')
    body = base64.b64decode(obj['catalog'], validate=True)
    with tempfile.TemporaryDirectory() as directory:
        FEEDS['ed25519_verify'](key, body, base64.b64decode(obj['signature'], validate=True), directory)
    catalog = json.loads(body)
    require(catalog.get('channel') == lane, 'unexpected signed channel')
    validate_catalog(catalog, lane)
    return catalog


def delivery(profile, lane, catalog):
    models = [m for m in catalog['models'] if m['status'] == 'enabled']
    if not models:
        # Rows that are all disabled: the image is held back from every Mac.
        require(lane == 'edge' or catalog['models'], 'empty Testing channel')
        return None
    # All boards of a profile are served by one image. Reject a mixed delivery
    # rather than silently reporting the first board for the whole profile.
    for key in ('evidenceRevision', 'metadataDigest', 'payloadDigest'):
        require(len({m[key] for m in models}) == 1, 'mixed image identities')
    boards = set()
    for model in models:
        require(model['installationProfile'] == profile, 'unexpected profile')
        board = model['deviceIdentifier']
        require(re.fullmatch('apple,[a-z][0-9]+[a-z]*', board) and board not in boards,
                'bad or duplicate board')
        boards.add(board)
    model = models[0]
    evidence = re.fullmatch(r'image-build-([1-9][0-9]{0,18})', model['evidenceRevision'])
    require(evidence and DIGEST.fullmatch(model['payloadDigest']), 'invalid image identity')
    return int(evidence[1]), model, {b[6:] for b in boards}


@cache
def metadata(repo, profile, run, url, digest):
    prefix = f'https://github.com/aurora-silicon/{repo}/releases/download/payload-{profile}-{run}'
    require(re.fullmatch(re.escape(prefix) + r'[-.a-zA-Z0-9_]*/installer-data-' +
                         re.escape(profile) + r'\.json', url), 'unexpected installer metadata URL')
    doc = json.loads(checked(fetch(url, 1024 * 1024), digest))
    os_entry, = doc['os_list']
    require(os_entry['installation_profile'] == profile, 'wrong installer metadata')
    return os_entry['aurora_stage1']['qualified_machines']


@cache
def image_pin(repo, profile, run):
    # The signed Testing catalog binds the image run, not the tip of the
    # distribution repository. Resolve that exact workflow's kernel recipe.
    receipt = PROFILES / profile / 'image-build.json'
    image = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
    if image.get('id') != run:
        image = api(repo, 'actions/runs/' + str(run))
    require(image['id'] == run and image['conclusion'] == 'success' and image['head_branch'] == 'main'
            and image['head_repository']['full_name'] == 'aurora-silicon/' + repo
            and image['path'] == '.github/workflows/images.yml', 'unexpected image build')
    source = json.loads(raw(repo, image['head_sha'], 'sources.json'))['kernel-aurora']
    require(source['repository'] == LINUX, 'unexpected kernel source')
    return revision(source['commit'])


def assessment(boards, mapping, required, present, edge_time, time):
    lag = edge_time - time
    missing, unknown, upstream = [], [], []
    for board in sorted(boards):
        family = mapping.get(board)
        if family is None:
            unknown.append(board)
        elif family not in required:
            upstream.append(board)
        elif family not in present:
            missing.append(board)
    reasons = []
    if lag > MAX_LAG:
        reasons.append('kernel lags EDGE by more than 48 hours')
    if missing:
        reasons.append('missing merged 27.2 GPU profiles')
    if unknown:
        reasons.append('unknown 27.2 board mapping')
    return dict(lag_seconds=int(lag.total_seconds()), missing=missing, unknown=unknown,
                absent_on_main=upstream, failures=reasons)


def inspect(profile, path, baseline):
    lane = CHANNELS[path]
    key = (PROFILES / profile / 'trust-root.ed25519.pub').read_bytes()
    url = f'{LIVE}/{profile}/channels/{path}/catalog.signed.json'
    catalog = envelope(fetch(url, 8 * 1024 * 1024), key, lane)
    record = delivery(profile, lane, catalog)
    if not record:
        return dict(empty=True, failures=[])
    run, model, boards = record
    repo = REPOS[profile.split('-')[0]]
    if lane == 'edge':
        proof = catalog['edgeQualification']
        require(proof['imageRunID'] == run, 'wrong Edge image run')
        sha = revision(proof['linux']['revision'])
        origin = 'signed Edge qualification'
    else:
        sha = image_pin(repo, profile, run)
        origin = 'image build kernel pin'
    _, stamp = kernel(sha)
    machines = metadata(repo, profile, run, model['metadataArtifact']['sourceURL'], model['metadataDigest'])
    qualified = set()
    for board in boards:
        versions = machines[board + 'ap']
        require(isinstance(versions, list) and versions, 'invalid board firmware list')
        if '27.2' in versions:
            qualified.add(board)
    mapping, merged, edge_time = baseline
    result = assessment(qualified, mapping, merged, gpu(sha), edge_time, stamp)
    return dict(run=run, kernel=sha, provenance=origin, payload=model['payloadDigest'],
                boards=len(boards), offered_272=len(qualified), qualified=sorted(qualified), **result)


def audited_inputs():
    inputs = []
    for dist in REPOS:
        for desktop in DESKTOPS.get(dist, DEFAULT_DESKTOPS):
            profile = f'{dist}-{desktop}'
            for path in CHANNELS:
                if path == 'edge-alpha' and not (
                        PROFILES / profile / 'channels' / path / 'catalog.signed.json').is_file():
                    continue
                inputs.append((profile, path))
    return inputs


def audit():
    edge, time = kernel(fleet_edge())
    main, _ = kernel('main')
    mapping = board_map(raw('linux', main, 'arch/arm64/boot/dts/apple/Makefile').decode())
    merged = gpu(main)
    require(KNOWN <= merged, 'mainline GPU coverage dropped or source format changed')
    baseline = mapping, merged, time

    def check(item):
        profile, path = item
        try:
            data = inspect(profile, path, baseline)
        except ERRORS as exc:
            # Do not include response bodies or redirected URLs in public logs.
            reason = str(exc) if isinstance(exc, AuditError) else type(exc).__name__
            data = dict(failures=['could not verify image (' + reason + ')'])
        return dict(profile=profile, channel=path, **data)

    inputs = audited_inputs()
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(check, inputs))
    return dict(edge=edge, main=main, merged_gpu=sorted(merged), images=rows)


def report():
    try:
        data = audit()
    except ERRORS as exc:
        reason = str(exc) if isinstance(exc, AuditError) else type(exc).__name__
        return dict(ok=False, images=[], failures=[dict(image='baseline', reason=reason)])
    failures = [dict(image=row['profile'] + '/' + row['channel'],
                     reason=', '.join(row['failures'])) for row in data['images'] if row['failures']]
    return dict(ok=not failures, fleet_edge_sha=data['edge'], failures=failures, **data)


def package_source(sha):
    mapping = board_map(raw('linux', sha, 'arch/arm64/boot/dts/apple/Makefile').decode())
    return mapping, gpu(sha, stock_only=True)


def fleet_package(sha, boards):
    with tempfile.TemporaryDirectory() as work:
        directory = Path(work)
        for name in ('source.commit', 'kernel.release', 'SHA256SUMS'):
            (directory / name).write_bytes(edge_asset(name, 16384))
        require((directory / 'source.commit').read_text().strip() == sha, 'EDGE changed during audit')
        release = (directory / 'kernel.release').read_text().strip()
        packaged_gpu.validate_release(sha, release)
        for prefix, limit in [('dtbs', 32), ('modules', 256)]:
            name = f'{prefix}-{release}.tar.zst'
            (directory / name).write_bytes(edge_asset(name, limit * 1024**2))
        return packaged_gpu.inspect(directory, boards, package_source)


def package_report(result, directory):
    # The fleet kit and the distribution images may have different revisions.
    try:
        boards = {b for row in result['images'] if row['channel'] == 'testing'
                  for b in row.get('qualified', [])}
        require(boards, 'no verified Testing boards')
        if directory is None:
            evidence = fleet_package(result['edge'], boards)
        else:
            evidence = packaged_gpu.inspect(directory, boards, package_source)
        result['package'] = evidence
        if not evidence['unmatched']:
            return
        reason = 'source profiles without matching packaged GPU aliases'
    except ERRORS as exc:
        reason = 'could not verify kernel package (' + type(exc).__name__ + ')'
    result['ok'] = False
    result['failures'].append(dict(image='kernel package', reason=reason))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('payload-drift.json'))
    package = parser.add_mutually_exclusive_group()
    package.add_argument('--fleet-package', action='store_true', help='check rolling EDGE modules and DTBs')
    package.add_argument('--kernel-dist', type=Path, help='check a previously authenticated kernel dist directory')
    args = parser.parse_args()
    result = report()
    if (args.fleet_package or args.kernel_dist) and result['images']:
        package_report(result, args.kernel_dist)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    if not result['images']:
        print('FAIL baseline', result['failures'][0]['reason'])
        return 1
    print('Fleet EDGE', result['edge'], 'Linux main', result['main'])
    for row in result['images']:
        state = 'FAIL' if row['failures'] else 'EMPTY' if row.get('empty') else 'OK'
        print(state, row['profile'], row['channel'], row.get('kernel', '-'),
              str(round(row['lag_seconds'] / 3600, 1)) + 'h' if 'lag_seconds' in row else '-',
              ', '.join(row['failures']), ' '.join(row.get('missing', []) + row.get('unknown', [])))
    absent = sorted({b for row in result['images'] for b in row.get('absent_on_main', [])})
    if absent:
        print('Offered 27.2 but no recognized profile on main:', ' '.join(absent))
    if 'package' in result:
        kit = result['package']
        print('Kernel package', kit['revision'], 'profile and GPU alias coverage',
              kit['covered'], 'of', len(kit['boards']), 'unmatched profiles', *kit['unmatched'])
    elif args.fleet_package or args.kernel_dist:
        print('FAIL kernel package verification')
    return int(not result['ok'])


if __name__ == '__main__':
    raise SystemExit(main())
