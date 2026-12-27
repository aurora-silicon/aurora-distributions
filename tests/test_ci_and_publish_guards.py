"""Unit tests for CI concurrency guards and atomic publish/rollback safety."""
import base64
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

from qa_fixtures import write_qa

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'

sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT / 'tests'))
import check_stage1  # noqa: E402
import edge_fixtures as fx  # noqa: E402
from edge_fixtures import edge_train  # noqa: E402


def _load(name, relative_path):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


adopt_delivery = _load('adopt_delivery_guards', 'scripts/adopt-delivery.py')
adopt_set = _load('adopt_set_guards', 'scripts/adopt-set.py')
adopt_edge_set = _load('adopt_edge_set_guards', 'scripts/adopt-edge-set.py')
verify_channels = _load('verify_channels_guards', 'scripts/verify-channel-catalogs.py')


class WorkflowGuardTests(unittest.TestCase):
    def _workflow(self, name):
        return yaml.safe_load((WORKFLOWS / name).read_text())

    def test_all_workflows_parse_as_valid_yaml(self):
        files = sorted(WORKFLOWS.glob('*.yml'))
        self.assertGreaterEqual(len(files), 10)
        for path in files:
            with self.subTest(workflow=path.name):
                parsed = yaml.safe_load(path.read_text())
                self.assertIsInstance(parsed, dict)
                self.assertIn('jobs', parsed)

    def test_pr_readiness_cancels_superseded_pr_runs_but_not_sweeps(self):
        wf = self._workflow('pr-readiness.yml')
        concurrency = wf['jobs']['readiness']['concurrency']
        self.assertEqual(
            concurrency['group'],
            "pr-readiness-${{ github.event.pull_request.number || github.event.issue.number || inputs.pr || 'sweep' }}",
        )
        self.assertEqual(
            concurrency['cancel-in-progress'],
            '${{ (github.event.pull_request.number || github.event.issue.number || inputs.pr) && true || false }}',
        )

    def test_payload_kernel_drift_and_feeds_health_isolate_prs_from_live_runs(self):
        for name, prefix in (
            ('payload-kernel-drift.yml', 'payload-kernel-drift'),
            ('feeds-health.yml', 'feeds-health'),
        ):
            with self.subTest(workflow=name):
                wf = self._workflow(name)
                conc = wf['concurrency']
                self.assertEqual(
                    conc['group'],
                    f"{prefix}-${{{{ github.event_name == 'pull_request' && format('pr-{{0}}', github.event.pull_request.number) || 'live' }}}}",
                )
                self.assertEqual(conc['cancel-in-progress'], "${{ github.event_name == 'pull_request' }}")
        feeds = self._workflow('feeds-health.yml')
        self.assertIsInstance(feeds['jobs']['check'].get('timeout-minutes'), int)
        self.assertIsInstance(feeds['jobs']['alert'].get('timeout-minutes'), int)

    def test_signing_and_staging_workflows_have_non_cancelling_concurrency(self):
        native = self._workflow('native-only-catalogs.yml')
        self.assertEqual(native['concurrency']['group'], 'native-only-catalogs-${{ inputs.release-tag }}')
        self.assertIs(native['concurrency']['cancel-in-progress'], False)

        neo_stage = self._workflow('stage-neo-edge-payload.yml')
        self.assertEqual(neo_stage['concurrency']['group'], 'neo-edge-payload-staging-${{ github.ref }}')
        self.assertIs(neo_stage['concurrency']['cancel-in-progress'], False)

    def test_adoption_and_publish_workflows_guard_main_timeouts_and_pages_dispatch(self):
        for name in ('adopt-delivery.yml', 'adopt-set.yml', 'adopt-edge-set.yml'):
            with self.subTest(workflow=name):
                wf = self._workflow(name)
                job = wf['jobs']['adopt']
                self.assertEqual(job.get('if'), "github.ref == 'refs/heads/main'")
                self.assertIsInstance(job.get('timeout-minutes'), int)
                self.assertEqual(wf['concurrency']['group'], 'distribution-profile-adoption')
                self.assertIs(wf['concurrency']['cancel-in-progress'], False)
                publish = job['steps'][-1]
                self.assertEqual(publish.get('if'), "steps.record.outputs.changed == 'true'")
                record = job['steps'][-2]
                self.assertEqual(record.get('env', {}).get('GH_TOKEN'), '${{ github.token }}')

        pages = self._workflow('pages.yml')
        self.assertEqual(pages['jobs']['build'].get('if'), "github.ref == 'refs/heads/main'")
        self.assertIsInstance(pages['jobs']['build'].get('timeout-minutes'), int)
        self.assertIsInstance(pages['jobs']['deploy'].get('timeout-minutes'), int)
        self.assertIs(pages['concurrency']['cancel-in-progress'], False)

        stage1 = self._workflow('publish-stage1-metadata.yml')
        self.assertEqual(stage1['jobs']['prepare'].get('if'), "github.ref == 'refs/heads/main'")
        self.assertEqual(stage1['jobs']['sign']['steps'][-1].get('if'), "steps.commit.outputs.changed == 'true'")

    def test_release_workflows_require_tracked_qa_receipts(self):
        for name in ('adopt-delivery.yml', 'adopt-set.yml', 'adopt-edge-set.yml',
                     'promote-rc.yml', 'native-only-catalogs.yml'):
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text()
                wf = self._workflow(name)
                inputs = wf[True]['workflow_dispatch']['inputs']
                self.assertTrue(inputs['qa-receipt'].get('required'))
                self.assertIn('git --literal-pathspecs ls-files --error-unmatch -- "$QA_RECEIPT"', text)
        native = (WORKFLOWS / 'native-only-catalogs.yml').read_text()
        self.assertIn('git --literal-pathspecs ls-files --error-unmatch -- "$STABLE_QA"', native)


class AdoptDeliveryPublishGuardTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'keys').mkdir()
        (self.root / 'site/installer').mkdir(parents=True)
        (self.root / 'site/installer/profile-builds.json').write_text(
            json.dumps({'profiles': [{'profile': 'fedora-gnome'}]})
        )
        self.key = self.root / 'key.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(self.key)], check=True)
        self.public = subprocess.check_output(
            ['openssl', 'pkey', '-in', str(self.key), '-pubout', '-outform', 'DER']
        )[-32:]
        (self.root / 'keys/catalog.ed25519.pub').write_bytes(self.public)
        manifest = json.loads((ROOT / 'keys/supported-models-58.json').read_text())
        (self.root / 'keys/supported-models.json').write_text(json.dumps(manifest))
        self.profile = 'fedora-gnome'
        self.catalog = {
            'schemaVersion': 5,
            'channel': 'testing',
            'sequence': 500,
            'models': [
                {'deviceIdentifier': ident, 'installationProfile': self.profile, 'status': 'enabled',
                 'payloadDigest': 'sha256:' + 'a'*64}
                for ident in manifest['supported']
            ],
        }
        base = 'https://aurorasilicon.org/aurora-distributions/installer/Profiles/' + self.profile
        self.json = {
            'release.json': {
                'schema_version': 3,
                'trust_root_fingerprint': 'sha256:' + hashlib.sha256(self.public).hexdigest(),
                'channels': {
                    c: {'catalog_url': base + '/channels/' + c + '/catalog.signed.json'}
                    for c in ['stable', 'rc', 'edge']
                },
            },
            'delivery.json': {
                'installation_profile': self.profile,
                'private_neo_inputs': False,
                'native_neo_reset_qa': False,
                'release_id': 'build-42508499173',
                'artifacts': {'payload.zip': {'bytes': 123, 'sha256': 'a' * 64}},
            },
            'image-build.json': {
                'id': 42508499173,
                'conclusion': 'success',
                'head_branch': 'main',
                'head_sha': 'b' * 40,
                'head_repository': {'full_name': 'aurora-silicon/fedora-aurora'},
                'path': '.github/workflows/images.yml',
            },
        }

    def _invoke(self):
        raw = json.dumps(self.catalog).encode()
        path = self.root / 'source.json'
        path.write_bytes(raw)
        subprocess.run(
            ['openssl', 'pkeyutl', '-sign', '-inkey', str(self.key), '-rawin',
             '-in', str(path), '-out', str(self.root / 'source.sig')],
            check=True,
        )
        data = {name: json.dumps(value).encode() for name, value in self.json.items()}
        data.update({
            'catalog.json': raw,
            'catalog.json.sig': (self.root / 'source.sig').read_bytes(),
            'trust-root.ed25519.pub': self.public,
        })

        def opener(url, timeout):
            return io.BytesIO(data[url.rsplit('/', 1)[1]])

        with patch.object(adopt_delivery, 'ROOT', self.root), \
             patch.object(adopt_delivery, 'verify_provenance', return_value='verified'), \
             patch.object(adopt_delivery.urllib.request, 'urlopen', side_effect=opener):
            adopt_delivery.adopt(
                'aurora-silicon/fedora-aurora',
                'payload-fedora-gnome-42508499173',
                self.root / 'site',
                channel='testing',
                qa_receipt=write_qa(self.root, [dict(repository='aurora-silicon/fedora-aurora',
                                                     tag='payload-fedora-gnome-42508499173')]),
            )

    def test_root_fallback_sequence_blocks_stale_mirror_downgrade(self):
        root_channel = self.root / 'site/installer/channels/testing'
        root_channel.mkdir(parents=True)
        newer = json.dumps({'schemaVersion': 5, 'channel': 'testing', 'sequence': 900, 'models': []}).encode()
        (root_channel / 'catalog.signed.json').write_text(json.dumps({
            'schema_version': 1,
            'catalog': base64.b64encode(newer).decode(),
            'signature': base64.b64encode(b'\x00' * 64).decode(),
        }))
        with self.assertRaisesRegex(ValueError, 'does not advance'):
            self._invoke()
        self.assertFalse((self.root / 'site/installer/Profiles/fedora-gnome/catalog.json').exists())

    def test_atomic_batch_rolls_back_on_mid_commit_failure(self):
        first = self.root / 'a.txt'
        second = self.root / 'b.txt'
        first.write_bytes(b'original-a')
        real_replace = Path.replace
        calls = 0

        def flaky_replace(path_self, target):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError('simulated disk full')
            return real_replace(path_self, target)

        with patch.object(Path, 'replace', flaky_replace):
            with self.assertRaises(OSError):
                adopt_delivery._write_atomic_batch([(first, b'new-a'), (second, b'new-b')])
        self.assertEqual(first.read_bytes(), b'original-a')
        self.assertFalse(second.exists())


class AdoptSetAndEdgeRollbackTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'keys').mkdir()
        (self.root / 'site/installer').mkdir(parents=True)
        (self.root / 'site/installer/marker.txt').write_text('before')

    def test_current_cohort_allows_twelve_profiles_and_rejects_profile_collision(self):
        items = [
            {'repository': 'aurora-silicon/' + repo, 'tag': f'payload-{dist}-{desk}-{idx}'}
            for idx, (dist, repo) in enumerate(
                [('fedora', 'fedora-aurora'), ('arch', 'alarm-aurora'),
                 ('nixos', 'nixos-aurora'), ('debian', 'debian-aurora')],
                1,
            )
            for desk in ('kde', 'gnome', 'minimal')
        ]
        seen = []
        adopt_set.adopt_set(items, 'current', self.root, lambda cmd, check: seen.append(cmd),
                            write_qa(self.root, items))
        self.assertEqual(len(seen), 13)

        collision = [
            {'repository': 'aurora-silicon/fedora-aurora', 'tag': 'payload-fedora-kde-100'},
            {'repository': 'aurora-silicon/fedora-aurora', 'tag': 'payload-fedora-kde-101'},
        ]
        with self.assertRaisesRegex(ValueError, 'duplicate profile in set: fedora-kde'):
            adopt_set.adopt_set(collision, 'current', self.root, lambda cmd, check: None)

    def test_models58_and_site_roll_back_on_partial_failure(self):
        manifest58 = json.loads((ROOT / 'keys/supported-models-58.json').read_text())
        before_manifest = dict(manifest58, supported=manifest58['supported'][:-1])
        (self.root / 'keys/supported-models.json').write_text(json.dumps(before_manifest))
        (self.root / 'keys/supported-models-58.json').write_text(json.dumps(manifest58))
        items = [
            {'repository': 'aurora-silicon/' + repo, 'tag': f'payload-{dist}-{desk}-{idx}-models58'}
            for dist, repo in [('fedora', 'fedora-aurora'), ('arch', 'alarm-aurora'), ('nixos', 'nixos-aurora')]
            for idx, desk in enumerate(('minimal', 'kde', 'gnome'), 1)
        ]

        def fail_second(cmd, check):
            (self.root / 'site/installer/marker.txt').write_text('mutated')
            if items[1]['tag'] in cmd:
                raise subprocess.CalledProcessError(1, cmd)

        with self.assertRaises(subprocess.CalledProcessError):
            adopt_set.adopt_set(items, 'models58', self.root, fail_second, write_qa(self.root, items))
        self.assertEqual((self.root / 'site/installer/marker.txt').read_text(), 'before')
        self.assertEqual(json.loads((self.root / 'keys/supported-models.json').read_text()), before_manifest)

    def test_edge_train_rollback_restores_all_profiles_on_copy_error(self):
        site = self.root / 'edge-site'
        (self.root / 'edge-keys').mkdir()
        key = self.root / 'edge-key.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(key)], check=True)
        public = subprocess.check_output(
            ['openssl', 'pkey', '-in', str(key), '-pubout', '-outform', 'DER']
        )[-32:]
        (self.root / 'keys/catalog.ed25519.pub').write_bytes(public)
        cohort = fx.cohort()
        train = fx.staged(fx.train())
        evidence = fx.evidence(train)

        def sign(raw):
            p = self.root / 'edge-unsigned'
            p.write_bytes(raw)
            subprocess.run(
                ['openssl', 'pkeyutl', '-sign', '-inkey', str(key), '-rawin',
                 '-in', str(p), '-out', str(self.root / 'edge-sig')],
                check=True,
            )
            return (self.root / 'edge-sig').read_bytes()

        deliveries = {}
        for profile in train['profiles']:
            directory = site / 'installer/Profiles' / profile / 'channels/edge-alpha'
            directory.mkdir(parents=True, exist_ok=True)
            empty_raw = json.dumps({'schemaVersion': 5, 'sequence': 1795085678, 'channel': 'edge', 'models': []}).encode()
            empty_sig = sign(empty_raw)
            (directory / 'catalog.json').write_bytes(empty_raw)
            (directory / 'catalog.json.sig').write_bytes(empty_sig)
            (directory / 'catalog.signed.json').write_text(json.dumps({
                'schema_version': 1,
                'catalog': base64.b64encode(empty_raw).decode(),
                'signature': base64.b64encode(empty_sig).decode(),
            }))

            catalog, receipt, raw_metadata = fx.template(train, profile)
            proof = json.dumps(fx.image_proof(train, profile)).encode()
            run = fx.image_run(train, profile)
            report = edge_train.bind(catalog, receipt, run, proof, evidence, cohort, train, profile)
            raw = json.dumps(catalog).encode()
            base = 'https://aurorasilicon.org/aurora-distributions/installer/Profiles/' + profile
            data = {
                'release.json': json.dumps({
                    'schema_version': 3,
                    'trust_root_fingerprint': 'sha256:' + hashlib.sha256(public).hexdigest(),
                    'channels': {
                        lane: {'catalog_url': base + '/channels/' + lane + '/catalog.signed.json'}
                        for lane in ('stable', 'rc', 'edge')
                    },
                }).encode(),
                'trust-root.ed25519.pub': public,
                'catalog.json': raw,
                'catalog.json.sig': sign(raw),
                'delivery.json': json.dumps(receipt).encode(),
                'image-build.json': json.dumps(run).encode(),
                'edge-qualification.json': report,
                'edge-image-proof.json': proof,
                'installer-data-' + profile + '.json': raw_metadata,
            }
            if profile == 'omarchy-hyprland':
                data['vm-result.json'] = json.dumps(dict.fromkeys(adopt_edge_set.VM_CHECKS, True)).encode()
            data.update(edge_train.device_evidence(catalog, cohort, train, profile))
            deliveries[edge_train.release_tag(train, profile)] = data

        before = {p.relative_to(site): p.read_bytes() for p in sorted(site.rglob('*')) if p.is_file()}
        items = [
            {'repository': edge_train.owner(p), 'tag': edge_train.release_tag(train, p)}
            for p in edge_train.train_profiles(cohort, train)
        ]

        real_copytree = shutil.copytree
        live_copies = 0

        def fail_mid_live_copy(src, dst, *args, **kwargs):
            nonlocal live_copies
            if Path(dst).is_relative_to(site):
                live_copies += 1
                if live_copies == 3:
                    raise OSError('simulated mid-replace failure')
            return real_copytree(src, dst, *args, **kwargs)

        def opener(url, timeout):
            tag, name = url.rsplit('/', 2)[-2:]
            return io.BytesIO(deliveries[tag][name])

        with patch.object(adopt_edge_set, 'ROOT', self.root), \
             patch.object(adopt_edge_set, 'verify_provenance', return_value='verified'), \
             patch.object(adopt_edge_set, 'verify_edge_source_refs', return_value=None), \
             patch.object(adopt_edge_set.urllib.request, 'urlopen', side_effect=opener), \
             patch.object(adopt_edge_set.shutil, 'copytree', side_effect=fail_mid_live_copy):
            with self.assertRaises(OSError):
                qa = write_qa(self.root, items, 'd'*64, metadata=fx.metadata_digests(cohort, train))
                adopt_edge_set.adopt_train(items, cohort, train, site, evidence, fx.manifests(), qa)

        after = {p.relative_to(site): p.read_bytes() for p in sorted(site.rglob('*')) if p.is_file()}
        self.assertEqual(after, before)
        self.assertFalse((site / 'installer/edge-train.json').exists())

    def test_verify_train_record_rejects_dangling_symlink(self):
        broken = self.root / 'site/installer/edge-train.json'
        broken.symlink_to(self.root / 'does-not-exist.json')
        with self.assertRaisesRegex(ValueError, 'unsafe Edge train record'):
            verify_channels.verify_train_record(self.root / 'site')

    def test_check_stage1_sends_bearer_header_when_gh_token_is_present(self):
        seen_requests = []

        data = b'original'
        digest = 'sha256:' + hashlib.sha256(data).hexdigest()
        asset = dict(name=check_stage1.B21_ARCHIVE, state='uploaded', size=len(data), digest=digest)

        def fake_urlopen(req, timeout=30):
            seen_requests.append(req)
            if isinstance(req, str):
                return io.BytesIO(data)
            return io.BytesIO(json.dumps([dict(draft=False, tag_name='v1.0.0b21', assets=[asset])]).encode())

        with tempfile.TemporaryDirectory() as td:
            catalog_path = Path(td) / 'catalog.signed.json'
            payload = json.dumps({
                'models': [{
                    'status': 'enabled',
                    'installationProfile': 'fedora-kde',
                    'payloadDigest': 'sha256:' + 'a' * 64,
                    'payloadArtifact': {'sizeBytes': 1, 'sourceURL': 'https://example.invalid/x.zip'},
                }]
            }).encode()
            catalog_path.write_text(json.dumps({'catalog': base64.b64encode(payload).decode()}))
            with patch.dict(os.environ, {'GH_TOKEN': 'test-token-123'}), \
                 patch.object(check_stage1, 'B21_DIGEST', digest), \
                 patch.object(check_stage1, 'B21_SIZE', len(data)), \
                 patch('urllib.request.urlopen', side_effect=fake_urlopen), \
                 patch.object(check_stage1, 'check_payload', return_value=None):
                check_stage1.verify([catalog_path])
        self.assertEqual(len(seen_requests), 2)
        self.assertEqual(seen_requests[1], 'https://github.com/aurora-silicon/aura/releases/download/'
                         'v1.0.0b21/' + check_stage1.B21_ARCHIVE)
        self.assertEqual(seen_requests[0].get_header('Authorization'), 'Bearer test-token-123')


if __name__ == '__main__':
    unittest.main()
