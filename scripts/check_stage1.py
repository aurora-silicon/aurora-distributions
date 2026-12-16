"""Check the Stage 1 versions in newly adopted, authenticated installer payloads."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.request
import zipfile

RELEASES = 'https://api.github.com/repos/aurora-silicon/aura/releases?per_page=100'
VERSION = re.compile(r'(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+)(?:\.(\d+))?)?')
MARKER = b'##aura_ver##'
B21_ARCHIVE = 'aura-1.0.0b21-stage1.zip'
B21_SIZE = 877962
B21_DIGEST = 'sha256:061176f2985d3253ee1c4bd580d99a23840e18553e18ed865667f37293b31930'
# aura.bin and aura-boot.macho in B21_ARCHIVE, as copied to the installer ESP.
B21_RAW_SHA256 = 'b10b4107eaca37b9c70f19d5a44bfd387c735b665aef5b9882fc8217b7dbef62'
B21_BOOT_SHA256 = 'd30e176158fc5c0ff8a4a4bd38a7585f70ca67a63224d24388e57e8680a5a95d'
ASSET = re.compile(r'https://github\.com/aurora-silicon/[a-z0-9-]+/releases/download/'
                   r'payload-[A-Za-z0-9._-]+/[A-Za-z0-9._+-]+')


def version(value):
    match = VERSION.fullmatch(value)
    if not match:
        raise ValueError('invalid Aura release version')
    major, minor, patch, phase, build, revision = match.groups()
    return (int(major), int(minor), int(patch), ('a', 'b', 'rc', None).index(phase), int(build or 0), int(revision or 0))


def current_release(releases):
    # /releases/latest excludes the published beta releases.
    tags = [row['tag_name'][1:] for row in releases if not row['draft']
            and row['tag_name'].startswith('v') and VERSION.fullmatch(row['tag_name'][1:])]
    return max(tags, key=version)


# https://github.com/aurora-silicon/aura/releases/tag/v1.0.0b21.1
# Only this published asset set identifies the Stage 2-only maintenance release.
B211_STAGE2_ONLY = {
    'aura-1.0.0b21-g500e5111-stage2.zip':
        (1365603, 'sha256:55d8cd9c551925c3c563fd50ca4d1b687e1f6aef8dcc4366b82dc5d2341d4484'),
    'aura-1.0.0b21-g500e5111-stage2-debug.zip':
        (4201477, 'sha256:9f69f0a61f0fded330e453ce5ab0880d7c9b0a8b36e481df4c9d948092eebaa8'),
    'SHA256SUMS':
        (208, 'sha256:227c096eb864a163414e3183f0f658c1b8e99e9a5f84cd2d987a5912cdb485db'),
}


# The published b21.2 and b22 releases contain no enrollment artifacts.
# Pin all three assets, including the checksum file, as for b21.1.
STAGE2_ONLY = {
    'v1.0.0b21.2': {
        'aura-1.0.0b21-gf05476d7-stage2-debug.zip':
            (4205261, 'sha256:b616b78500f0ee71258fedfa0af487ea2681cd3d069cfbfdfae23471f6a8c84a'),
        'aura-1.0.0b21-gf05476d7-stage2.zip':
            (1366272, 'sha256:09e74c8e02729460bae7a9c936049ad870a841026bd3647b74dbce6985d0fb61'),
        'SHA256SUMS':
            (208, 'sha256:74c69e50ac22b1f2cef7ef0595f1e1a262aa458196f495451dd00ff036f8180d'),
    },
    'v1.0.0b22': {
        'aura-1.0.0b22-stage2-debug.zip':
            (4254146, 'sha256:68689948e89c8d43a9ddbad27105381cffcc5a89828b1b0433d1fe5ba80ee0b1'),
        'aura-1.0.0b22-stage2.zip':
            (1353919, 'sha256:f061c9d336415c62f13a4a20bf683f6ec0e0f653ceda3dceaeff87fd7c06c83f'),
        'SHA256SUMS':
            (188, 'sha256:5f7e514c3c1daf97cc19750d6f5252f9b4497b7f295a7bb1b165f13e1e972e14'),
    },
}


def stage1_floor(releases):
    """Keep b21 enrollment for the published Stage 2 fix or an exact archive reuse."""
    latest = current_release(releases)
    # Walk back only past exact Stage 2 releases. A later maintenance
    # release on b21 can sort below b22 and still raise the Stage 1 floor.
    while 'v' + latest in STAGE2_ONLY:
        tag = 'v' + latest
        rows = [row for row in releases if not row['draft'] and row['tag_name'] == tag]
        if len(rows) != 1:
            raise ValueError(f'expected one published Aura release for {tag}')
        assets = rows[0].get('assets', [])
        expected = STAGE2_ONLY[tag]
        uploaded = {a.get('name'): (a.get('size'), a.get('digest')) for a in assets
                    if a.get('state') == 'uploaded'}
        if len(assets) != len(expected) or uploaded != expected:
            return latest
        releases = [row for row in releases if row['tag_name'] != tag]
        latest = current_release(releases)
        if version(latest) < version('1.0.0b21.1'):
            raise ValueError('missing b21.1 maintenance release')
    if latest != '1.0.0b21.1':
        return latest

    # Always verify the original download first. If b21.1 also carries a
    # Stage 1 archive, it must pass the same metadata and byte checks.
    for tag in ('v1.0.0b21', 'v1.0.0b21.1'):
        rows = [row for row in releases if not row['draft'] and row['tag_name'] == tag]
        if len(rows) != 1:
            raise ValueError(f'expected one published Aura release for {tag}')
        published = rows[0].get('assets', [])
        if tag == 'v1.0.0b21.1' and len(published) == len(B211_STAGE2_ONLY):
            uploaded = {a['name']: (a.get('size'), a.get('digest')) for a in published
                        if a.get('state') == 'uploaded'}
            if uploaded == B211_STAGE2_ONLY:
                continue
        assets = [a for a in published if a['name'].endswith('-stage1.zip')]
        if len(assets) != 1:
            raise ValueError(f'expected one Stage 1 archive on {tag}')
        asset = assets[0]
        if (asset['name'] != B21_ARCHIVE or asset.get('state') != 'uploaded'
                or asset.get('size') != B21_SIZE or asset.get('digest') != B21_DIGEST):
            raise ValueError(f'{tag} must retain the original b21 Stage 1 archive')
        url = f'https://github.com/aurora-silicon/aura/releases/download/{tag}/{B21_ARCHIVE}'
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read(B21_SIZE + 1)
        if len(data) != B21_SIZE or 'sha256:' + hashlib.sha256(data).hexdigest() != B21_DIGEST:
            raise ValueError(f'Stage 1 archive length or digest mismatch on {tag}')
    return '1.0.0b21'


def label(data):
    if data.count(MARKER) != 1:
        raise ValueError('missing or ambiguous Aura version')
    tag, end, _ = data.split(MARKER)[1].partition(b'\0')
    if not end:
        raise ValueError('unterminated Aura version')
    return re.sub(r'(?:-\d+)?-g[0-9a-f]{7,40}$', '', tag.decode('ascii'))


def check_zip(stream, floor):
    with zipfile.ZipFile(stream) as archive:
        names = archive.namelist()

        def read(name):
            if names.count(name) != 1 or archive.getinfo(name).file_size > 16 * 1024**2:
                raise ValueError(f'missing, duplicate or oversized {name}')
            return archive.read(name)

        raw = read('esp/aurora/stage1.bin')
        obj = read('esp/aurora/stage1.macho')
        if obj[0x10000:0x10000 + len(raw)] != raw or label(obj) != label(raw):
            raise ValueError('the enrolled boot object differs from the raw Stage 1')
        # The same sources built by another toolchain can carry the release
        # label and form a valid pair while differing from the release bytes.
        if floor == '1.0.0b21':
            if hashlib.sha256(raw).hexdigest() != B21_RAW_SHA256:
                raise ValueError('stage1.bin differs from the published b21 aura.bin')
            if hashlib.sha256(obj).hexdigest() != B21_BOOT_SHA256:
                raise ValueError('stage1.macho differs from the published b21 aura-boot.macho')
        images = {'common': raw}
        if 'esp/aurora/stage1-secure.macho' in names:
            images['secure'] = read('esp/aurora/stage1-secure.macho')
        for kind, image in images.items():
            actual = label(image)
            if version(actual) < version(floor):
                raise ValueError(f'{kind} Aura Stage 1 {actual} predates {floor}')


def check_payload(artifact, digest, floor):
    # Download once per payload, with at most one full ZIP on disk at a time.
    whole = hashlib.sha256()
    with tempfile.TemporaryFile() as stream:
        for part in artifact.get('parts', [dict(artifact, sha256=digest)]):
            url = part['sourceURL']
            if not ASSET.fullmatch(url):
                raise ValueError('expected an Aurora payload release asset')
            before = stream.tell()
            checksum = hashlib.sha256()
            with urllib.request.urlopen(url, timeout=120) as response:
                while block := response.read(1024**2):
                    if stream.tell() - before + len(block) > part['sizeBytes']:
                        raise ValueError('oversized payload part')
                    checksum.update(block)
                    whole.update(block)
                    stream.write(block)
            if stream.tell() - before != part['sizeBytes'] or 'sha256:' + checksum.hexdigest() != part['sha256']:
                raise ValueError('payload part length or digest mismatch')
        if stream.tell() != artifact['sizeBytes'] or 'sha256:' + whole.hexdigest() != digest:
            raise ValueError('payload length or digest mismatch')
        check_zip(stream, floor)


def verify(paths):
    seen = set()
    floor = None
    for path in paths:
        envelope = json.loads(path.read_bytes())
        catalog = json.loads(base64.b64decode(envelope['catalog'], validate=True))
        for row in catalog['models']:
            if row['status'] != 'enabled' or row['payloadDigest'] in seen:
                continue
            if floor is None:
                headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'aurora-stage1-check'}
                token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
                if token:
                    headers['Authorization'] = f'Bearer {token}'
                with urllib.request.urlopen(urllib.request.Request(RELEASES, headers=headers), timeout=30) as response:
                    floor = stage1_floor(json.load(response))
            print(f"Checking {row['installationProfile']} against Aura {floor}", flush=True)
            check_payload(row['payloadArtifact'], row['payloadDigest'], floor)
            seen.add(row['payloadDigest'])


if __name__ == '__main__':
    # The three adoption jobs have verified signatures and staged the site.
    changed = subprocess.check_output(['git', 'diff', '--cached', '--name-only', '-z',
                                       '--diff-filter=ACMRT', '--no-renames', '--', 'site/installer'])
    verify(Path(name) for name in changed.decode().split('\0') if name.endswith('/catalog.signed.json'))
