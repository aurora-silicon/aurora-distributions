import base64
import hashlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import check_stage1 as check


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def fixture(version='1.0.0b21', secure=None, mismatch=False, raw_tail=b'', boot_tail=b''):
    stream = io.BytesIO()
    raw = check.MARKER + version.encode() + b'\0' + raw_tail
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('esp/aurora/stage1.bin', raw)
        archive.writestr('esp/aurora/stage1.macho', bytes(65536) + (b'x' if mismatch else b'') + raw + boot_tail)
        if secure:
            archive.writestr('esp/aurora/stage1-secure.macho', bytes(65536) + check.MARKER + secure.encode() + b'\0')
    return stream.getvalue()


def maintenance_releases():
    archive = {'name': 'aura-1.0.0b21-stage1.zip', 'size': check.B21_SIZE, 'state': 'uploaded',
               'digest': check.B21_DIGEST}
    return [dict(tag_name=tag, draft=False, assets=[archive.copy(), {'name': 'aura-stage2.zip'}])
            for tag in ('v1.0.0b21', 'v1.0.0b21.1')]


def stage2_release(tag):
    stem = 'aura-' + tag[1:]
    assets = [dict(name=stem + tail, state='uploaded', size=10, digest=digest(tail.encode()))
              for tail in ('-stage2-debug.zip', '-stage2.zip')]
    sums = ''.join(f"{a['digest'][7:]}  {a['name']}\n" for a in assets).encode()
    assets.append(dict(name='SHA256SUMS', state='uploaded', size=len(sums), digest=digest(sums)))
    return dict(tag_name=tag, draft=False, assets=assets)


def release_zip(version, comment=b''):
    stream = io.BytesIO()
    raw = check.MARKER + version.encode() + b'\0'
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.comment = comment
        archive.writestr('aura.bin', raw)
        archive.writestr('aura-boot.macho', bytes(65536) + raw)
    return stream.getvalue()


def device_tree(compatible, handoff=1, window=(0x4000, 0xffff0000), offset=1 << 40, on_sep=False):
    names, body = bytearray(), bytearray()

    def prop(name, value):
        at = len(names)
        names.extend(name.encode() + b'\0')
        body.extend(struct.pack('>3I', 3, len(value), at) + value + bytes(-len(value) % 4))

    def begin(name):
        body.extend(struct.pack('>I', 1) + name.encode() + bytes(4 - len(name) % 4))

    def address_window():
        if window:
            prop('apple,dma-range', struct.pack('>2Q', *window))
        if offset is not None:
            prop('apple,dma-offset', struct.pack('>Q', offset))

    begin('')
    prop('compatible', compatible.encode() + b'\0')
    begin('iommu')
    prop('phandle', struct.pack('>I', 7))
    if not on_sep:
        address_window()
    body.extend(struct.pack('>I', 2))
    begin('sep')
    prop('iommus', struct.pack('>2I', 7, 0))
    if handoff is not None:
        prop('aurora,sep-handoff-version', struct.pack('>I', handoff))
    if on_sep:
        address_window()
    body.extend(struct.pack('>3I', 2, 2, 9))
    size = 40 + len(body) + len(names)
    return struct.pack('>10I', 0xd00dfeed, size, 40, 40 + len(body), 0, 17, 16, 0, len(names), len(body)) + body + names


class SepWindowTests(unittest.TestCase):
    def payload(self, *trees, name='esp/m1n1/boot-j414s.bin'):
        stream = io.BytesIO(fixture('1.0.0b23'))
        with zipfile.ZipFile(stream, 'a') as archive:
            archive.writestr(name, b'aura\xd0\x0d\xfe\xed code' + b''.join(trees) + b'u-boot')
        return stream

    def test_a_mac_that_would_stop_before_linux_is_refused(self):
        good = device_tree('apple,t6020')
        for name in ('esp/m1n1/boot.bin', 'esp/m1n1/boot-j414s.bin', 'esp/m1n1/boot-ctxr-j414s.bin'):
            for chip in ('apple,t6020', 'apple,t6021', 'apple,t6022'):
                for bad in (dict(window=None), dict(offset=None), dict(window=(0, 0xffff0000)), dict(offset=0)):
                    with self.assertRaisesRegex(ValueError, 'would not start: ' + chip):
                        check.check_zip(self.payload(good, device_tree(chip, **bad), name=name), '1.0.0b23')

    def test_the_fix_no_handoff_and_other_macs_pass(self):
        check.check_zip(self.payload(
            device_tree('apple,t6020'), device_tree('apple,t6021', on_sep=True),
            device_tree('apple,t6022', handoff=None, window=None, offset=None),
            device_tree('apple,t6020', handoff=0, window=None, offset=None),
            device_tree('apple,t8103', window=None, offset=None)), '1.0.0b23')


class Stage1Tests(unittest.TestCase):
    def setUp(self):
        # Use the small fixture as the release, with independent member pins.
        raw = check.MARKER + b'1.0.0b21\0'
        self.enterContext(patch.object(check, 'B21_RAW_SHA256', hashlib.sha256(raw).hexdigest()))
        self.enterContext(patch.object(check, 'B21_BOOT_SHA256', hashlib.sha256(bytes(65536) + raw).hexdigest()))

    def test_b21_needs_the_published_pair_even_when_labels_and_embedding_match(self):
        for data, member in [(fixture(raw_tail=b'rebuilt'), 'stage1.bin'),
                             (fixture('1.0.0b21-g4dbe902b'), 'stage1.bin'),
                             (fixture(boot_tail=b'rebuilt'), 'stage1.macho')]:
            with self.subTest(member=member), self.assertRaisesRegex(ValueError, member + ' differs'):
                check.check_zip(io.BytesIO(data), '1.0.0b21')
        check.check_zip(io.BytesIO(fixture('1.0.0b22')), '1.0.0b22')

    @patch.object(check, 'B21_DIGEST', digest(b'original'))
    @patch.object(check, 'B21_SIZE', len(b'original'))
    def test_stage2_maintenance_keeps_the_enrolled_stage1_minimum(self):
        releases = maintenance_releases()
        self.assertEqual(check.current_release(releases), '1.0.0b21.1')
        with patch('urllib.request.urlopen', side_effect=[io.BytesIO(b'original') for _ in releases]) as fetch:
            floor = check.stage1_floor(releases[::-1])
        self.assertEqual(floor, '1.0.0b21')
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [
            'https://github.com/aurora-silicon/aura/releases/download/' + row['tag_name'] +
            '/aura-1.0.0b21-stage1.zip' for row in releases])
        check.check_zip(io.BytesIO(fixture(secure='1.0.0b21')), floor)
        for payload in [fixture('1.0.0b20'), fixture(secure='1.0.0b20'), fixture(mismatch=True)]:
            with self.assertRaises(ValueError):
                check.check_zip(io.BytesIO(payload), floor)

    @patch.object(check, 'B21_DIGEST', digest(b'original'))
    @patch.object(check, 'B21_SIZE', len(b'original'))
    def test_rejects_tampered_maintenance_bytes_despite_matching_release_metadata(self):
        for changed in (b'originaL', b'origina', b'original!'):
            replies = [io.BytesIO(b'original'), io.BytesIO(changed)]
            with patch('urllib.request.urlopen', side_effect=replies), self.assertRaisesRegex(
                    ValueError, r'digest mismatch on v1[.]0[.]0b21[.]1'):
                check.stage1_floor(maintenance_releases())

    @patch.object(check, 'B21_DIGEST', digest(b'original'))
    @patch.object(check, 'B21_SIZE', len(b'original'))
    def test_reuse_needs_both_published_assets_and_the_original_digest(self):
        def rejected(records):
            with patch('urllib.request.urlopen', side_effect=lambda *a, **kw: io.BytesIO(b'original')):
                with self.assertRaises(ValueError):
                    check.stage1_floor(records)

        releases = maintenance_releases()
        rejected(releases[1:])
        rejected([dict(releases[0], draft=True), releases[1]])
        for index in range(2):
            rejected(releases + [releases[index]])
            asset = releases[index]['assets'][0]
            for assets in ([], [asset, asset], [asset, {'name': 'other-stage1.zip'}],
                           [dict(asset, name='unrecognized-stage1.zip')],
                           [dict(asset, size=0)], [dict(asset, state='starter')], [dict(asset, digest=None)]):
                changed = maintenance_releases()
                changed[index]['assets'] = assets
                rejected(changed)
        for row in releases:
            row['assets'][0]['digest'] = digest(b'unrelated')
        rejected(releases)

    @patch.object(check, 'B21_DIGEST', digest(b'original'))
    @patch.object(check, 'B21_SIZE', len(b'original'))
    def test_stage2_only_release_uses_the_original_b21_archive(self):
        releases = maintenance_releases()
        # Public v1.0.0b21.1 release metadata, in arbitrary order.
        assets = [
            dict(name='SHA256SUMS', state='uploaded', size=208,
                 digest='sha256:227c096eb864a163414e3183f0f658c1b8e99e9a5f84cd2d987a5912cdb485db'),
            dict(name='aura-1.0.0b21-g500e5111-stage2.zip', state='uploaded', size=1365603,
                 digest='sha256:55d8cd9c551925c3c563fd50ca4d1b687e1f6aef8dcc4366b82dc5d2341d4484'),
            dict(name='aura-1.0.0b21-g500e5111-stage2-debug.zip', state='uploaded', size=4201477,
                 digest='sha256:9f69f0a61f0fded330e453ce5ab0880d7c9b0a8b36e481df4c9d948092eebaa8'),
        ]
        releases[1]['assets'] = assets
        with patch('urllib.request.urlopen', return_value=io.BytesIO(b'original')) as fetch:
            self.assertEqual(check.stage1_floor(releases[::-1]), '1.0.0b21')
        fetch.assert_called_once_with(
            'https://github.com/aurora-silicon/aura/releases/download/v1.0.0b21/aura-1.0.0b21-stage1.zip',
            timeout=30)
        with patch('urllib.request.urlopen', return_value=io.BytesIO(b'originaL')):
            with self.assertRaisesRegex(ValueError, 'digest mismatch on v1[.]0[.]0b21'):
                check.stage1_floor(releases)

        bad_assets = [assets[1:], assets + [assets[0]], assets + [{'name': 'rebuilt-stage1.zip'}],
                      assets + [{'name': 'other-stage1-debug.zip'}]]
        for change in [dict(state='starter'), dict(size=0), dict(digest=None), dict(name='other-stage2.zip')]:
            bad_assets.append([assets[0], dict(assets[1], **change), assets[2]])
        for changed in bad_assets:
            with self.subTest(assets=changed), patch('urllib.request.urlopen', return_value=io.BytesIO(b'original')):
                with self.assertRaises(ValueError):
                    check.stage1_floor([releases[0], dict(releases[1], assets=changed)])

    @patch.object(check, 'B21_DIGEST', digest(b'original'))
    @patch.object(check, 'B21_SIZE', len(b'original'))
    def test_stage2_only_maintenance_and_beta_do_not_change_the_floor(self):
        original = maintenance_releases()[0]
        releases = [original]
        for tag in ('v1.0.0b21.1', 'v1.0.0b21.2', 'v1.0.0b22', 'v1.0.0b21.3'):
            releases.insert(0, stage2_release(tag))
            with self.subTest(tag=tag), patch('urllib.request.urlopen', return_value=io.BytesIO(b'original')) as fetch:
                floor = check.stage1_floor(releases)
                self.assertEqual(floor, '1.0.0b21')
                self.assertEqual(fetch.call_count, 1)
                check.check_zip(io.BytesIO(fixture(secure=floor)), floor)
                with self.assertRaisesRegex(ValueError, 'stage1.bin differs'):
                    check.check_zip(io.BytesIO(fixture(raw_tail=b'other')), floor)
        bad = stage2_release('v1.0.0b21.3')
        bad['assets'][0]['digest'] = digest(b'wrong')
        with patch('urllib.request.urlopen', return_value=io.BytesIO(b'original')):
            with self.assertRaisesRegex(ValueError, 'checksums'):
                check.stage1_floor([original, bad])
        with self.assertRaises(ValueError):
            check.stage1_floor(releases[:-1])
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            check.stage1_floor(releases + [releases[0]])

    @patch.object(check, 'B21_DIGEST', digest(b'original'))
    @patch.object(check, 'B21_SIZE', len(b'original'))
    def test_incomplete_releases_cannot_be_skipped(self):
        original = maintenance_releases()[0]
        row = stage2_release('v1.0.0b21.3')
        assets = row['assets']
        wrong = dict(assets[0], digest=digest(b'other'))
        for bad in ([], assets[:-1], assets + [assets[0]], assets + [{'name': 'other-stage1.zip'}],
                    [assets[0], assets[0], assets[2]], [wrong, *assets[1:]],
                    [dict(assets[0], state='starter'), *assets[1:]],
                    [dict(assets[0], size=0), *assets[1:]],
                    [dict(assets[0], digest=None), *assets[1:]]):
            with self.subTest(assets=bad), patch('urllib.request.urlopen', return_value=io.BytesIO(b'original')):
                with self.assertRaises(ValueError):
                    check.stage1_floor([original, dict(row, assets=bad)])

    @patch.object(check, 'B21_DIGEST', digest(b'original'))
    @patch.object(check, 'B21_SIZE', len(b'original'))
    def test_new_stage1_then_repacked_or_older_bytes(self):
        releases = [maintenance_releases()[0], stage2_release('v1.0.0b22')]
        downloads = {'v1.0.0b21': b'original'}

        def add(tag, data):
            downloads[tag] = data
            asset = dict(name='aura-' + tag[1:] + '-stage1.zip', state='uploaded',
                         size=len(data), digest=digest(data))
            releases.insert(0, dict(tag_name=tag, draft=False, assets=[asset]))

        def download(url, timeout):
            return io.BytesIO(downloads[url.split('/')[-2]])

        with patch('urllib.request.urlopen', side_effect=download):
            add('v1.0.0b21.2', b'original')
            self.assertEqual(check.stage1_floor(releases), '1.0.0b21')
            add('v1.0.0b21.3', release_zip('1.0.0b21.3'))
            self.assertEqual(check.stage1_floor(releases), '1.0.0b21.3')
            add('v1.0.0b23', release_zip('1.0.0b21.3', comment=b'repacked'))
            add('v1.0.0b24', b'original')
            floor = check.stage1_floor(releases)
            self.assertEqual(floor, '1.0.0b21.3')
            with self.assertRaisesRegex(ValueError, 'predates'):
                check.check_zip(io.BytesIO(fixture()), floor)
            check.check_zip(io.BytesIO(fixture('1.0.0b21.3')), floor)
            add('v1.0.0b25', release_zip('1.0.0b25'))
            self.assertEqual(check.stage1_floor(releases), '1.0.0b25')
            downloads['v1.0.0b25'] = b'corrupt'
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                check.stage1_floor(releases)

    def test_includes_published_betas_but_ignores_drafts_and_nightlies(self):
        records = [{'tag_name': name, 'draft': name == 'v1.0.0b22', 'prerelease': True}
                   for name in ['v1.0.0b9', 'v1.0.0b21', 'v1.0.0b22', 'aurora-nightly-20261214']]
        self.assertEqual(check.current_release(records), '1.0.0b21')
        self.assertLess(check.version('1.0.0b21'), check.version('1.0.0b21.1'))
        self.assertLess(check.version('1.0.0rc1'), check.version('1.0.0'))
        with self.assertRaises(ValueError):
            check.current_release([])

    def test_rejects_stale_common_secure_mismatch_and_dirty(self):
        for data in [fixture('1.0.0b18-g16648d69'), fixture(secure='1.0.0b20'), fixture(mismatch=True),
                     fixture('1.0.0b21-dirty'), fixture('1.0.0b21\0##aura_ver##1.0.0b21')]:
            with self.assertRaises(ValueError):
                check.check_zip(io.BytesIO(data), '1.0.0b21')
        check.check_zip(io.BytesIO(fixture(secure='1.0.0b21')), '1.0.0b21')

    @patch.object(check, 'B21_DIGEST', digest(b'original'))
    @patch.object(check, 'B21_SIZE', len(b'original'))
    def test_multipart_checks_both_digests_and_only_fetches_once(self):
        data = fixture()
        parts = [data[:83], data[83:]]
        url = 'https://github.com/aurora-silicon/nixos-aurora/releases/download/payload-nixos-gnome-1/x.zip'
        artifact = {'sizeBytes': len(data), 'parts': [
            {'sizeBytes': len(part), 'sourceURL': url + f'.part{i:02d}', 'sha256': digest(part)}
            for i, part in enumerate(parts)]}
        row = {'status': 'enabled', 'installationProfile': 'nixos-gnome',
               'payloadDigest': digest(data), 'payloadArtifact': artifact}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'catalog.signed.json'
            payload = json.dumps({'models': [row, row]}).encode()
            path.write_text(json.dumps({'catalog': base64.b64encode(payload).decode()}))
            responses = [io.BytesIO(json.dumps(maintenance_releases()).encode()),
                         io.BytesIO(b'original'), io.BytesIO(b'original'), *map(io.BytesIO, parts)]
            with patch('urllib.request.urlopen', side_effect=responses) as fetch:
                check.verify([path, path])
                self.assertEqual(fetch.call_count, 5)
        with patch('urllib.request.urlopen', side_effect=list(map(io.BytesIO, parts))):
            with self.assertRaisesRegex(ValueError, 'payload length'):
                check.check_payload(artifact, digest(b'wrong'), '1.0.0b21')
        artifact['parts'][0]['sha256'] = digest(b'wrong')
        with patch('urllib.request.urlopen', return_value=io.BytesIO(parts[0])):
            with self.assertRaisesRegex(ValueError, 'payload part'):
                check.check_payload(artifact, digest(data), '1.0.0b21')

    @patch.object(check, 'B21_DIGEST', digest(b'original'))
    @patch.object(check, 'B21_SIZE', len(b'original'))
    def test_parallel_multipart_and_multi_payload_checks(self):
        data_a = fixture('1.0.0b22')
        data_b = fixture('1.0.0b22', raw_tail=b'second')
        rel_b22 = release_zip('1.0.0b22')
        releases = [
            *maintenance_releases(),
            {'tag_name': 'v1.0.0b22', 'draft': False, 'assets': [{
                'name': 'aura-1.0.0b22-stage1.zip', 'size': len(rel_b22), 'state': 'uploaded',
                'digest': digest(rel_b22),
            }]},
        ]
        base_a = 'https://github.com/aurora-silicon/nixos-aurora/releases/download/payload-nixos-kde-1/a.zip'
        base_b = 'https://github.com/aurora-silicon/fedora-aurora/releases/download/payload-fedora-kde-1/b.zip'
        parts_a = [data_a[:40], data_a[40:120], data_a[120:]]
        parts_b = [data_b[:60], data_b[60:]]
        urls = {
            **{f'{base_a}.part{i:02d}': part for i, part in enumerate(parts_a)},
            **{f'{base_b}.part{i:02d}': part for i, part in enumerate(parts_b)},
        }
        art_a = {'sizeBytes': len(data_a), 'parts': [
            {'sizeBytes': len(p), 'sourceURL': f'{base_a}.part{i:02d}', 'sha256': digest(p)}
            for i, p in enumerate(parts_a)]}
        art_b = {'sizeBytes': len(data_b), 'parts': [
            {'sizeBytes': len(p), 'sourceURL': f'{base_b}.part{i:02d}', 'sha256': digest(p)}
            for i, p in enumerate(parts_b)]}

        def fetch_url(req, timeout=None):
            url = req.full_url if hasattr(req, 'full_url') else req
            if url == check.RELEASES:
                return io.BytesIO(json.dumps(releases).encode())
            if url.endswith('aura-1.0.0b22-stage1.zip'):
                return io.BytesIO(rel_b22)
            if url.endswith('-stage1.zip'):
                return io.BytesIO(b'original')
            return io.BytesIO(urls[url])

        with patch('urllib.request.urlopen', side_effect=fetch_url):
            check.check_payload(art_a, digest(data_a), '1.0.0b22', part_workers=3)
            with self.assertRaisesRegex(ValueError, 'payload length'):
                check.check_payload(art_a, digest(b'wrong'), '1.0.0b22', part_workers=3)
            bad_size = dict(art_a, sizeBytes=len(data_a) + 1)
            with self.assertRaisesRegex(ValueError, 'payload length'):
                check.check_payload(bad_size, digest(data_a), '1.0.0b22', part_workers=3)
            bad_part = {'sizeBytes': len(data_a), 'parts': [
                dict(art_a['parts'][0], sha256=digest(b'bad')), *art_a['parts'][1:]]}
            with self.assertRaisesRegex(ValueError, 'payload part'):
                check.check_payload(bad_part, digest(data_a), '1.0.0b22', part_workers=3)

        with tempfile.TemporaryDirectory() as temp, \
                patch.object(check, 'B21_DIGEST', digest(b'original')), \
                patch.object(check, 'B21_SIZE', len(b'original')):
            row_a = {'status': 'enabled', 'installationProfile': 'nixos-kde',
                     'payloadDigest': digest(data_a), 'payloadArtifact': art_a}
            row_b = {'status': 'enabled', 'installationProfile': 'fedora-kde',
                     'payloadDigest': digest(data_b), 'payloadArtifact': art_b}
            path = Path(temp) / 'catalog.signed.json'
            payload = json.dumps({'models': [row_a, row_b]}).encode()
            path.write_text(json.dumps({'catalog': base64.b64encode(payload).decode()}))
            with patch('urllib.request.urlopen', side_effect=fetch_url):
                check.verify([path], max_workers=2)

    def test_disk_budget_allows_oversized_single_payload_and_bounds_concurrency(self):
        budget = check._DiskBudget(100)
        budget.acquire(250)  # Single payload larger than limit still runs without deadlock.
        budget.release(250)
        budget.acquire(60)
        budget.acquire(40)
        self.assertEqual((budget.active, budget.used), (2, 100))
        budget.release(40)
        budget.release(60)
        self.assertEqual((budget.active, budget.used), (0, 0))

    def test_all_adoptions_check_the_staged_site_before_commit(self):
        for name in ['adopt-delivery', 'adopt-set', 'adopt-edge-set']:
            workflow = (ROOT / '.github/workflows' / (name + '.yml')).read_text()
            step = workflow.index('python3 scripts/check_stage1.py')
            self.assertLess(workflow.index('git add site'), step)
            self.assertLess(step, workflow.index('git commit'))
