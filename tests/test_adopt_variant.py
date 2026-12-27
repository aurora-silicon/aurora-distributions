import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from qa_fixtures import write_qa

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('adopt_variant', ROOT / 'scripts/adopt-delivery.py')
adopter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adopter)


class VariantTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'keys').mkdir()
        (self.root / 'site/installer').mkdir(parents=True)
        (self.root / 'site/installer/profile-builds.json').write_text(json.dumps({'profiles': [{'profile': 'fedora-kde'}]}))
        self.key = self.root / 'key.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(self.key)], check=True)
        self.public = subprocess.check_output(['openssl', 'pkey', '-in', str(self.key),
                                              '-pubout', '-outform', 'DER'])[-32:]
        (self.root / 'keys/catalog.ed25519.pub').write_bytes(self.public)
        manifest = json.loads((ROOT / 'keys/supported-models-58.json').read_text())
        (self.root / 'keys/supported-models.json').write_text(json.dumps(manifest))
        profile = 'fedora-kde'
        self.catalog = {'schemaVersion': 5, 'sequence': 9999999999,
                        'models': [{'deviceIdentifier': i, 'installationProfile': profile,
                                    'status': 'enabled', 'payloadDigest': 'sha256:' + 'a'*64} for i in manifest['supported']]}
        base = 'https://aurorasilicon.org/aurora-distributions/installer/Profiles/' + profile
        self.json = {
            'release.json': {'schema_version': 3,
                'trust_root_fingerprint': 'sha256:' + hashlib.sha256(self.public).hexdigest(),
                'channels': {c: {'catalog_url': base + '/channels/' + c + '/catalog.signed.json'}
                             for c in ['stable', 'rc', 'edge']}},
            'delivery.json': {'installation_profile': profile, 'private_neo_inputs': False,
                'native_neo_reset_qa': False, 'release_id': 'build-42508499173-models58',
                'artifacts': {'payload.zip': {'bytes': 123, 'sha256': 'a' * 64}}},
            'image-build.json': {'id': 42508499173, 'conclusion': 'success', 'head_branch': 'main',
                'head_sha': 'b' * 40, 'head_repository': {'full_name': 'aurora-silicon/fedora-aurora'},
                'path': '.github/workflows/images.yml'},
            'source-delivery.json': {'repository': 'aurora-silicon/fedora-aurora',
                'source_revision': 'b' * 40, 'tag': 'payload-fedora-kde-42508499173'},
            'zip-refresh.json': {'existing_compressed_members_changed': False,
                'payload_name': 'payload.zip', 'bytes': 123, 'sha256': 'a' * 64}}

    def invoke(self, provenance='verified', tag='payload-fedora-kde-42508499173-models58',
               repository='aurora-silicon/fedora-aurora', channel='testing'):
        raw = json.dumps(self.catalog).encode()
        path = self.root / 'source.json'
        path.write_bytes(raw)
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(self.key), '-rawin',
                        '-in', str(path), '-out', str(self.root / 'source.sig')], check=True)
        data = {name: json.dumps(value).encode() for name, value in self.json.items()}
        data.update({'catalog.json': raw, 'catalog.json.sig': (self.root / 'source.sig').read_bytes(),
                     'trust-root.ed25519.pub': self.public})
        def opener(url, timeout):
            return io.BytesIO(data[url.rsplit('/', 1)[1]])
        with patch.object(adopter, 'ROOT', self.root), \
             patch.object(adopter, 'verify_provenance', return_value=provenance), \
             patch.object(adopter.urllib.request, 'urlopen', side_effect=opener):
            installer = data.get('installer-data-fedora-kde.json')
            metadata = {'fedora-kde': hashlib.sha256(installer).hexdigest()} if installer else None
            receipt = write_qa(self.root, [dict(repository=repository, tag=tag)],
                               ('b' if channel == 'edge' else 'a') * 64, metadata=metadata)
            adopter.adopt(repository, tag, self.root / 'site', channel=channel, qa_receipt=receipt)

    def test_variant_keeps_original_image_binding_and_all58_models(self):
        self.invoke()
        path = self.root / 'site/installer/Profiles/fedora-kde/catalog.json'
        self.assertEqual(json.loads(path.read_text()), self.catalog)
        status = json.loads((self.root / 'site/installer/profile-builds.json').read_text())
        self.assertTrue(status['profiles'][0]['release'].endswith('-models58'))

    def test_variant_cannot_claim_a_different_image(self):
        with self.assertRaisesRegex(ValueError, 'image provenance differs'):
            self.invoke(tag='payload-fedora-kde-42508499174-models58')

    def test_variant_cannot_change_source_lineage(self):
        self.json['source-delivery.json']['source_revision'] = 'c' * 40
        with self.assertRaisesRegex(ValueError, 'lineage differs'):
            self.invoke()

    def test_variant_cannot_change_payload_digest(self):
        self.json['zip-refresh.json']['sha256'] = 'c' * 64
        with self.assertRaisesRegex(ValueError, 'lineage differs'):
            self.invoke()

    def test_variant_requires_attested_provenance(self):
        with self.assertRaisesRegex(ValueError, 'requires hosted provenance'):
            self.invoke(provenance='none (delivery predates attestations)')

    def test_signed_catalog_with_one_other_payload_is_never_adopted(self):
        self.catalog['models'][-1]['payloadDigest'] = 'sha256:' + 'f' * 64
        before = (self.root / 'site/installer/profile-builds.json').read_bytes()
        with self.assertRaisesRegex(ValueError, 'payload_sha256'):
            self.invoke()
        self.assertEqual((self.root / 'site/installer/profile-builds.json').read_bytes(), before)
        self.assertFalse((self.root / 'site/installer/Profiles/fedora-kde/catalog.json').exists())

    def test_variant_cannot_drop_a_supported_model(self):
        self.catalog['models'].pop()
        with self.assertRaisesRegex(ValueError, 'model coverage'):
            self.invoke()


class OmarchyTests(unittest.TestCase):
    def setUp(self):
        VariantTests.setUp(self)
        self.repository = 'aurora-silicon/omarchy-aurora'
        self.profile = 'omarchy-hyprland'
        for model in self.catalog['models']:
            model['installationProfile'] = self.profile
        for channel, record in self.json['release.json']['channels'].items():
            record['catalog_url'] = ('https://aurorasilicon.org/aurora-distributions/installer/Profiles/'
                                     + self.profile + '/channels/' + channel + '/catalog.signed.json')
        self.json['delivery.json']['installation_profile'] = self.profile
        self.json['delivery.json']['release_id'] = 'build-42508499173'
        self.json['image-build.json']['head_repository']['full_name'] = self.repository
        self.json['vm-result.json'] = dict.fromkeys(adopter.VM_CHECKS, True)
        (self.root / 'site/installer/profile-builds.json').write_text(json.dumps(
            {'profiles': [{'profile': self.profile}]}))

    def invoke(self, provenance='verified', repository=None, tag=None):
        VariantTests.invoke(self, provenance=provenance, repository=repository or self.repository,
                            tag=tag or 'payload-omarchy-hyprland-42508499173')

    def test_complete_vm_candidate_is_adopted(self):
        self.invoke()
        directory = self.root / 'site/installer/Profiles' / self.profile
        self.assertEqual(json.loads((directory / 'catalog.json').read_text()), self.catalog)
        self.assertEqual(json.loads((directory / 'vm-result.json').read_text()), self.json['vm-result.json'])

    def test_first_adoption_records_the_passed_vm_qualification(self):
        # The record as it stands on main before the first Omarchy delivery.
        pending = {'profile': self.profile, 'assembly': 'pending', 'delivery': 'pending',
                   'physical_installation': 'pending', 'vm_qualification': 'pending'}
        (self.root / 'site/installer/profile-builds.json').write_text(json.dumps(
            {'schema': 1, 'profiles': [{'profile': 'arch-minimal', 'assembly': 'passed'}, pending]}))
        self.invoke()
        release = ('https://github.com/aurora-silicon/omarchy-aurora/releases/download/'
                   'payload-omarchy-hyprland-42508499173')
        status = json.loads((self.root / 'site/installer/profile-builds.json').read_text())
        self.assertEqual(status['profiles'][0], {'profile': 'arch-minimal', 'assembly': 'passed'})
        self.assertEqual(status['profiles'][1], {
            'profile': self.profile, 'assembly': 'passed', 'delivery': 'signed',
            'physical_installation': 'pending', 'vm_qualification': 'passed',
            'run': 'https://github.com/aurora-silicon/omarchy-aurora/actions/runs/42508499173',
            'source': 'b' * 40, 'release': release,
            'vm_qualification_evidence': release + '/vm-result.json'})
        directory = self.root / 'site/installer/Profiles' / self.profile
        self.assertEqual(sorted(str(path.relative_to(directory)) for path in directory.rglob('*')
                                if path.is_file()),
                         ['catalog.json', 'catalog.json.sig', 'channels/edge/catalog.signed.json',
                          'channels/testing/catalog.signed.json', 'delivery.json', 'image-build.json',
                          'release.json', 'trust-root.ed25519.pub', 'vm-result.json'])

    def test_refused_vm_result_leaves_the_status_pending(self):
        pending = {'profile': self.profile, 'assembly': 'pending', 'delivery': 'pending',
                   'physical_installation': 'pending', 'vm_qualification': 'pending'}
        path = self.root / 'site/installer/profile-builds.json'
        path.write_text(json.dumps({'schema': 1, 'profiles': [pending]}))
        self.json['vm-result.json']['network'] = False
        with self.assertRaisesRegex(ValueError, 'complete passing VM'):
            self.invoke()
        self.assertEqual(json.loads(path.read_text())['profiles'], [pending])
        self.assertFalse((self.root / 'site/installer/Profiles' / self.profile).exists())

    def test_each_missing_or_nonboolean_vm_check_is_refused(self):
        for name in adopter.VM_CHECKS:
            for value in (None, False, 'true', 1):
                with self.subTest(check=name, value=value):
                    self.json['vm-result.json'] = dict.fromkeys(adopter.VM_CHECKS, True)
                    self.json['vm-result.json'][name] = value
                    with self.assertRaisesRegex(ValueError, 'complete passing VM'):
                        self.invoke()

    def test_omarchy_requires_new_guest_package_trust_evidence(self):
        complete = dict.fromkeys(adopter.VM_CHECKS, True)
        for missing in (True, False):
            with self.subTest(missing=missing):
                self.json['vm-result.json'] = dict(complete)
                if missing:
                    self.json['vm-result.json'].pop('package_trust')
                else:
                    self.json['vm-result.json']['package_trust'] = False
                with self.assertRaisesRegex(ValueError, 'complete passing VM'):
                    self.invoke()

    def test_omarchy_requires_hosted_provenance(self):
        with self.assertRaisesRegex(ValueError, 'requires hosted provenance'):
            self.invoke(provenance='none (delivery predates attestations)')

    def test_profile_cannot_be_published_by_another_repository(self):
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(repository='aurora-silicon/alarm-aurora')
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(tag='payload-omarchy-kde-42508499173')
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(tag='payload-omarchy-hyprland-42508499173-models58')


class DebianTests(unittest.TestCase):
    def setUp(self):
        VariantTests.setUp(self)
        self.repository = 'aurora-silicon/debian-aurora'
        self.profile = 'debian-minimal'
        self.catalog['channel'] = 'testing'
        for model in self.catalog['models']:
            model['installationProfile'] = self.profile
        for channel, record in self.json['release.json']['channels'].items():
            record['catalog_url'] = ('https://aurorasilicon.org/aurora-distributions/installer/Profiles/'
                                     + self.profile + '/channels/' + channel + '/catalog.signed.json')
        self.json['delivery.json']['installation_profile'] = self.profile
        self.json['delivery.json']['release_id'] = 'build-46052707206'
        self.json['image-build.json']['id'] = 46052707206
        self.json['image-build.json']['head_repository']['full_name'] = self.repository
        (self.root / 'site/installer/profile-builds.json').write_text(json.dumps(
            {'profiles': [{'profile': self.profile}]}))

    def invoke(self, provenance='verified', repository=None, tag=None):
        VariantTests.invoke(self, provenance=provenance, repository=repository or self.repository,
                            tag=tag or f'payload-{self.profile}-46052707206')

    def test_signed_testing_debian_profile_is_adopted(self):
        self.invoke()
        directory = self.root / 'site/installer/Profiles' / self.profile
        self.assertEqual(json.loads((directory / 'catalog.json').read_text()), self.catalog)

    def test_debian_requires_explicit_testing_channel(self):
        self.catalog.pop('channel')
        with self.assertRaisesRegex(ValueError, 'unchannelled testing'):
            self.invoke()

    def test_debian_requires_hosted_provenance(self):
        with self.assertRaisesRegex(ValueError, 'requires hosted provenance'):
            self.invoke(provenance='none (delivery predates attestations)')

    def test_debian_rejects_wrong_repository_and_refresh_variants(self):
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(repository='aurora-silicon/fedora-aurora')
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(tag='payload-debian-minimal-46052707206-models58')
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(tag='payload-debian-minimal-46052707206-models65')


class UbuntuTests(unittest.TestCase):
    def setUp(self):
        VariantTests.setUp(self)
        self.repository = 'aurora-silicon/ubuntu-aurora'
        self.profile = 'ubuntu-minimal'
        self.catalog['channel'] = 'testing'
        for model in self.catalog['models']:
            model['installationProfile'] = self.profile
        for channel, record in self.json['release.json']['channels'].items():
            record['catalog_url'] = ('https://aurorasilicon.org/aurora-distributions/installer/Profiles/'
                                     + self.profile + '/channels/' + channel + '/catalog.signed.json')
        self.json['delivery.json']['installation_profile'] = self.profile
        self.json['delivery.json']['release_id'] = 'build-50487857116'
        self.json['image-build.json']['id'] = 50487857116
        self.json['image-build.json']['head_repository']['full_name'] = self.repository
        (self.root / 'site/installer/profile-builds.json').write_text(json.dumps(
            {'profiles': [{'profile': self.profile}]}))

    def invoke(self, provenance='verified', repository=None, tag=None):
        VariantTests.invoke(self, provenance=provenance, repository=repository or self.repository,
                            tag=tag or f'payload-{self.profile}-50487857116')

    def test_signed_testing_ubuntu_profile_is_adopted(self):
        self.invoke()
        directory = self.root / 'site/installer/Profiles' / self.profile
        self.assertEqual(json.loads((directory / 'catalog.json').read_text()), self.catalog)

    def test_ubuntu_requires_explicit_testing_channel(self):
        self.catalog.pop('channel')
        with self.assertRaisesRegex(ValueError, 'unchannelled testing'):
            self.invoke()

    def test_ubuntu_requires_hosted_provenance(self):
        with self.assertRaisesRegex(ValueError, 'requires hosted provenance'):
            self.invoke(provenance='none (delivery predates attestations)')

    def test_ubuntu_rejects_wrong_repository_unknown_profile_and_refresh_variants(self):
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(repository='aurora-silicon/fedora-aurora')
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(tag='payload-ubuntu-kde-50487857116')
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(tag='payload-ubuntu-minimal-50487857116-models58')
        with self.assertRaisesRegex(ValueError, 'immutable Aurora profile'):
            self.invoke(tag='payload-ubuntu-minimal-50487857116-models65')


class OmarchyPreSignTests(unittest.TestCase):
    def test_guest_package_trust_is_required_before_the_signing_job(self):
        workflow = (ROOT / '.github/workflows/build-payload.yml').read_text()
        block = re.search(r"python3 - <<'PYVM'\n(.*?)\n          PYVM", workflow, re.S)[1]
        script = '\n'.join(line[10:] for line in block.splitlines())
        sign_job = workflow.split('  sign:\n', 1)[1].split('  publish:', 1)[0]
        self.assertIn('needs: payload', sign_job)
        self.assertNotIn('always()', sign_job)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            path = directory / 'downloaded/out/vm-result.json'
            path.parent.mkdir(parents=True)
            complete = dict.fromkeys(adopter.VM_CHECKS, True)
            for state in ('passed', 'missing', 'failed'):
                with self.subTest(state=state):
                    evidence = dict(complete)
                    if state == 'missing':
                        evidence.pop('package_trust')
                    elif state == 'failed':
                        evidence['package_trust'] = False
                    path.write_text(json.dumps(evidence))
                    result = subprocess.run([sys.executable, '-c', script], cwd=directory,
                                            capture_output=True, text=True)
                    if state == 'passed':
                        self.assertEqual(result.returncode, 0, result.stderr)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn('guest package trust', result.stderr)


if __name__ == '__main__':
    unittest.main()


class EdgeTests(unittest.TestCase):
    def setUp(self):
        VariantTests.setUp(self)
        self.tag = f'payload-fedora-kde-{adopter.neo_edge.IMAGE_RUN}-edge-alpha.2'
        self.base = 'https://github.com/aurora-silicon/fedora-aurora/releases/download/' + self.tag
        edge = adopter.neo_edge
        run = self.json['image-build.json']
        run.update(id=edge.IMAGE_RUN, status='completed', event='push', head_branch=edge.IMAGE_BRANCH,
                   path=edge.IMAGE_WORKFLOW, head_sha=edge.IMAGE_HEAD)
        proof = {'schema': 1, 'fedora': 44, 'profile': edge.PROFILE, 'models': [edge.MODEL],
                  'signing_run': edge.SIGNING_RUN, 'replacement_signing_run': edge.MESA_SIGNING_RUN,
                 'replacement_mesa': edge.SOURCES['mesa']['revision'], 'files': edge.FILES,
                 'installed_edge_packages': {
                     key: {'filename': filename, 'sha256': 'd'*64, 'main_header_and_payload_sha256': 'e'*64}
                     for key, filename in edge.REQUIRED_PACKAGES.items()}}
        self.json['edge-image-proof.json'] = proof
        metadata = {"os_list": [{"allowed_device_classes": ["j700ap"],
                                 "aurora_stage1": {"qualified_machines": {"j700ap": ["27.2"]}},
                                 "aurora_stage2": {"board_members": {"j700ap": "esp/m1n1/boot-j700.bin"}}}]}
        raw_metadata = json.dumps(metadata).encode()
        self.json['installer-data-fedora-kde.json'] = metadata
        for model in self.catalog['models']:
            model.update(payloadDigest='sha256:'+'b'*64,
                         payloadArtifact={'sourceURL': self.base+'/os.zip',
                                          'fileName': 'os.zip', 'sizeBytes': 123},
                         metadataDigest=edge.digest(raw_metadata),
                         metadataArtifact={'sourceURL': self.base+'/installer-data-fedora-kde.json',
                                           'fileName': 'installer-data-fedora-kde.json', 'sizeBytes': len(raw_metadata)})
        receipt = self.json['delivery.json']
        receipt.update(release_id=f'build-{edge.IMAGE_RUN}-edge-alpha.2',
                       artifacts={'os.zip': {'bytes': 123, 'sha256': 'b'*64}})
        gates = {'pair': edge.EVIDENCE_PAIR.copy(),
                 'checks': {gate: {'status': 'passed', 'sha256': 'sha256:'+'f'*64} for gate in edge.GATES}}
        raw = edge.bind(self.catalog, receipt, run, json.dumps(proof).encode(), gates)
        self.json['edge-qualification.json'] = json.loads(raw)
        self.catalog['edgeQualification']['evidenceDigest'] = edge.digest(
            json.dumps(self.json['edge-qualification.json']).encode())

    def invoke(self, provenance='verified', tag=None, repository='aurora-silicon/fedora-aurora'):
        with patch.object(adopter, 'verify_edge_source_refs', return_value=None):
            VariantTests.invoke(self, provenance=provenance, tag=tag or self.tag,
                                repository=repository, channel='edge')

    def test_a_qualified_edge_delivery_does_not_replace_testing(self):
        profile = self.root/'site/installer/Profiles/fedora-kde'
        profile.mkdir(parents=True)
        original = json.dumps({'channel': 'testing', 'models': [{'payloadDigest': 'sha256:'+'a'*64}]}).encode()
        (profile/'catalog.json').write_bytes(original)
        self.invoke()
        self.assertEqual((profile/'catalog.json').read_bytes(), original)
        edge = json.loads((profile/'channels/edge-alpha/catalog.json').read_text())
        self.assertEqual(edge['channel'], 'edge')
        self.assertFalse((profile/'channels/edge').exists())
        channel = profile/'channels/edge-alpha'
        fallback = self.root/'site/installer/channels/edge-alpha'
        for name in ('catalog.signed.json', 'edge-qualification.json'):
            self.assertEqual((fallback/name).read_bytes(), (channel/name).read_bytes())

    def test_an_existing_testing_tag_cannot_be_adopted_as_edge(self):
        with self.assertRaisesRegex(ValueError, 'never testing promotion'):
            self.invoke(tag='payload-fedora-kde-44380859872-models58')

    def test_an_unqualified_source_cannot_enter_edge(self):
        self.catalog['edgeQualification']['mesa']['branch'] = 'testing'
        with self.assertRaisesRegex(ValueError, 'Edge source branches'):
            self.invoke()


    def test_main_image_run_is_not_neo_edge_provenance(self):
        self.json['image-build.json']['head_branch'] = 'main'
        with self.assertRaisesRegex(ValueError, 'completed Fedora Neo Edge image run'):
            self.invoke()

    def test_changed_image_proof_is_rejected(self):
        self.json['edge-image-proof.json']['files'] = {'replacement': 'a'*64}
        with self.assertRaisesRegex(ValueError, 'Neo-smoked file'):
            self.invoke()

    def test_wider_model_rows_are_rejected(self):
        self.catalog['models'].append(dict(self.catalog['models'][0], deviceIdentifier='apple,j813'))
        with self.assertRaisesRegex(ValueError, 'catalog model coverage'):
            self.invoke()

    def test_missing_cts_receipt_refuses_to_bind(self):
        unsigned = copy.deepcopy(self.catalog)
        del unsigned['channel']
        del unsigned['edgeQualification']
        with self.assertRaisesRegex(ValueError, 'full Vulkan CTS'):
            adopter.neo_edge.bind(unsigned, self.json['delivery.json'], self.json['image-build.json'],
                                  json.dumps(self.json['edge-image-proof.json']).encode(), {})


    def test_testing_metadata_cannot_replace_neo_metadata(self):
        raw = self.json['installer-data-fedora-kde.json']['os_list'][0]
        raw['allowed_device_classes'].append('j813ap')
        with self.assertRaisesRegex(ValueError, 'Neo-only install policy'):
            self.invoke()

    def test_old_pair_evidence_cannot_bind_the_replacement(self):
        evidence = copy.deepcopy(self.catalog['edgeQualification']['neoEvidence'])
        evidence['pair']['mesaDsoSHA256'] = 'sha256:' + 'a' * 64
        with self.assertRaisesRegex(ValueError, 'full Vulkan CTS'):
            adopter.neo_edge.verify_evidence(evidence)
