import importlib.util
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('nightly_collect', ROOT / 'scripts/nightly-collect.py')
collector = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(collector)
sys.path.insert(0, str(ROOT / 'scripts'))
from firstboot_qa_gate import NEO_HALF_CHECKS, NEO_HALF_FACTS, NEO_HALVES, NEO_REQUIRED_BOOLEANS, REQUIRED_CHIP_FAMILIES  # noqa: E402


class NightlyCollectTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def receipt(self, name, *tags, status='pass', neo_halves=2):
        record = {'status': status, 'lab': 'ryan-lab', 'board': 'test', 'evidence': 'test'}
        neo = dict(record, display_driver='appledrm', **dict.fromkeys(NEO_REQUIRED_BOOLEANS, True))
        profiles = {}
        for tag in tags:
            profile = tag.removeprefix('payload-').rsplit('-', 1)[0]
            profiles[profile] = {
                'repository': collector.repository(profile), 'tag': tag,
                'families': {family: neo if family == 'A18 Pro' else record
                             for family in REQUIRED_CHIP_FAMILIES}}
        path = self.root / name
        half = {'status': 'pass', 'lab': 'dj-lab', 'payload_tag': tags[0], 'payload_sha256': '2'*64,
                **dict.fromkeys(NEO_HALF_FACTS, 'test'), **dict.fromkeys(NEO_HALF_CHECKS, True)}
        path.write_text(json.dumps({'schema': 1, 'profiles': profiles,
                                    'neo': dict.fromkeys(NEO_HALVES[:neo_halves], half)}))
        return path

    def collect(self, adopted, *tags, receipts=(), draft=()):
        releases = {}
        for tag in tags:
            repo = collector.repository(tag.removeprefix('payload-'))
            releases.setdefault(repo, []).append({'tagName': tag, 'isDraft': tag in draft})
        groups, untested = collector.collect(adopted, releases, list(receipts))
        return [(path.name, [item['tag'] for item in items]) for path, items in groups], untested

    def test_collects_only_newer_plain_published_payloads_grouped_by_receipt(self):
        tags = ('payload-arch-kde-150', 'payload-arch-kde-170', 'payload-arch-kde-160-stage1b23',
                'payload-arch-kde-90', 'payload-debian-kde-200', 'payload-debian-gnome-210',
                'payload-debian-kde-210')
        receipts = [self.receipt('a.json', 'payload-arch-kde-150'),
                    self.receipt('b.json', 'payload-debian-gnome-210', 'payload-debian-kde-210')]
        self.assertEqual(
            self.collect({'arch-kde': 100, 'debian-kde': 200, 'debian-gnome': 200}, *tags,
                         receipts=receipts, draft=('payload-arch-kde-170',)),
            ([('a.json', ['payload-arch-kde-150']),
              ('b.json', ['payload-debian-gnome-210', 'payload-debian-kde-210'])], []))

    def test_untested_payloads_are_reported_and_an_older_tested_one_is_used(self):
        receipts = [self.receipt('bad.json', 'payload-arch-kde-170', status='fail'),
                    self.receipt('good.json', 'payload-arch-kde-150')]
        tags = ('payload-arch-kde-150', 'payload-arch-kde-170')
        self.assertEqual(self.collect({'arch-kde': 100}, *tags, receipts=receipts),
                         ([('good.json', ['payload-arch-kde-150'])], ['payload-arch-kde-170']))
        self.assertEqual(self.collect({'arch-kde': 100}, *tags),
                         ([], ['payload-arch-kde-170', 'payload-arch-kde-150']))

    def test_a_payload_is_untested_until_both_neo_halves_passed(self):
        tag = 'payload-arch-kde-150'
        receipts = [self.receipt('one.json', tag, neo_halves=1)]
        held = self.root/'held.json'
        for holds, expected in (({}, ([], [tag])),
                                ({'apple,j700': {'reason': 'x', 'fixed_profiles': ['arch-kde']}}, ([], [tag])),
                                ({'apple,j700': {'reason': 'x', 'fixed_profiles': []}}, ([('one.json', [tag])], []))):
            held.write_text(json.dumps(holds))
            with self.subTest(holds=holds), patch.object(collector, 'HELD_LIST', held):
                self.assertEqual(self.collect({'arch-kde': 100}, tag, receipts=receipts), expected)

    def test_excluded_payloads_are_never_collected_even_with_a_receipt(self):
        fixed = 'payload-omarchy-hyprland-50800000000'
        tags = sorted(collector.EXCLUDED_PAYLOADS) + [fixed]
        receipts = [self.receipt(f'{tag}.json', tag) for tag in tags]
        self.assertEqual(self.collect({'omarchy-hyprland': 1}, *tags[:-1], receipts=receipts), ([], []))
        self.assertEqual(self.collect({'omarchy-hyprland': 1}, *tags, receipts=receipts),
                         ([(f'{fixed}.json', [fixed])], []))

    def test_every_adopted_profile_maps_to_a_repository(self):
        builds = json.loads((ROOT / 'site/installer/profile-builds.json').read_text())
        for profile in collector.adopted_runs(builds):
            self.assertTrue(collector.repository(profile).startswith('aurora-silicon/'))

    def test_workflow_runs_daily_on_main_and_dispatches_adopt_set(self):
        text = (ROOT / '.github/workflows/nightly-adopt.yml').read_text()
        flow = yaml.load(text, Loader=yaml.BaseLoader)
        self.assertEqual(len(flow['on']['schedule']), 1)
        self.assertEqual(flow['jobs']['collect']['if'], "github.ref == 'refs/heads/main'")
        self.assertIn('gh workflow run adopt-set.yml', text)
        adopt = yaml.load((ROOT / '.github/workflows/adopt-set.yml').read_text(), Loader=yaml.BaseLoader)
        passed = set(re.findall(r'-f ([a-z-]+)=', text))
        for name, spec in adopt['on']['workflow_dispatch']['inputs'].items():
            if spec.get('required') == 'true':
                self.assertIn(name, passed)


if __name__ == '__main__':
    unittest.main()
