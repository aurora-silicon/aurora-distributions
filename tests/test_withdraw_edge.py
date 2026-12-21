"""Edge withdrawal: a signed empty catalog replaces every copy that offers the profile."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('withdraw_edge', ROOT/'scripts/withdraw-edge.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
rc = module.rc

PROFILE = 'fedora-kde'
SEQUENCE = 1795229840
PLAIN = {'catalog.json', 'catalog.json.sig', 'catalog.signed.json'}


class WithdrawEdgeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.key = self.root/'key.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(self.key)], check=True)
        public = subprocess.check_output(['openssl', 'pkey', '-in', str(self.key), '-pubout', '-outform', 'DER'])[-32:]
        patcher = patch.object(rc, 'pinned_public', return_value=public)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.site = self.root/'installer'
        self.edge = self.site/'Profiles'/PROFILE/'channels/edge-alpha'
        self.other = self.site/'Profiles/fedora-minimal/channels/edge-alpha'
        self.fallback = self.site/'channels/edge-alpha'
        self.write(self.edge, self.catalog(PROFILE))
        self.write(self.other, self.catalog(None))
        self.write(self.fallback, self.catalog(PROFILE), plain=False)
        self.signed = self.root/'signed.json'

    def catalog(self, profile, sequence=SEQUENCE, **overrides):
        source = {'revision': 'a'*40, 'tree': 'b'*40, 'branch': 'aurora-edge'}
        catalog = {'schemaVersion': 5, 'sequence': sequence, 'issuedAt': '2026-11-21T00:00:00Z',
                   'channel': 'edge', 'models': []}
        if profile:
            digest = 'sha256:' + '2'*64
            catalog['models'] = [{'deviceIdentifier': 'apple,j700', 'status': 'enabled',
                                  'installationProfile': profile, 'payloadDigest': digest}]
            catalog['edgeQualification'] = {
                'schemaVersion': 1, 'releaseKind': 'alpha', 'status': 'passed', 'imageRunID': 7,
                'payloadDigest': digest, 'evidenceDigest': 'sha256:' + '3'*64,
                'linux': {'repository': 'aurora-silicon/linux', **source},
                'mesa': {'repository': 'aurora-silicon/mesa', **source}}
        catalog.update(overrides)
        return catalog

    def envelope(self, catalog, key=None):
        raw = (json.dumps(catalog, indent=2) + '\n').encode()
        plain, detached = self.root/'to-sign', self.root/'sig'
        plain.write_bytes(raw)
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(key or self.key), '-rawin',
                        '-in', str(plain), '-out', str(detached)], check=True)
        return raw, detached.read_bytes()

    def write(self, directory, catalog, plain=True):
        directory.mkdir(parents=True, exist_ok=True)
        raw, signature = self.envelope(catalog)
        (directory/'catalog.signed.json').write_bytes(rc.envelope_bytes(raw, signature))
        if plain:
            (directory/'catalog.json').write_bytes(raw)
            (directory/'catalog.json.sig').write_bytes(signature)
        if catalog['models']:
            (directory/'edge-qualification.json').write_text('{}')

    def tree(self):
        return {str(path.relative_to(self.site)): path.read_bytes()
                for path in self.site.rglob('*') if path.is_file()}

    def withdraw(self, now=1797900000):
        module.sign(self.site, PROFILE, self.key, self.signed, now=now)
        module.apply(self.site, PROFILE, self.signed)

    def served(self, directory):
        return json.loads(rc.read_envelope(directory/'catalog.signed.json', rc.pinned_public())[0])

    def refused(self, message, function, *arguments):
        before = self.tree()
        with self.assertRaisesRegex(ValueError, message):
            function(*arguments)
        self.assertEqual(self.tree(), before)

    def test_both_copies_become_the_same_signed_empty_catalog(self):
        other = (self.other/'catalog.signed.json').read_bytes()
        self.withdraw()
        for directory in (self.edge, self.fallback):
            self.assertEqual(self.served(directory), {
                'schemaVersion': 5, 'sequence': 1797900000, 'issuedAt': '2026-12-22T00:40:00Z',
                'channel': 'edge', 'models': []})
        self.assertEqual({path.name for path in self.edge.iterdir()}, PLAIN)
        self.assertEqual({path.name for path in self.fallback.iterdir()}, {'catalog.signed.json'})
        raw, signature = rc.read_envelope(self.edge/'catalog.signed.json', rc.pinned_public())
        self.assertEqual((self.edge/'catalog.json').read_bytes(), raw)
        self.assertEqual((self.edge/'catalog.json.sig').read_bytes(), signature)
        self.assertEqual((self.other/'catalog.signed.json').read_bytes(), other)

    def test_sequence_passes_the_higher_copy_even_with_an_old_clock(self):
        self.write(self.fallback, self.catalog(PROFILE, sequence=SEQUENCE + 5), plain=False)
        self.withdraw(now=1)
        self.assertEqual(self.served(self.edge)['sequence'], SEQUENCE + 6)
        self.assertEqual(self.served(self.fallback)['sequence'], SEQUENCE + 6)

    def test_a_fallback_serving_another_profile_is_left_alone(self):
        self.write(self.fallback, self.catalog('fedora-gnome'), plain=False)
        before = {path.name: path.read_bytes() for path in self.fallback.iterdir()}
        self.withdraw()
        self.assertEqual({path.name: path.read_bytes() for path in self.fallback.iterdir()}, before)

    def test_refuses_an_empty_profile_a_bad_name_and_an_adopted_train(self):
        for profile, message in (('fedora-minimal', 'already empty'), ('../fedora', 'invalid profile'),
                                 ('.*', 'invalid profile')):
            self.refused(message, module.sign, self.site, profile, self.key, self.signed)
        (self.site/'edge-train.json').write_text('{}')
        self.refused('Edge train', module.sign, self.site, PROFILE, self.key, self.signed)
        self.assertFalse(self.signed.exists())

    def test_refuses_another_signing_key(self):
        other = self.root/'other.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(other)], check=True)
        self.refused('pinned root', module.sign, self.site, PROFILE, other, self.signed)

    def test_apply_refuses_anything_but_a_newer_empty_edge_catalog(self):
        for catalog, message in (
                (self.catalog(PROFILE, sequence=SEQUENCE + 9), 'not an empty Edge catalog'),
                (self.catalog(None, sequence=SEQUENCE), 'does not advance'),
                (self.catalog(None, sequence=SEQUENCE + 9, channel='testing'), 'not an empty Edge catalog'),
                (self.catalog(None, sequence=SEQUENCE + 9, installer={}), 'not an empty Edge catalog')):
            with self.subTest(message=message):
                self.signed.write_bytes(rc.envelope_bytes(*self.envelope(catalog)))
                self.refused(message, module.apply, self.site, PROFILE, self.signed)

    def test_apply_refuses_a_forged_catalog_and_a_symlinked_entry(self):
        raw, _ = self.envelope(self.catalog(None, sequence=SEQUENCE + 9))
        self.signed.write_bytes(rc.envelope_bytes(raw, b'\0'*64))
        with self.assertRaises(subprocess.CalledProcessError):
            module.apply(self.site, PROFILE, self.signed)
        self.assertTrue(self.served(self.edge)['models'])
        self.signed.unlink()
        (self.edge/'link').symlink_to(self.key)
        with self.assertRaisesRegex(ValueError, 'unsafe entry'):
            module.sign(self.site, PROFILE, self.key, self.signed)


if __name__ == '__main__':
    unittest.main()
