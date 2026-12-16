import base64
import hashlib
import io
import json
from pathlib import Path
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
        for version in ('1.0.0b21.2', '1.0.0b22', '1.0.0rc1', '1.0.0'):
            later = dict(releases[1], tag_name='v' + version)
            self.assertEqual(check.stage1_floor(releases + [later]), version)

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
                           [dict(asset, name='aura-1.0.0b21.1-stage1.zip')],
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
    def test_published_stage2_only_releases_keep_the_verified_pair(self):
        releases = maintenance_releases()
        for tag in ('v1.0.0b21.2', 'v1.0.0b22'):
            assets = [dict(name=name, state='uploaded', size=size, digest=sha)
                      for name, (size, sha) in check.STAGE2_ONLY[tag].items()]
            releases.insert(0, dict(tag_name=tag, draft=False, assets=assets[::-1]))
            with patch('urllib.request.urlopen', side_effect=[io.BytesIO(b'original') for _ in range(2)]) as fetch:
                floor = check.stage1_floor(releases)
            self.assertEqual(floor, '1.0.0b21')
            self.assertEqual(fetch.call_count, 2)
            check.check_zip(io.BytesIO(fixture(secure=floor)), floor)
            with self.assertRaisesRegex(ValueError, 'stage1.bin differs'):
                check.check_zip(io.BytesIO(fixture(raw_tail=b'other')), floor)

            # An unrelated or incomplete release must never inherit the exception.
            for bad in (assets[:-1], assets + [assets[0]], assets + [{'name': 'new-stage1.zip'}],
                        [assets[0], assets[0], assets[2]],
                        [dict(assets[0], state='starter'), *assets[1:]],
                        [dict(assets[0], size=0), *assets[1:]],
                        [dict(assets[0], digest=None), *assets[1:]]):
                with self.subTest(tag=tag, assets=bad):
                    changed = [dict(releases[0], assets=bad), *releases[1:]]
                    self.assertEqual(check.stage1_floor(changed), tag[1:])
            with self.assertRaises(ValueError):
                check.stage1_floor([releases[0], *releases])
        with self.assertRaises(ValueError):
            check.stage1_floor(releases[:2])
        # A new Stage 1 on the maintenance line can sort below the Stage 2 beta.
        for tag in ('v1.0.0b21.3', 'v1.0.0b23'):
            newer = dict(releases[0], tag_name=tag)
            self.assertEqual(check.stage1_floor([*releases, newer]), tag[1:])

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

    def test_all_adoptions_check_the_staged_site_before_commit(self):
        for name in ['adopt-delivery', 'adopt-set', 'adopt-edge-set']:
            workflow = (ROOT / '.github/workflows' / (name + '.yml')).read_text()
            step = workflow.index('python3 scripts/check_stage1.py')
            self.assertLess(workflow.index('git add site'), step)
            self.assertLess(step, workflow.index('git commit'))
