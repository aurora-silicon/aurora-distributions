import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import gpu_profiles as gpu
import packaged_gpu as package
import payload_drift as drift

NOW = datetime(2026, 12, 14, tzinfo=timezone.utc)
SHA = 'a' * 40
PROFILE = 'fedora-gnome'
DIGEST = 'sha256:' + 'a' * 64
MODEL = dict(deviceIdentifier='apple,j616s', status='enabled', installationProfile=PROFILE,
             metadataDigest=DIGEST, payloadDigest=DIGEST, evidenceRevision='image-build-123',
             metadataArtifact=dict(sourceURL='example'))
BASE = {'j616s': 't6040', 'j514c': 't6031'}, {'t6040'}, NOW


def digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


class Layouts(unittest.TestCase):
    def test_dtb_mapping(self):
        self.assertEqual(gpu.board_map('dtb-y += t6040-j616s.dtb'), {'j616s': 't6040'})
        for text in ['', 't6040-j616s.dtb t6041-j616s.dtb']:
            with self.assertRaises(ValueError):
                gpu.board_map(text)

    def test_identity_alone_does_not_start_gpu(self):
        source = {'asahi/driver.rs': '"apple,agx-t6040" "apple,agx-t6031"',
                  'asahi/hw/t6040.rs': 'config: None, // config: Some(&CONFIG_26B123)',
                  'asahi/g16/hw.rs': 'mod t6031 {\n id: FW_26B123, initdata: None,\n}'}
        self.assertFalse(gpu.layouts(lambda name: source.get(name, '')))
        source['asahi/hw/t6040.rs'] = 'config: Some(&CONFIG_26B123)'
        self.assertEqual(gpu.layouts(lambda name: source.get(name, '')), {'t6040'})

    def test_shared_and_local_layouts_require_a_driver_match(self):
        source = {'asahi/driver.rs': '"apple,agx-t8132" "apple,agx-t6030"',
                  'asahi/g16/hw.rs': """
const FW_26B123: Layout = Layout {
    initdata: Some(&INIT_26B123),
};
mod t8132 {
    layouts: &[&FW_26B123],
}
mod t6030 {
    initdata: Some(&INIT_26B123),
}
mod t6031 {
    initdata: Some(&INIT_26B123),
}
"""}
        self.assertEqual(gpu.layouts(lambda name: source.get(name, '')), {'t8132', 't6030'})

    def test_direct_initdata_references_in_local_and_shared_layouts(self):
        source = {'asahi/driver.rs': '"apple,agx-t6031" "apple,agx-t8132" "apple,agx-t8122"',
                  'asahi/g16/hw.rs': """
const FW_26B123: FwLayout = FwLayout {
    initdata: &super::fw::initdata::V26B123,
};
mod t8132 {
    layouts: &[&FW_25G83, &FW_26B123],
}
mod t6031 {
    initdata: &initdata::G15C_26B123,
}
mod t8122 {
    layouts: &[&FW_25G83],
    initdata: &initdata::G15G_26B123_OTHER,
}
mod t6030 {
    initdata: &initdata::G15S_26B123,
}
"""}
        self.assertEqual(gpu.layouts(lambda name: source.get(name, '')), {'t6031', 't8132'})

    def test_inheritance_and_explicit_none(self):
        source = {'asahi/driver.rs': '"apple,agx-t6000" "apple,agx-t6001" "apple,agx-t6002"',
                  'asahi/hw/t600x.rs': """
const HWCONFIG_T6000: Config = Config {
    v27_2: Some(&CONFIG),
};
const HWCONFIG_T6001: Config = Config {
    ..HWCONFIG_T6000
};
const HWCONFIG_T6002: Config = Config {
    v27_2: None,
    ..HWCONFIG_T6000
};
"""}
        self.assertEqual(gpu.layouts(lambda name: source.get(name, '')), {'t6000', 't6001'})

    def test_alternate_driver_needs_its_own_builder(self):
        source = {'aurora/driver.rs': '"apple,agx-t6000"',
                  'aurora/chip.rs': 'classic_42("chip", 0x6000, cfg)'}
        self.assertFalse(gpu.layouts(lambda name: source.get(name, '')))
        source['aurora/initdata.rs'] = 'fn build_classic() {}'
        self.assertEqual(gpu.layouts(lambda name: source.get(name, '')), {'t6000'})


class Drift(unittest.TestCase):
    def setUp(self):
        for func in (drift.image_pin, drift.kernel, drift.metadata):
            func.cache_clear()
            self.addCleanup(func.cache_clear)

    @patch.object(drift, 'sleep')
    def test_catalog_and_metadata_retry_independently(self, sleep):
        profile = 'fedora-kde'
        url = ('https://github.com/aurora-silicon/fedora-aurora/releases/download/'
               'payload-fedora-kde-123/installer-data-fedora-kde.json')
        entry = dict(installation_profile=profile,
                     aurora_stage1=dict(qualified_machines={'j616sap': ['27.2']}))
        data = json.dumps(dict(os_list=[entry])).encode()
        model = dict(MODEL, installationProfile=profile, metadataDigest=digest(data),
                     metadataArtifact=dict(sourceURL=url))
        catalog = f'{drift.LIVE}/{profile}/channels/edge/catalog.signed.json'
        fetch = Mock(side_effect=[HTTPError(catalog, 503, 'busy', {}, None), b'envelope',
                                  URLError(TimeoutError()), ConnectionResetError(), data])
        with patch.dict(drift.FEEDS, fetch=fetch), \
                patch.object(drift, 'envelope', return_value=dict(models=[model])) as verify, \
                patch.object(drift, 'image_pin', return_value=SHA), \
                patch.object(drift, 'kernel', return_value=(SHA, NOW)), \
                patch.object(drift, 'gpu', return_value={'t6040'}):
            self.assertFalse(drift.inspect(profile, 'edge', BASE)['failures'])
        self.assertEqual(fetch.call_args_list, [call(catalog, 8 * 1024**2)] * 2 + [call(url, 1024**2)] * 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(1), call(2)])
        verify.assert_called_once()
        self.assertEqual(verify.call_args.args[0], b'envelope')

    @patch.object(drift, 'sleep')
    def test_transient_read_budget_preserves_last_error(self, sleep):
        last = HTTPError('url', 502, 'bad gateway', {}, None)
        self.addCleanup(last.close)
        fetch = Mock(side_effect=[TimeoutError(), URLError(ConnectionResetError()), last])
        with patch.dict(drift.FEEDS, fetch=fetch), self.assertRaises(HTTPError) as raised:
            drift.fetch('url', 128)
        self.assertIs(raised.exception, last)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    @patch.object(drift, 'sleep')
    def test_permanent_errors_stop_immediately(self, sleep):
        for error in [HTTPError('url', code, 'error', {}, None) for code in (403, 404, 429)] + [
                URLError('unknown url type'), URLError(PermissionError()), ValueError('size limit')]:
            if isinstance(error, HTTPError):
                self.addCleanup(error.close)
            fetch = Mock(side_effect=error)
            with self.subTest(error=error), patch.dict(drift.FEEDS, fetch=fetch), \
                    self.assertRaises(type(error)) as raised:
                drift.fetch('url', 128)
            self.assertIs(raised.exception, error)
            fetch.assert_called_once_with('url', 128)
        sleep.assert_not_called()

    @patch.object(drift, 'sleep')
    def test_bad_digest_after_retry_stops_verification(self, sleep):
        url = ('https://github.com/aurora-silicon/fedora-aurora/releases/download/'
               'payload-fedora-gnome-123/installer-data-fedora-gnome.json')
        fetch = Mock(side_effect=[HTTPError(url, 500, 'error', {}, None), b'wrong bytes'])
        with patch.dict(drift.FEEDS, fetch=fetch), self.assertRaisesRegex(drift.AuditError, 'digest'):
            drift.metadata('fedora-aurora', PROFILE, 123, url, DIGEST)
        self.assertEqual(fetch.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_strict_lag_boundary_and_coverage_are_independent(self):
        mapping, required, edge = BASE
        def check(seconds, present):
            return drift.assessment(set(mapping), mapping, required, present, edge,
                                    edge - timedelta(seconds=seconds))
        self.assertFalse(check(48 * 3600, required)['failures'])
        self.assertTrue(check(48 * 3600 + 1, required)['failures'])
        self.assertEqual(check(0, set())['missing'], ['j616s'])
        self.assertEqual(check(0, set())['absent_on_main'], ['j514c'])
        self.assertEqual(len(check(49 * 3600, set())['failures']), 2)
        self.assertTrue(drift.assessment({'j999'}, mapping, required, required, edge, edge)['failures'])

    def test_empty_and_mixed_deliveries(self):
        self.assertIsNone(drift.delivery(PROFILE, 'edge', dict(models=[])))
        for models in ([], [MODEL, MODEL], [dict(MODEL, installationProfile='arch-kde')],
                       [MODEL, dict(MODEL, deviceIdentifier='apple,j514c', payloadDigest=digest(b'x'))]):
            with self.assertRaises(ValueError):
                drift.delivery(PROFILE, 'testing', dict(models=models))

    def test_an_image_held_back_from_every_mac_counts_as_empty(self):
        catalog = dict(models=[dict(MODEL, status='disabled')])
        for lane in ('testing', 'edge'):
            self.assertIsNone(drift.delivery(PROFILE, lane, catalog))

    def test_signature_and_channel(self):
        body = json.dumps(dict(channel='testing')).encode()
        wire = json.dumps(dict(schema_version=1, catalog=base64.b64encode(body).decode(),
                               signature='AAAA'))
        with patch.dict(drift.FEEDS, ed25519_verify=lambda *args: None):
            with self.assertRaisesRegex(ValueError, 'signed channel'):
                drift.envelope(wire, b'key', 'edge')
        with self.assertRaises(subprocess.CalledProcessError):
            drift.envelope(wire, bytes(32), 'testing')

    def test_rolling_asset_digest(self):
        data = (SHA + '\n').encode()
        row = dict(name='source.commit', digest=digest(data),
                   browser_download_url=drift.LINUX + '/releases/download/aurora-edge/source.commit')
        with patch.object(drift, 'api', return_value=dict(assets=[row])), patch.dict(
                drift.FEEDS, fetch=lambda *args: data):
            self.assertEqual(drift.fleet_edge(), SHA)
            row['digest'] = DIGEST
            with self.assertRaisesRegex(ValueError, 'digest'):
                drift.fleet_edge()

    def test_exact_run_and_kernel_repository(self):
        repo = 'fedora-aurora'
        run = dict(id=123, head_branch='main', conclusion='success', head_sha=SHA,
                   head_repository=dict(full_name='aurora-silicon/' + repo),
                   path='.github/workflows/images.yml')
        with tempfile.TemporaryDirectory() as folder, patch.object(drift, 'PROFILES', Path(folder)), \
                patch.object(drift, 'api', return_value=run), patch.object(drift, 'raw') as raw:
            def pin():
                return drift.image_pin(repo, PROFILE, 123)
            with self.assertRaises(ValueError):
                drift.image_pin(repo, PROFILE, 124)
            for url, commit in [('unknown', SHA), (drift.LINUX, 'main')]:
                raw.return_value = json.dumps({'kernel-aurora': dict(repository=url, commit=commit)})
                with self.assertRaises(ValueError):
                    pin()
            raw.return_value = json.dumps({'kernel-aurora': dict(repository=drift.LINUX, commit=SHA)})
            self.assertEqual(pin(), SHA)
            raw.assert_called_with(repo, SHA, 'sources.json')

    def test_no_naive_timestamps(self):
        for value in ('2026-12-01T00:00:00', 'not a date'):
            with patch.object(drift, 'api', return_value=dict(sha=SHA, commit=dict(committer=dict(date=value)))):
                with self.assertRaises(ValueError):
                    drift.kernel(SHA)

    def test_metadata_url_and_bytes(self):
        url = ('https://github.com/aurora-silicon/fedora-aurora/releases/download/'
               'payload-fedora-gnome-123/installer-data-fedora-gnome.json')
        data = json.dumps(dict(os_list=[dict(installation_profile=PROFILE,
                                             aurora_stage1=dict(qualified_machines={}))])).encode()
        with patch.dict(drift.FEEDS, fetch=lambda *args: data):
            for source, expected in [(url, DIGEST), (url.replace('123', '124'), digest(data))]:
                with self.assertRaises(ValueError):
                    drift.metadata('fedora-aurora', PROFILE, 123, source, expected)
            self.assertEqual(drift.metadata('fedora-aurora', PROFILE, 123, url, digest(data)), {})

    def test_alias_and_qualified_edge(self):
        catalog = dict(models=[MODEL], edgeQualification=dict(imageRunID=123, linux=dict(revision=SHA)))
        machines = {'j616sap': ['27.2']}
        with patch.dict(drift.FEEDS, fetch=lambda *args: b''), \
                patch.object(drift, 'envelope', return_value=catalog) as verify, \
                patch.object(drift, 'metadata', return_value=machines), \
                patch.object(drift, 'gpu', return_value=set()), \
                patch.object(drift, 'kernel', return_value=(SHA, NOW)), \
                patch.object(drift, 'image_pin', return_value=SHA) as pin:
            self.assertEqual(drift.inspect(PROFILE, 'edge', BASE)['missing'], ['j616s'])
            self.assertEqual(verify.call_args.args[-1], 'testing')
            machines['j616sap'] = ['26.1']
            self.assertFalse(drift.inspect(PROFILE, 'edge-alpha', BASE)['failures'])
            self.assertEqual(verify.call_args.args[-1], 'edge')
            pin.assert_called_once()
            catalog['edgeQualification']['imageRunID'] = 124
            with self.assertRaises(ValueError):
                drift.inspect(PROFILE, 'edge-alpha', BASE)

    def test_endpoint_failure_does_not_hide_other_images(self):
        with patch.object(drift, 'fleet_edge', return_value=SHA), \
                patch.object(drift, 'kernel', return_value=(SHA, NOW)), \
                patch.object(drift, 'raw', return_value=b't6040-j616s.dtb'), \
                patch.object(drift, 'gpu', return_value=drift.KNOWN), \
                patch.object(drift, 'inspect', side_effect=OSError('private error')):
            result = drift.report()
            self.assertFalse(result['ok'])
            self.assertEqual(len(result['failures']), len(drift.audited_inputs()))
            self.assertIn('ubuntu-gnome/testing', [f['image'] for f in result['failures']])
            self.assertIn('ubuntu-minimal/testing', [f['image'] for f in result['failures']])
            self.assertNotIn('ubuntu-kde/testing', [f['image'] for f in result['failures']])
            self.assertNotIn('private error', json.dumps(result))

    def test_ubuntu_profiles_and_optional_edge_alpha_discovery(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for profile in ('ubuntu-gnome', 'ubuntu-minimal', 'fedora-gnome'):
                for ch in ('testing', 'edge'):
                    p = root / profile / 'channels' / ch / 'catalog.signed.json'
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text('{}')
            with patch.object(drift, 'PROFILES', root):
                without_alpha = drift.audited_inputs()
                self.assertIn(('ubuntu-gnome', 'testing'), without_alpha)
                self.assertIn(('ubuntu-gnome', 'edge'), without_alpha)
                self.assertIn(('ubuntu-minimal', 'testing'), without_alpha)
                self.assertNotIn(('ubuntu-gnome', 'edge-alpha'), without_alpha)
                self.assertNotIn(('ubuntu-kde', 'testing'), without_alpha)
                alpha = root / 'ubuntu-gnome/channels/edge-alpha/catalog.signed.json'
                alpha.parent.mkdir(parents=True, exist_ok=True)
                alpha.write_text('{}')
                self.assertIn(('ubuntu-gnome', 'edge-alpha'), drift.audited_inputs())

    def test_baseline_failure_produces_relay_summary(self):
        with patch.object(drift, 'fleet_edge', side_effect=subprocess.CalledProcessError(1, ['gh'])):
            report = drift.report()
            self.assertFalse(report['ok'])
            self.assertEqual(report['failures'][0]['image'], 'baseline')


class PackageTests(unittest.TestCase):
    release = '7.3.0-' + SHA[:12] + '-123.1-aurora-edge'

    def test_root_compatible_and_every_variant_must_match(self):
        mapping = {'j1': 't1', 'j2': 't1', 'j3': 't1', 'j4': 't1', 'j5': 't2'}
        trees = {'other.dtb': b'a', 'j3.dtb': b'b', 'unrelated.dtb': b'c',
                 'base.dtb': b'd', 'variant.dtb': b'e'}
        valid = dict(compatible=['apple,agx-t1', 'apple,agx-g1'], status=['disabled'])
        wrong = dict(compatible=['apple,agx-g10'], status=[])
        with patch.object(package, 'device_tree', side_effect=[
                (['apple,j1'], [valid]), (['apple,j2'], []), (['apple,j4'], [wrong]),
                (['apple,j4'], [valid]), (['apple,j5'], [valid])]):
            rows = package.compare(mapping, mapping, {'t1'}, trees, {'apple,agx-g1'})
        self.assertTrue(rows['j1']['all_matched'])
        self.assertEqual(rows['j1']['variants']['other.dtb']['gpu'][0]['status'], ['disabled'])
        self.assertFalse(rows['j2']['all_matched'])
        self.assertFalse(rows['j3']['variants'])
        self.assertFalse(rows['j3']['all_matched'])
        self.assertFalse(rows['j4']['all_matched'])
        self.assertTrue(rows['j5']['all_matched'])
        self.assertFalse(rows['j5']['profile'])

    def test_kit_checksums_and_source_revision(self):
        with tempfile.TemporaryDirectory() as d:
            kit = Path(d)
            files = {'source.commit': SHA, 'kernel.release': self.release,
                     f'dtbs-{self.release}.tar.zst': 'trees', f'modules-{self.release}.tar.zst': 'modules'}
            for name, text in files.items():
                (kit / name).write_text(text)
            (kit / 'SHA256SUMS').write_text(''.join(
                f'{hashlib.sha256(text.encode()).hexdigest()}  {name}\n' for name, text in files.items()))
            self.assertEqual(package.archives(kit)[:2], (SHA, self.release))
            (kit / f'dtbs-{self.release}.tar.zst').write_bytes(b'other')
            with self.assertRaises(ValueError):
                package.archives(kit)
        with self.assertRaises(ValueError):
            package.validate_release('b' * 40, self.release)

    def test_only_exact_of_module_aliases_for_same_release(self):
        name = f'lib/modules/{self.release}/kernel/drivers/gpu/drm/asahi/aurora.ko'
        aliases = 'of:N*T*Capple,agx-t123C*\nof:N*T*Capple,agx-t123\npci:apple,agx-t12\n'
        with patch.object(package, 'members', return_value={name: b'ko'}), \
                patch.object(subprocess, 'check_output', side_effect=[self.release + ' SMP', aliases, 'other SMP']):
            found_aliases, digests = package.module_aliases(None, self.release)
            self.assertEqual(found_aliases, {'apple,agx-t123'})
            self.assertEqual(digests, {name: hashlib.sha256(b'ko').hexdigest()})
            with self.assertRaises(ValueError):
                package.module_aliases(None, self.release)

    def test_drm_aurora_only_module_aliases(self):
        name = f'usr/lib/modules/{self.release}/kernel/drivers/gpu/drm/aurora/drm_aurora.ko.zst'
        aliases = 'of:N*T*Capple,agx-t6040C*\nof:N*T*Capple,agx-t6050C*\n'
        def fake_members(_path, select):
            candidates = {
                name: b'drm-aurora-zst',
                f'usr/lib/modules/{self.release}/kernel/drivers/gpu/drm/other/other.ko.zst': b'other',
                'lib/modules/0.0.0-other/kernel/drivers/gpu/drm/aurora/drm_aurora.ko': b'wrong-release',
            }
            return {k: v for k, v in candidates.items() if select(k)}
        with patch.object(package, 'members', side_effect=fake_members), \
                patch.object(subprocess, 'check_output', side_effect=[self.release + ' SMP', aliases]) as modinfo:
            found_aliases, digests = package.module_aliases(None, self.release)
            self.assertEqual(found_aliases, {'apple,agx-t6040', 'apple,agx-t6050'})
            self.assertEqual(digests, {name: hashlib.sha256(b'drm-aurora-zst').hexdigest()})
            self.assertEqual(Path(modinfo.call_args_list[0].args[0][-1]).name, 'drm_aurora.ko.zst')

    def test_dual_aurora_and_drm_aurora_aliases_are_unioned(self):
        asahi = f'lib/modules/{self.release}/kernel/drivers/gpu/drm/asahi/aurora.ko.xz'
        aurora = f'lib/modules/{self.release}/kernel/drivers/gpu/drm/aurora/drm_aurora.ko.xz'
        asahi_aliases = 'of:N*T*Capple,agx-t8103C*\nof:N*T*Capple,agx-t6000C*\n'
        aurora_aliases = 'of:N*T*Capple,agx-t6040C*\nof:N*T*Capple,agx-t6050C*\nof:N*T*Capple,agx-t8152C*\n'
        def fake_members(_path, select):
            candidates = {asahi: b'asahi-ko', aurora: b'aurora-ko'}
            return {k: v for k, v in candidates.items() if select(k)}
        with patch.object(package, 'members', side_effect=fake_members), \
                patch.object(subprocess, 'check_output', side_effect=[
                    self.release + ' SMP', asahi_aliases,
                    self.release + ' SMP', aurora_aliases,
                ]):
            found_aliases, digests = package.module_aliases(None, self.release)
            self.assertEqual(found_aliases, {
                'apple,agx-t8103', 'apple,agx-t6000',
                'apple,agx-t6040', 'apple,agx-t6050', 'apple,agx-t8152',
            })
            self.assertEqual(digests, {
                asahi: hashlib.sha256(b'asahi-ko').hexdigest(),
                aurora: hashlib.sha256(b'aurora-ko').hexdigest(),
            })
        # A vermagic mismatch in the second module must still fail.
        with patch.object(package, 'members', side_effect=fake_members), \
                patch.object(subprocess, 'check_output', side_effect=[
                    self.release + ' SMP', asahi_aliases,
                    'other SMP',
                ]):
            with self.assertRaises(ValueError):
                package.module_aliases(None, self.release)
        # Duplicate variants of the same logical module must be rejected.
        dup = {
            f'lib/modules/{self.release}/kernel/drivers/gpu/drm/asahi/aurora.ko': b'a',
            f'lib/modules/{self.release}/kernel/drivers/gpu/drm/asahi/aurora.ko.zst': b'b',
        }
        with patch.object(package, 'members', return_value=dup), \
                patch.object(subprocess, 'check_output', side_effect=[self.release + ' SMP', asahi_aliases]):
            with self.assertRaises(ValueError):
                package.module_aliases(None, self.release)

    def test_separate_package_does_not_override_the_image_pin(self):
        image = dict(channel='testing', qualified=['j1'], kernel='b' * 40)
        result = dict(edge=SHA, images=[image], ok=True, failures=[])
        with patch.object(drift, 'fleet_package', return_value=dict(revision=SHA, unmatched=['j1'])) as run:
            drift.package_report(result, None)
            run.assert_called_once_with(SHA, {'j1'})
        self.assertFalse(result['ok'])
        self.assertEqual(result['images'][0]['kernel'], 'b' * 40)
        self.assertEqual(result['package']['revision'], SHA)

    def test_rolling_release_change_and_private_errors(self):
        data = dict(edge=SHA, images=[dict(channel='testing', qualified=['j1'])], ok=True, failures=[])
        with patch.object(drift, 'edge_asset', return_value=b'b' * 40):
            drift.package_report(data, None)
        self.assertFalse(data['ok'])
        with patch.object(package, 'inspect', side_effect=OSError('private')):
            drift.package_report(data, Path('.'))
        self.assertNotIn('private', json.dumps(data))
        self.assertEqual(len(data['failures']), 2)
