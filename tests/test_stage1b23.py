import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from qa_fixtures import write_qa

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import channel_policy

ADOPT_SPEC = importlib.util.spec_from_file_location('adopt_delivery_b23', ROOT / 'scripts/adopt-delivery.py')
adopter = importlib.util.module_from_spec(ADOPT_SPEC)
ADOPT_SPEC.loader.exec_module(adopter)

SET_SPEC = importlib.util.spec_from_file_location('adopt_set_b23', ROOT / 'scripts/adopt-set.py')
adopt_set_mod = importlib.util.module_from_spec(SET_SPEC)
SET_SPEC.loader.exec_module(adopt_set_mod)


class Stage1B23DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'keys').mkdir()
        (self.root / 'site/installer').mkdir(parents=True)
        self.key = self.root / 'key.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(self.key)], check=True)
        self.public = subprocess.check_output(['openssl', 'pkey', '-in', str(self.key),
                                               '-pubout', '-outform', 'DER'])[-32:]
        (self.root / 'keys/catalog.ed25519.pub').write_bytes(self.public)
        self.manifest = json.loads((ROOT / 'keys/supported-models.json').read_text())
        (self.root / 'keys/supported-models.json').write_text(json.dumps(self.manifest))

    def _run_adopt(self, repository, profile, run_id=50205075115, suffix='-stage1b23',
                   release_id=None, provenance='verified', include_channel=False):
        (self.root / 'site/installer/profile-builds.json').write_text(
            json.dumps({'profiles': [{'profile': profile}]}))
        tag = f'payload-{profile}-{run_id}{suffix}'
        rel_id = release_id if release_id is not None else f'build-{run_id}{suffix}'
        catalog = {
            'schemaVersion': 5,
            'sequence': 9999999999,
            'models': [{
                'deviceIdentifier': model,
                'installationProfile': profile,
                'status': 'enabled', 'payloadDigest': 'sha256:' + 'a'*64,
                'evidenceRevision': f'image-build-{run_id}',
                'payloadArtifact': {
                    'fileName': f'{profile}-{rel_id}.zip',
                    'sourceURL': f'https://github.com/{repository}/releases/download/{tag}/{profile}-{rel_id}.zip',
                },
            } for model in self.manifest['supported']],
        }
        if include_channel or profile.startswith(('debian-', 'ubuntu-')):
            catalog['channel'] = 'testing'
        base = 'https://aurorasilicon.org/aurora-distributions/installer/Profiles/' + profile
        payloads = {
            'release.json': {
                'schema_version': 3,
                'trust_root_fingerprint': 'sha256:' + hashlib.sha256(self.public).hexdigest(),
                'channels': {c: {'catalog_url': base + '/channels/' + c + '/catalog.signed.json'}
                             for c in ['stable', 'rc', 'edge']},
            },
            'delivery.json': {
                'installation_profile': profile,
                'private_neo_inputs': False,
                'native_neo_reset_qa': False,
                'release_id': rel_id,
                'artifacts': {f'{profile}-{rel_id}.zip': {'bytes': 123, 'sha256': 'a' * 64}},
            },
            'image-build.json': {
                'id': run_id,
                'conclusion': 'success',
                'head_branch': 'main',
                'head_sha': 'b' * 40,
                'head_repository': {'full_name': repository},
                'path': '.github/workflows/images.yml',
            },
        }
        if repository == 'aurora-silicon/omarchy-aurora':
            payloads['vm-result.json'] = {check: True for check in adopter.VM_CHECKS}
        raw = json.dumps(catalog).encode()
        src = self.root / 'catalog.json'
        src.write_bytes(raw)
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(self.key), '-rawin',
                        '-in', str(src), '-out', str(self.root / 'catalog.sig')], check=True)
        data = {name: json.dumps(val).encode() for name, val in payloads.items()}
        data.update({
            'catalog.json': raw,
            'catalog.json.sig': (self.root / 'catalog.sig').read_bytes(),
            'trust-root.ed25519.pub': self.public,
        })

        def opener(url, timeout):
            return io.BytesIO(data[url.rsplit('/', 1)[1]])

        with patch.object(adopter, 'ROOT', self.root), \
             patch.object(adopter, 'verify_provenance', return_value=provenance), \
             patch.object(adopter.urllib.request, 'urlopen', side_effect=opener):
            receipt = write_qa(self.root, [dict(repository=repository, tag=tag)])
            adopter.adopt(repository, tag, self.root / 'site', channel='testing', qa_receipt=receipt)
        return catalog

    def test_stage1b23_adopts_across_all_distributions(self):
        cases = (
            ('aurora-silicon/alarm-aurora', 'arch-minimal'),
            ('aurora-silicon/omarchy-aurora', 'omarchy-hyprland'),
            ('aurora-silicon/debian-aurora', 'debian-minimal'),
            ('aurora-silicon/ubuntu-aurora', 'ubuntu-minimal'),
            ('aurora-silicon/fedora-aurora', 'fedora-gnome'),
            ('aurora-silicon/nixos-aurora', 'nixos-minimal'),
        )
        for repo, profile in cases:
            with self.subTest(profile=profile):
                cat = self._run_adopt(repo, profile)
                self.assertTrue((self.root / 'site/installer/Profiles' / profile / 'catalog.json').is_file())
                if not profile.startswith(('debian-', 'ubuntu-')):
                    self.assertTrue(channel_policy.legacy_development_catalog(cat))

    def test_stage1b23_requires_matching_release_id_and_hosted_provenance(self):
        with self.assertRaisesRegex(ValueError, 'stage1b23 delivery receipt identity'):
            self._run_adopt('aurora-silicon/alarm-aurora', 'arch-minimal', release_id='build-50205075115')
        with self.assertRaisesRegex(ValueError, 'hosted provenance'):
            self._run_adopt('aurora-silicon/alarm-aurora', 'arch-minimal', provenance='none')

    def test_debian_ubuntu_and_omarchy_still_refuse_models65(self):
        for repo, profile in (('aurora-silicon/debian-aurora', 'debian-minimal'),
                              ('aurora-silicon/ubuntu-aurora', 'ubuntu-minimal'),
                              ('aurora-silicon/omarchy-aurora', 'omarchy-hyprland')):
            with self.subTest(profile=profile):
                with self.assertRaisesRegex(ValueError, 'immutable Aurora profile delivery'):
                    self._run_adopt(repo, profile, suffix='-models65', release_id='build-50205075115-models65')

    def test_adopt_set_deduplicates_stage1b23_and_plain_tags(self):
        items = [
            {'repository': 'aurora-silicon/alarm-aurora', 'tag': 'payload-arch-minimal-50205075115'},
            {'repository': 'aurora-silicon/alarm-aurora', 'tag': 'payload-arch-minimal-50205075115-stage1b23'},
        ]
        with self.assertRaisesRegex(ValueError, 'duplicate profile in set: arch-minimal'):
            adopt_set_mod.adopt_set(items, 'current', self.root, lambda cmd, check: None)

    def test_build_payload_workflow_pins_attested_package_and_preserves_evidence_revision(self):
        wf = (ROOT / '.github/workflows/build-payload.yml').read_text(encoding='utf-8')
        auth_idx = wf.index('Authenticate the completed image build')
        refresh_idx = wf.index('Refresh ESP Stage 1 to authenticated v1.0.0b23')
        assemble_idx = wf.index('Assemble the common payload and profile catalog')
        self.assertLess(auth_idx, refresh_idx)
        self.assertLess(refresh_idx, assemble_idx)
        self.assertIn('0ca030c3fc495063ab7606fe01f54e946a362ed3224448dc3cd2173be7472891', wf)
        self.assertIn('f0a7434f33befa22212e170a89d2027e2b9e8f167a820d9b06e8756f72f9e6fd', wf)
        self.assertIn('90902aa61de9605018638f7d6c4b18e8e8f1afc72775f70621278c319962a2e4', wf)
        self.assertIn('gh attestation verify "$s1/aura-1.0.0b23-1-aarch64.pkg.tar.xz"', wf)
        self.assertIn('--source-digest b8dfdbf0533a05b87ea3dd6a8258c75af1eca7c4', wf)
        self.assertIn('assert standalone == packaged', wf)
        self.assertIn("'evidence_revision':'image-build-'+run", wf)


if __name__ == '__main__':
    unittest.main()
