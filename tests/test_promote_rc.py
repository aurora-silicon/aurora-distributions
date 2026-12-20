"""Beta (rc) promotion: an exact, authenticated Testing set, signed for rc only."""
import base64
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('promote_rc', ROOT/'scripts/promote-rc.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

PROFILES = ('fedora-gnome', 'arch-kde')
MODELS = ['apple,j274', 'apple,j616s']
REVISION = 'a'*40


class PromoteRCTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.key = self.root/'key.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(self.key)], check=True)
        self.public = subprocess.check_output(['openssl', 'pkey', '-in', str(self.key),
                                               '-pubout', '-outform', 'DER'])[-32:]
        patcher = patch.object(module, 'pinned_public', return_value=self.public)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.models = self.root/'supported-models.json'
        self.models.write_text(json.dumps({'supported': MODELS}))
        self.site = self.root/'site'
        for profile in PROFILES:
            self.write_profile(self.site, profile)

    def sign_bytes(self, raw):
        path = self.root/'to-sign'
        path.write_bytes(raw)
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(self.key), '-rawin', '-in', str(path),
                        '-out', str(self.root/'sig')], check=True)
        return (self.root/'sig').read_bytes()

    def envelope(self, raw, signature=None):
        signature = self.sign_bytes(raw) if signature is None else signature
        return module.envelope_bytes(raw, signature)

    def catalog_for(self, profile, **overrides):
        catalog = {'schemaVersion': 5, 'channel': 'testing', 'sequence': 1797700000,
                   'issuedAt': '2026-12-19T00:00:00Z',
                   'installer': {'minimumVersion': '0.1.0', 'latestVersion': '0.2.0',
                                 'downloadURL': module.INSTALLER_RELEASE + 'v0.2.0-alpha.2'},
                   'models': [{'deviceIdentifier': model, 'status': 'enabled', 'installationProfile': profile,
                               'metadataDigest': 'sha256:' + '1'*64, 'payloadDigest': 'sha256:' + '2'*64,
                               'metadataArtifact': {'sourceURL': 'https://example.invalid/meta'},
                               'payloadArtifact': {'sourceURL': 'https://example.invalid/payload.zip'}}
                              for model in MODELS]}
        catalog.update(overrides)
        return catalog

    def write_profile(self, site, profile, catalog=None, rc_sequence=1795230177):
        directory = site/'Profiles'/profile
        for lane in ('testing', 'rc', 'stable', 'edge-alpha'):
            (directory/'channels'/lane).mkdir(parents=True, exist_ok=True)
        raw = (json.dumps(catalog or self.catalog_for(profile), indent=2) + '\n').encode()
        signature = self.sign_bytes(raw)
        (directory/'catalog.json').write_bytes(raw)
        (directory/'catalog.json.sig').write_bytes(signature)
        (directory/'channels/testing/catalog.signed.json').write_bytes(self.envelope(raw, signature))
        for lane, channel in (('rc', 'rc'), ('stable', 'stable'), ('edge-alpha', 'edge')):
            empty = json.dumps({'schemaVersion': 5, 'sequence': rc_sequence, 'issuedAt': 'x',
                                'channel': channel, 'models': []}).encode()
            (directory/'channels'/lane/'catalog.signed.json').write_bytes(self.envelope(empty))

    def snapshot(self, site):
        return {path.relative_to(site): path.read_bytes() for path in site.rglob('*') if path.is_file()}

    def sign(self, output='signed', **arguments):
        source = self.root/'source'
        if not source.exists():
            shutil.copytree(self.site, source)
        module.sign(source, self.models, self.site, self.key, self.root/output, arguments.pop('label', 'beta.1'),
                    REVISION, now=1797800000, **arguments)
        return self.root/output

    def served(self, path):
        envelope = json.loads(path.read_text())
        raw = base64.b64decode(envelope['catalog'])
        module.verify(raw, base64.b64decode(envelope['signature']), self.public)
        return json.loads(raw)

    def test_beta_serves_the_exact_testing_set_signed_for_rc(self):
        before = self.snapshot(self.site)
        signed = self.sign(installer_release_tag='v0.2.0-beta.1')
        module.apply(signed, self.root/'source', self.models, self.site)
        after = self.snapshot(self.site)
        changed = {str(path) for path in after if before.get(path) != after[path]}
        self.assertEqual(changed, {f'Profiles/{p}/channels/rc/{n}' for p in PROFILES
                                   for n in ('catalog.json', 'catalog.json.sig', 'catalog.signed.json')}
                         | {f'channels/rc/{n}' for n in ('catalog.json', 'catalog.json.sig', 'catalog.signed.json')}
                         | {'rc-promotion.json'})
        for profile in PROFILES:
            testing = self.served(self.site/'Profiles'/profile/'channels/testing/catalog.signed.json')
            rc = self.served(self.site/'Profiles'/profile/'channels/rc/catalog.signed.json')
            self.assertEqual(rc['channel'], 'rc')
            self.assertEqual(rc['models'], testing['models'])
            self.assertEqual(rc['sequence'], 1797800000)
            self.assertEqual(rc['installer']['downloadURL'], module.INSTALLER_RELEASE + 'v0.2.0-beta.1')
            self.assertEqual(rc['installer']['minimumVersion'], testing['installer']['minimumVersion'])
        self.assertEqual((self.site/'channels/rc/catalog.signed.json').read_bytes(),
                         (self.site/'Profiles/fedora-gnome/channels/rc/catalog.signed.json').read_bytes())
        receipt = json.loads((self.site/'rc-promotion.json').read_text())
        self.assertEqual((receipt['label'], receipt['source_revision']), ('beta.1', REVISION))

    def test_sequence_advances_above_the_served_beta_floor(self):
        self.write_profile(self.site, 'arch-kde', rc_sequence=1797900000)
        signed = self.sign()
        rc = self.served(signed/'Profiles/arch-kde/channels/rc/catalog.signed.json')
        self.assertEqual(rc['sequence'], 1797900001)
        module.apply(signed, self.root/'source', self.models, self.site)
        with self.assertRaisesRegex(ValueError, 'does not advance'):
            module.apply(signed, self.root/'source', self.models, self.site)

    def test_incomplete_or_foreign_testing_sets_are_refused(self):
        cases = {
            'missing model': self.catalog_for('arch-kde', models=self.catalog_for('arch-kde')['models'][:1]),
            'edge catalog': self.catalog_for('arch-kde', channel='edge'),
            'unchannelled': {k: v for k, v in self.catalog_for('arch-kde').items() if k != 'channel'},
            'schema 4': self.catalog_for('arch-kde', schemaVersion=4),
        }
        for name, catalog in cases.items():
            with self.subTest(name):
                source = self.root/('source-' + name.replace(' ', '-'))
                shutil.copytree(self.site, source)
                self.write_profile(source, 'arch-kde', catalog)
                with self.assertRaises(ValueError):
                    module.sign(source, self.models, self.site, self.key, self.root/('out-' + source.name),
                                'beta.1', REVISION, now=1797800000)

    def test_apply_refuses_a_beta_catalog_that_is_not_the_testing_set(self):
        signed = self.sign()
        directory = signed/'Profiles/arch-kde/channels/rc'
        catalog = json.loads((directory/'catalog.json').read_text())
        catalog['models'][0]['payloadDigest'] = 'sha256:' + '3'*64
        raw = (json.dumps(catalog, indent=2) + '\n').encode()
        signature = self.sign_bytes(raw)
        (directory/'catalog.json').write_bytes(raw)
        (directory/'catalog.json.sig').write_bytes(signature)
        (directory/'catalog.signed.json').write_bytes(self.envelope(raw, signature))
        before = self.snapshot(self.site)
        with self.assertRaisesRegex(ValueError, 'not the selected Testing delivery set'):
            module.apply(signed, self.root/'source', self.models, self.site)
        self.assertEqual(self.snapshot(self.site), before)

    def test_apply_refuses_an_unauthenticated_beta_catalog(self):
        signed = self.sign()
        other = self.root/'other.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(other)], check=True)
        directory = signed/'Profiles/arch-kde/channels/rc'
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(other), '-rawin',
                        '-in', str(directory/'catalog.json'), '-out', str(directory/'catalog.json.sig')], check=True)
        raw = (directory/'catalog.json').read_bytes()
        (directory/'catalog.signed.json').write_bytes(
            module.envelope_bytes(raw, (directory/'catalog.json.sig').read_bytes()))
        with self.assertRaises(subprocess.CalledProcessError):
            module.apply(signed, self.root/'source', self.models, self.site)

    def test_sign_refuses_another_key_and_bad_inputs(self):
        other = self.root/'other.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(other)], check=True)
        shutil.copytree(self.site, self.root/'source')
        with self.assertRaisesRegex(ValueError, 'pinned root'):
            module.sign(self.root/'source', self.models, self.site, other, self.root/'o1', 'beta.1', REVISION)
        for label, revision, tag in (('edge.1', REVISION, None), ('beta.1', 'main', None),
                                     ('beta.1', REVISION, 'latest')):
            with self.subTest(label=label, revision=revision, tag=tag), self.assertRaises(ValueError):
                module.sign(self.root/'source', self.models, self.site, self.key, self.root/'o2', label,
                            revision, tag)

    def test_workflow_signs_without_write_access_and_adopts_without_the_key(self):
        workflow = yaml.safe_load((ROOT/'.github/workflows/promote-rc.yml').read_text())
        sign, adopt = workflow['jobs']['sign'], workflow['jobs']['adopt']
        self.assertEqual(workflow['permissions'], {})
        self.assertEqual(sign['environment'], 'catalog-signing')
        self.assertEqual(sign['permissions'], {'contents': 'read'})
        self.assertEqual(sign['if'], "github.ref == 'refs/heads/main'")
        self.assertNotIn('environment', adopt)
        self.assertNotIn('secrets.', json.dumps(adopt))
        self.assertEqual(adopt['concurrency']['group'], 'distribution-profile-adoption')
        self.assertIs(adopt['concurrency']['cancel-in-progress'], False)
        self.assertEqual(adopt['steps'][-1].get('if'), "steps.record.outputs.changed == 'true'")


if __name__ == '__main__':
    unittest.main()
