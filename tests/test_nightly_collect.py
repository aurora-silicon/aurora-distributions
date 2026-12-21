import importlib.util
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('nightly_collect', ROOT / 'scripts/nightly-collect.py')
collector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collector)


class NightlyCollectTests(unittest.TestCase):
    def test_collects_only_profiles_with_a_newer_plain_payload(self):
        adopted = collector.adopted_runs({'profiles': [
            {'profile': 'arch-kde', 'run': 'https://github.com/aurora-silicon/alarm-aurora/actions/runs/100'},
            {'profile': 'debian-kde', 'run': 'https://github.com/aurora-silicon/debian-aurora/actions/runs/200'},
            {'profile': 'nixos-kde', 'run': ''},
        ]})
        releases = {
            'aurora-silicon/alarm-aurora': [
                {'tagName': 'payload-arch-kde-150', 'isDraft': False},
                {'tagName': 'payload-arch-kde-170', 'isDraft': True},
                {'tagName': 'payload-arch-kde-160-stage1b23', 'isDraft': False},
                {'tagName': 'payload-arch-kde-90', 'isDraft': False},
            ],
            'aurora-silicon/debian-aurora': [{'tagName': 'payload-debian-kde-200', 'isDraft': False}],
            'aurora-silicon/nixos-aurora': [{'tagName': 'payload-nixos-kde-5', 'isDraft': False}],
        }
        self.assertEqual(collector.collect(adopted, releases), [
            {'repository': 'aurora-silicon/alarm-aurora', 'tag': 'payload-arch-kde-150'},
            {'repository': 'aurora-silicon/nixos-aurora', 'tag': 'payload-nixos-kde-5'},
        ])

    def test_never_collects_the_pre_102_omarchy_payloads(self):
        adopted = collector.adopted_runs({'profiles': [
            {'profile': 'omarchy-hyprland', 'run': 'https://github.com/aurora-silicon/omarchy-aurora/actions/runs/50652176328'},
        ]})
        releases = {'aurora-silicon/omarchy-aurora': [
            {'tagName': 'payload-omarchy-hyprland-50676678784', 'isDraft': False},
            {'tagName': 'payload-omarchy-hyprland-50677090612', 'isDraft': False},
        ]}
        self.assertEqual(collector.collect(adopted, releases), [])
        releases['aurora-silicon/omarchy-aurora'].append(
            {'tagName': 'payload-omarchy-hyprland-50679976983', 'isDraft': False})
        self.assertEqual(collector.collect(adopted, releases), [
            {'repository': 'aurora-silicon/omarchy-aurora', 'tag': 'payload-omarchy-hyprland-50679976983'},
        ])

    def test_never_collects_omarchy_payloads_with_the_cursor_regression(self):
        adopted = {'omarchy-hyprland': 50699553378}
        bad = [{'tagName': f'payload-omarchy-hyprland-{run}', 'isDraft': False}
               for run in (50732012260, 50796421007)]
        self.assertEqual(collector.collect(adopted, {'aurora-silicon/omarchy-aurora': bad}), [])
        fixed = {'tagName': 'payload-omarchy-hyprland-50800000000', 'isDraft': False}
        self.assertEqual(collector.collect(adopted, {'aurora-silicon/omarchy-aurora': bad + [fixed]}), [
            {'repository': 'aurora-silicon/omarchy-aurora', 'tag': fixed['tagName']}])

    def test_every_adopted_profile_maps_to_a_repository(self):
        import json
        builds = json.loads((ROOT / 'site/installer/profile-builds.json').read_text())
        for profile in collector.adopted_runs(builds):
            self.assertTrue(collector.repository(profile).startswith('aurora-silicon/'))

    def test_workflow_runs_daily_on_main_and_dispatches_adopt_set(self):
        text = (ROOT / '.github/workflows/nightly-adopt.yml').read_text()
        flow = yaml.load(text, Loader=yaml.BaseLoader)
        self.assertEqual(len(flow['on']['schedule']), 1)
        self.assertEqual(flow['jobs']['collect']['if'], "github.ref == 'refs/heads/main'")
        self.assertIn('gh workflow run adopt-set.yml', text)


if __name__ == '__main__':
    unittest.main()
