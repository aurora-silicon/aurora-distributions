import importlib.util
import json
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('adopt_set65', ROOT / 'scripts/adopt-set.py')
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


class AdoptSet65Tests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / 'keys').mkdir()
        for source, target in [('supported-models-58.json', 'supported-models.json'),
                               ('supported-models-65.json', 'supported-models-65.json')]:
            (self.root / 'keys' / target).write_bytes((ROOT / 'keys' / source).read_bytes())
        self.core = [{'repository': 'aurora-silicon/' + repository,
                      'tag': f'payload-{profile}-{desktop}-{index}-models65'}
                     for profile, repository in [('fedora', 'fedora-aurora'),
                                                 ('arch', 'alarm-aurora'), ('nixos', 'nixos-aurora')]
                     for index, desktop in enumerate(['minimal', 'kde', 'gnome'], 1)]
        self.items = self.core
        self.calls = []
        self.public_before = (self.root / 'keys/supported-models.json').read_bytes()
        self.installer = self.root / 'site/installer'
        self.profile = self.installer / 'Profiles/fedora-kde'
        (self.profile / 'channels/testing').mkdir(parents=True)
        self.root_before = json.dumps({'models': [{'installationProfile': 'fedora-kde'}]}).encode()
        (self.installer / 'catalog.json').write_bytes(self.root_before)
        status = []
        for item in self.items:
            _, family, desktop, run, _ = item['tag'].split('-')
            status.append({'profile': f'{family}-{desktop}', 'delivery': 'signed',
                           'run': f"https://github.com/{item['repository']}/actions/runs/{run}"})
        (self.installer / 'profile-builds.json').write_text(json.dumps({'profiles': status}))
        for name in ('catalog.json', 'catalog.json.sig', 'trust-root.ed25519.pub'):
            (self.profile / name).write_bytes(name.encode())
        (self.profile / 'channels/testing/catalog.signed.json').write_bytes(b'new KDE envelope')

    def fake_run(self, command, check):
        self.calls.append(command)
        self.assertTrue(check)
        manifest = json.loads((self.root / 'keys/supported-models.json').read_text())
        self.assertEqual(len(manifest['supported']), 65)

    def assert_rejected_before_manifest_change(self, items, message='complete nine-profile'):
        with self.assertRaisesRegex(ValueError, message):
            module.adopt_set(items, 'models65', self.root, self.fake_run)
        self.assertEqual((self.root / 'keys/supported-models.json').read_bytes(), self.public_before)
        self.assertFalse(self.calls)

    def test_complete_nine_profile_set_authenticates_every_delivery_and_keeps_root(self):
        module.adopt_set(self.items, 'models65', self.root, self.fake_run)
        self.assertEqual(len(self.calls), 10)
        self.assertEqual(self.calls[-2][-4:], ['--repository', self.items[-1]['repository'],
                                             '--tag', self.items[-1]['tag']])
        self.assertTrue(all(command[1].endswith('/scripts/adopt-delivery.py')
                            for command in self.calls[:-1]))
        self.assertTrue(self.calls[-1][-1].endswith('/scripts/verify-catalogs'))
        self.assertEqual((self.installer / 'catalog.json').read_bytes(), (self.profile / 'catalog.json').read_bytes())
        for channel in ('testing', 'edge'):
            self.assertEqual((self.installer / 'channels' / channel / 'catalog.signed.json').read_bytes(),
                             b'new KDE envelope')

    def test_partial_and_mixed_core_sets_are_refused(self):
        mixed = [dict(self.items[0], tag='payload-fedora-minimal-1')] + self.items[1:]
        for items in [self.items[:-1], mixed]:
            with self.subTest(items=items):
                self.assert_rejected_before_manifest_change(items)

    def _qa_receipt(self, items):
        """A real, passing 7-family first-boot QA receipt for `items`."""
        boards = {'M1': 'j316s', 'M2': 'j473', 'M3': 'j615', 'M4': 'j713', 'M5': 'k114s',
                  'A18 Pro': 'j700', 'M6': 'k114x'}
        families = {family: {'status': 'pass', 'lab': 'ryan-lab', 'board': board,
                             'evidence': f'https://example.invalid/{board}'}
                    for family, board in boards.items()}
        families['A18 Pro'].update({'display_driver': 'appledrm', 'backlight_sysfs': True,
                                    'external_dp': True, 'wifi': True, 'input': True,
                                    'speakers_granted': True})
        profiles = {}
        for item in items:
            _, family, desktop, *_ = item['tag'].split('-')
            profiles[f'{family}-{desktop}'] = {'repository': item['repository'], 'tag': item['tag'],
                                               'families': families}
        path = self.root / 'qa-receipt.json'
        path.write_text(json.dumps({'schema': 1, 'profiles': profiles}))
        return path

    def test_cli_accepts_models65_then_enforces_the_complete_set(self):
        receipt = self._qa_receipt(self.core[:-1])
        result = subprocess.run(
            [sys.executable, str(ROOT / 'scripts/adopt-set.py'), '--model-cohort', 'models65',
             '--qa-receipt', str(receipt), '--deliveries', json.dumps(self.core[:-1])],
            capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('65-model adoption requires the complete nine-profile variant set', result.stderr)
        self.assertNotIn('invalid choice', result.stderr)

    def test_duplicate_profile_and_duplicate_delivery_are_refused(self):
        items = [dict(item) for item in self.items]
        items[0] = dict(items[1], tag=items[1]['tag'].replace('-2-', '-123-'))
        self.assert_rejected_before_manifest_change(items)
        self.assert_rejected_before_manifest_change(self.items[:-1] + self.items[:1], 'duplicate delivery')

    def test_wrong_repository_cannot_supply_any_profile(self):
        for index, repository in [(0, 'aurora-silicon/nixos-aurora'),
                                  (8, 'aurora-silicon/alarm-aurora')]:
            with self.subTest(index=index):
                items = [dict(item) for item in self.items]
                items[index]['repository'] = repository
                self.assert_rejected_before_manifest_change(items)

    def test_all_variants_must_use_the_adopted_image_runs(self):
        items = [dict(self.items[0], tag='payload-fedora-minimal-999-models65')] + self.items[1:]
        self.assert_rejected_before_manifest_change(items, 'currently adopted image runs')

    def test_malformed_and_zero_image_run_tags_are_refused(self):
        for index, tag in [(0, 'payload-fedora-minimal-0-models65'),
                           (8, 'payload-nixos-gnome-3-models65\n')]:
            with self.subTest(tag=tag):
                items = [dict(item) for item in self.items]
                items[index]['tag'] = tag
                self.assert_rejected_before_manifest_change(items)

    def test_nonstring_fields_are_refused_before_manifest_change(self):
        for field in ['repository', 'tag']:
            with self.subTest(field=field):
                items = [dict(item) for item in self.items]
                items[8][field] = ['unhashable']
                self.assert_rejected_before_manifest_change(items, 'invalid delivery set')

    def test_workflow_retains_the_models65_cli_choice(self):
        workflow = (ROOT / '.github/workflows/adopt-set.yml').read_text()
        self.assertIn('options: [current, models58, models65]', workflow)

    def test_missing_old_caution_is_refused_before_adoption(self):
        path = self.root / 'keys/supported-models-65.json'
        manifest = json.loads(path.read_text())
        manifest['stage1_caution'].pop('apple,j813')
        path.write_text(json.dumps(manifest))
        self.assert_rejected_before_manifest_change(self.items, 'drops an existing')

    def test_incomplete_site_backup_leaves_manifest_and_catalog_untouched(self):
        def fail_backup(source, destination, **kwargs):
            destination.mkdir()
            (destination / 'partial').write_bytes(b'incomplete')
            raise OSError('site backup failed')

        with patch.object(module.shutil, 'copytree', side_effect=fail_backup):
            with self.assertRaisesRegex(OSError, 'site backup failed'):
                module.adopt_set(self.items, 'models65', self.root, self.fake_run)
        self.assertFalse(self.calls)
        self.assertEqual((self.installer / 'catalog.json').read_bytes(), self.root_before)
        self.assertEqual((self.root / 'keys/supported-models.json').read_bytes(), self.public_before)

    def test_partial_manifest_copy_rolls_back_before_first_delivery(self):
        copyfile = module.shutil.copyfile

        def fail_copy(source, destination, **kwargs):
            if destination != self.root / 'keys/supported-models.json':
                return copyfile(source, destination, **kwargs)
            destination.write_bytes(b'incomplete')
            raise OSError('manifest copy failed')

        with patch.object(module.shutil, 'copyfile', side_effect=fail_copy):
            with self.assertRaisesRegex(OSError, 'manifest copy failed'):
                module.adopt_set(self.items, 'models65', self.root, self.fake_run)
        self.assertFalse(self.calls)
        self.assertEqual((self.root / 'keys/supported-models.json').read_bytes(), self.public_before)
        self.assertEqual((self.installer / 'catalog.json').read_bytes(), self.root_before)

    def test_failed_delivery_authentication_prevents_final_catalog_gate(self):
        def failed(command, check):
            self.fake_run(command, check)
            if self.items[-1]['tag'] in command:
                raise subprocess.CalledProcessError(1, command)
        with self.assertRaises(subprocess.CalledProcessError):
            module.adopt_set(self.items, 'models65', self.root, failed)
        self.assertEqual(len(self.calls), 9)
        self.assertTrue(all('adopt-delivery.py' in command[1] for command in self.calls))
        self.assertEqual((self.installer / 'catalog.json').read_bytes(), self.root_before)
        self.assertEqual((self.root / 'keys/supported-models.json').read_bytes(), self.public_before)


if __name__ == '__main__':
    unittest.main()
