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


def fixture(version='1.0.0b21', secure=None, mismatch=False):
    stream = io.BytesIO()
    raw = check.MARKER + version.encode() + b'\0'
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('esp/aurora/stage1.bin', raw)
        archive.writestr('esp/aurora/stage1.macho', bytes(65536) + (b'x' if mismatch else b'') + raw)
        if secure:
            archive.writestr('esp/aurora/stage1-secure.macho', bytes(65536) + check.MARKER + secure.encode() + b'\0')
    return stream.getvalue()


class Stage1Tests(unittest.TestCase):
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
        check.check_zip(io.BytesIO(fixture('1.0.0b21-g4dbe902b', '1.0.0b21')), '1.0.0b21')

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
            responses = [io.BytesIO(b'[{"draft":false,"tag_name":"v1.0.0b21"}]'), *map(io.BytesIO, parts)]
            with patch('urllib.request.urlopen', side_effect=responses) as fetch:
                check.verify([path, path])
                self.assertEqual(fetch.call_count, 3)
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
