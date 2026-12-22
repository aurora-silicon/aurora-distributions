"""Check that newly adopted, authenticated installer payloads can start the Macs they are for."""
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request
import zipfile

from stage2_trees import check_sep_window

RELEASES = 'https://api.github.com/repos/aurora-silicon/aura/releases?per_page=100'
VERSION = re.compile(r'(\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+)(?:\.(\d+))?)?')
MARKER = b'##aura_ver##'
STAGE2 = re.compile(r'esp/m1n1/boot(?:-[a-z0-9-]+)?\.bin')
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


def published_versions(releases):
    # /releases/latest excludes the published beta releases.
    for row in releases:
        tag = row['tag_name']
        if not row['draft'] and tag.startswith('v') and VERSION.fullmatch(tag[1:]):
            yield row


def current_release(releases):
    return max((row['tag_name'][1:] for row in published_versions(releases)), key=version)


def verified_asset(asset):
    return (asset.get('state') == 'uploaded' and type(asset.get('size')) is int
            and asset['size'] > 0 and re.fullmatch(r'sha256:[0-9a-f]{64}', asset.get('digest') or '') is not None)


def check_stage2_only(tag, assets):
    """Distinguish a complete Stage 2 release from an empty or partial upload."""
    files = {a['name']: a for a in assets}
    zips = sorted(name for name in files if re.fullmatch(r'aura-[A-Za-z0-9._+-]+-stage2(?:-debug)?[.]zip', name))
    if (len(assets) != 3 or 'SHA256SUMS' not in files or len(zips) != 2
            or zips[0] != zips[1].removesuffix('.zip') + '-debug.zip'
            or not all(verified_asset(a) for a in assets)):
        raise ValueError(f'incomplete Stage 2 release on {tag}')

    # The release workflow has used both file orders. Reconstruct the two
    # checksum lines from GitHub's uploaded asset digests and check the list.
    sums = files['SHA256SUMS']
    for names in (zips, zips[::-1]):
        data = ''.join(f"{files[name]['digest'][7:]}  {name}\n" for name in names).encode()
        if len(data) == sums['size'] and 'sha256:' + hashlib.sha256(data).hexdigest() == sums['digest']:
            return
    raise ValueError(f'inconsistent Stage 2 checksums on {tag}')


def stage1_identity(tag, asset):
    """Compare enrollment bytes even when the archive was renamed or repacked."""
    name = asset['name']
    if (not re.fullmatch(r'aura-[A-Za-z0-9._+-]+-stage1[.]zip', name)
            or not verified_asset(asset) or asset['size'] > 16 * 1024**2):
        raise ValueError(f'invalid Stage 1 asset on {tag}')
    if tag == 'v1.0.0b21' or name == B21_ARCHIVE:
        if name != B21_ARCHIVE or asset['size'] != B21_SIZE or asset['digest'] != B21_DIGEST:
            raise ValueError(f'{tag} must retain the original b21 Stage 1 archive')
    url = f'https://github.com/aurora-silicon/aura/releases/download/{tag}/{name}'
    with urllib.request.urlopen(url, timeout=30) as response:
        data = response.read(asset['size'] + 1)
    if len(data) != asset['size'] or 'sha256:' + hashlib.sha256(data).hexdigest() != asset['digest']:
        raise ValueError(f'Stage 1 archive length or digest mismatch on {tag}')
    if asset['digest'] == B21_DIGEST:
        return B21_RAW_SHA256, B21_BOOT_SHA256

    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        raw = read_member(archive, 'aura.bin')
        boot = read_member(archive, 'aura-boot.macho')
        check_pair(raw, boot)
        return hashlib.sha256(raw).hexdigest(), hashlib.sha256(boot).hexdigest()


def stage1_floor(releases):
    """The newest version introducing a distinct Stage 1 since the pinned b21."""
    published = {}
    for row in published_versions(releases):
        tag = row['tag_name']
        number = version(tag[1:])
        if number < version('1.0.0b21'):
            continue
        if number in published:
            raise ValueError(f'duplicate Aura release for {tag}')
        published[number] = row
    if published.get(version('1.0.0b21'), {}).get('tag_name') != 'v1.0.0b21':
        raise ValueError('missing published Aura v1.0.0b21')

    # Use version order, even for maintenance tags published after a newer
    # beta. Reissuing any older pair must never undo a subsequent upgrade.
    seen = set()
    for _, row in sorted(published.items()):
        tag = row['tag_name']
        assets = row.get('assets', [])
        common = [a for a in assets if a['name'].endswith('-stage1.zip')]
        if not common and tag != 'v1.0.0b21':
            check_stage2_only(tag, assets)
            continue
        if len(common) != 1:
            raise ValueError(f'expected one Stage 1 archive on {tag}')
        identity = stage1_identity(tag, common[0])
        if identity not in seen:
            seen.add(identity)
            floor = tag[1:]
    return floor


def label(data):
    if data.count(MARKER) != 1:
        raise ValueError('missing or ambiguous Aura version')
    tag, end, _ = data.split(MARKER)[1].partition(b'\0')
    if not end:
        raise ValueError('unterminated Aura version')
    return re.sub(r'(?:-\d+)?-g[0-9a-f]{7,40}$', '', tag.decode('ascii'))


def read_member(archive, name):
    if archive.namelist().count(name) != 1 or archive.getinfo(name).file_size > 16 * 1024**2:
        raise ValueError(f'missing, duplicate or oversized {name}')
    return archive.read(name)


def check_pair(raw, obj):
    if obj[0x10000:0x10000 + len(raw)] != raw or label(obj) != label(raw):
        raise ValueError('the enrolled boot object differs from the raw Stage 1')


def check_zip(stream, floor):
    with zipfile.ZipFile(stream) as archive:
        raw = read_member(archive, 'esp/aurora/stage1.bin')
        obj = read_member(archive, 'esp/aurora/stage1.macho')
        check_pair(raw, obj)
        # The same sources built by another toolchain can carry the release
        # label and form a valid pair while differing from the release bytes.
        if floor == '1.0.0b21':
            if hashlib.sha256(raw).hexdigest() != B21_RAW_SHA256:
                raise ValueError('stage1.bin differs from the published b21 aura.bin')
            if hashlib.sha256(obj).hexdigest() != B21_BOOT_SHA256:
                raise ValueError('stage1.macho differs from the published b21 aura-boot.macho')
        images = {'common': raw}
        if 'esp/aurora/stage1-secure.macho' in archive.namelist():
            images['secure'] = read_member(archive, 'esp/aurora/stage1-secure.macho')
        for kind, image in images.items():
            actual = label(image)
            if version(actual) < version(floor):
                raise ValueError(f'{kind} Aura Stage 1 {actual} predates {floor}')
        for name in archive.namelist():
            if STAGE2.fullmatch(name):
                check_sep_window(read_member(archive, name))


PAYLOAD_WORKERS = 3
PART_WORKERS = 3
PARALLEL_PART_MIN_BYTES = 32 * 1024**2
DISK_RESERVE_BYTES = 4 * 1024**3


def _pwrite_all(fd, data, offset):
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.pwrite(fd, view[written:], offset + written)
        if count <= 0:
            raise OSError('short pwrite')
        written += count


def _download_part(fd, part, offset):
    url = part['sourceURL']
    expected_size = part['sizeBytes']
    checksum = hashlib.sha256()
    written = 0
    with urllib.request.urlopen(url, timeout=120) as response:
        while block := response.read(1024**2):
            if written + len(block) > expected_size:
                raise ValueError('oversized payload part')
            checksum.update(block)
            _pwrite_all(fd, block, offset + written)
            written += len(block)
    if written != expected_size or 'sha256:' + checksum.hexdigest() != part['sha256']:
        raise ValueError('payload part length or digest mismatch')


def check_payload(artifact, digest, floor, *, part_workers=None):
    parts = artifact.get('parts', [dict(artifact, sha256=digest)])
    for part in parts:
        if not ASSET.fullmatch(part['sourceURL']):
            raise ValueError('expected an Aurora payload release asset')
    if part_workers is None:
        part_workers = PART_WORKERS if len(parts) > 1 and artifact['sizeBytes'] >= PARALLEL_PART_MIN_BYTES else 1
    part_workers = max(1, min(part_workers, len(parts)))

    with tempfile.TemporaryFile() as stream:
        if part_workers == 1:
            whole = hashlib.sha256()
            for part in parts:
                before = stream.tell()
                checksum = hashlib.sha256()
                with urllib.request.urlopen(part['sourceURL'], timeout=120) as response:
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
        else:
            offsets = []
            cursor = 0
            for part in parts:
                offsets.append(cursor)
                cursor += part['sizeBytes']
            if cursor != artifact['sizeBytes']:
                raise ValueError('payload length or digest mismatch')
            stream.flush()
            fd = stream.fileno()
            with ThreadPoolExecutor(max_workers=part_workers) as pool:
                futures = [pool.submit(_download_part, fd, part, offset) for part, offset in zip(parts, offsets)]
                for future in as_completed(futures):
                    future.result()
            if os.fstat(fd).st_size != artifact['sizeBytes']:
                raise ValueError('payload length or digest mismatch')
            stream.seek(0)
            if 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                raise ValueError('payload length or digest mismatch')
            stream.seek(0)
        check_zip(stream, floor)


class _DiskBudget:
    """Bound concurrent payload temp files to available disk space (always allowing >=1)."""

    def __init__(self, limit_bytes):
        self.limit = max(0, limit_bytes)
        self.used = 0
        self.active = 0
        self.cond = threading.Condition()

    def acquire(self, size):
        with self.cond:
            while self.active > 0 and self.used + size > self.limit:
                self.cond.wait()
            self.used += size
            self.active += 1

    def release(self, size):
        with self.cond:
            self.used -= size
            self.active -= 1
            self.cond.notify_all()


def verify(paths, *, max_workers=PAYLOAD_WORKERS):
    seen = set()
    tasks = []
    for path in paths:
        envelope = json.loads(path.read_bytes())
        catalog = json.loads(base64.b64decode(envelope['catalog'], validate=True))
        for row in catalog['models']:
            if row['status'] != 'enabled' or row['payloadDigest'] in seen:
                continue
            seen.add(row['payloadDigest'])
            tasks.append((row['installationProfile'], row['payloadArtifact'], row['payloadDigest']))
    if not tasks:
        return
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'aurora-stage1-check'}
    token = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
    if token:
        headers['Authorization'] = f'Bearer {token}'
    with urllib.request.urlopen(urllib.request.Request(RELEASES, headers=headers), timeout=30) as response:
        floor = stage1_floor(json.load(response))

    workers = max(1, min(max_workers, len(tasks)))
    if workers == 1:
        for profile, artifact, payload_digest in tasks:
            print(f'Checking {profile} against Aura {floor}', flush=True)
            check_payload(artifact, payload_digest, floor)
        return

    # Schedule largest payloads first so tail stragglers (e.g. Omarchy) start immediately.
    tasks.sort(key=lambda item: item[1]['sizeBytes'], reverse=True)
    free_bytes = shutil.disk_usage(tempfile.gettempdir()).free
    budget = _DiskBudget(max(0, free_bytes - DISK_RESERVE_BYTES))
    print_lock = threading.Lock()

    def run_one(profile, artifact, payload_digest):
        size = artifact['sizeBytes']
        budget.acquire(size)
        try:
            with print_lock:
                print(f'Checking {profile} against Aura {floor}', flush=True)
            check_payload(artifact, payload_digest, floor)
        finally:
            budget.release(size)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run_one, *task) for task in tasks]
        for future in as_completed(futures):
            future.result()


if __name__ == '__main__':
    # The three adoption jobs have verified signatures and staged the site.
    changed = subprocess.check_output(['git', 'diff', '--cached', '--name-only', '-z',
                                       '--diff-filter=ACMRT', '--no-renames', '--', 'site/installer'])
    verify(Path(name) for name in changed.decode().split('\0') if name.endswith('/catalog.signed.json'))
