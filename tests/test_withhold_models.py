"""Holding Macs back: only their rows change, in every served Beta and Testing copy."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('withhold_models', ROOT/'scripts/withhold-models.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
rc = module.rc

HELD = {'apple,j414s', 'apple,j416s'}
BOARDS = ('j313', 'j414s', 'j416s')


class WithholdModelsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.key = self.new_key('key.pem')
        public = subprocess.check_output(['openssl', 'pkey', '-in', str(self.key), '-pubout', '-outform', 'DER'])[-32:]
        patcher = patch.object(rc, 'pinned_public', return_value=public)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.site = self.root/'installer'
        self.signed = self.root/'signed.json'
        testing, beta = self.catalog('testing', 100), self.catalog('rc', 200)
        profile = self.site/'Profiles/fedora-gnome'
        self.write(self.site, testing, envelope=False)
        self.write(profile, testing, envelope=False)
        for lane in ('testing', 'edge'):
            self.write(self.site/'channels'/lane, testing, plain=False)
            self.write(profile/'channels'/lane, testing, plain=False)
        for directory in (self.site, profile):
            self.write(directory/'channels/rc', beta)
            self.write(directory/'channels/stable', {**self.catalog('stable', 5), 'models': []})
        (profile/'release.json').write_text('{}')

    def new_key(self, name):
        path = self.root/name
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(path)], check=True)
        return path

    def catalog(self, channel, sequence):
        return {'schemaVersion': 5, 'sequence': sequence, 'issuedAt': '2026-12-21T00:00:00Z', 'channel': channel,
                'models': [{'deviceIdentifier': 'apple,' + board, 'status': 'enabled', 'payloadDigest': board}
                           for board in BOARDS]}

    def envelope(self, catalog, key=None):
        raw = (json.dumps(catalog, indent=2) + '\n').encode()
        plain, detached = self.root/'to-sign', self.root/'sig'
        plain.write_bytes(raw)
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(key or self.key), '-rawin',
                        '-in', str(plain), '-out', str(detached)], check=True)
        return raw, detached.read_bytes()

    def write(self, directory, catalog, plain=True, envelope=True):
        directory.mkdir(parents=True, exist_ok=True)
        raw, signature = self.envelope(catalog)
        if envelope:
            (directory/'catalog.signed.json').write_bytes(rc.envelope_bytes(raw, signature))
        if plain:
            (directory/'catalog.json').write_bytes(raw)
            (directory/'catalog.json.sig').write_bytes(signature)

    def tree(self):
        return {str(path.relative_to(self.site)): path.read_bytes()
                for path in self.site.rglob('*') if path.is_file()}

    def refused(self, message, function, *arguments):
        before = self.tree()
        with self.assertRaisesRegex(ValueError, message):
            function(*arguments)
        self.assertEqual(self.tree(), before)

    def test_every_copy_holds_only_the_named_macs(self):
        before = self.tree()
        module.sign(self.site, HELD, self.key, self.signed, now=1000)
        self.assertEqual(self.tree(), before)
        module.apply(self.site, HELD, self.signed)
        after = self.tree()
        self.assertEqual(set(after), set(before))
        changed = {name for name in after if after[name] != before[name]}
        self.assertEqual(changed, {name for name in before if 'stable' not in name and 'catalog' in name})
        served = module.served(self.site, rc.pinned_public())
        self.assertEqual(sorted(len(paths) for _, paths in served.values()), [4, 6])
        for catalog, _ in served.values():
            old = self.catalog(catalog['channel'], 1000)
            for row in old['models'][1:]:
                row['status'] = 'disabled'
            self.assertEqual({**catalog, 'issuedAt': old['issuedAt']}, old)

    def test_named_profiles_hold_only_their_own_images(self):
        kde = {**self.catalog('testing', 300)}
        kde['models'] = [{**row, 'installationProfile': 'arch-kde'} for row in kde['models']]
        self.write(self.site/'Profiles/arch-kde', kde, envelope=False)
        self.write(self.site/'Profiles/arch-kde/channels/testing', kde, plain=False)
        before = self.tree()
        self.refused('no such served profile: arch-gnome', module.sign, self.site, HELD, self.key,
                     self.root/'none.json', 1000, ['arch-gnome'])
        module.sign(self.site, HELD, self.key, self.signed, now=1000, profiles=['arch-kde'])
        self.refused('other catalogs', module.apply, self.site, HELD, self.signed)
        module.apply(self.site, HELD, self.signed, profiles=['arch-kde'])
        after = self.tree()
        self.assertEqual({name for name in after if after[name] != before[name]},
                         {'Profiles/arch-kde/catalog.json', 'Profiles/arch-kde/catalog.json.sig',
                          'Profiles/arch-kde/channels/testing/catalog.signed.json'})

    def test_a_mac_off_the_list_is_offered_the_same_images_again(self):
        holds = self.root/'held.json'
        holds.write_text(json.dumps({'apple,j416s': {'reason': 'does not start', 'fixed_profiles': ['arch-kde']}}))
        original = {digest: catalog for digest, (catalog, _) in
                    module.served(self.site, rc.pinned_public()).items()}
        back = {'offer': True, 'held_file': holds}
        with self.assertRaisesRegex(ValueError, 'holds back these Macs'):
            module.sign(self.site, HELD, self.key, self.root/'none.json', **back)
        module.sign(self.site, HELD, self.key, self.signed, now=1000)
        module.apply(self.site, HELD, self.signed)
        before = self.tree()
        # The list still holds one of the two, so neither comes back.
        with self.assertRaisesRegex(ValueError, 'still holds back apple,j416s/None'):
            module.sign(self.site, HELD, self.key, self.root/'none.json', **back)
        self.assertFalse((self.root/'none.json').exists())
        free, again = {'apple,j414s'}, self.root/'again.json'
        module.sign(self.site, free, self.key, again, now=2000, **back)
        # Signed to offer, it can't be applied as a hold, or for another Mac.
        for models, options in ((free, {}), (HELD, back)):
            with self.assertRaises(ValueError):
                module.apply(self.site, models, again, **options)
        self.assertEqual(self.tree(), before)
        module.apply(self.site, free, again, **back)
        served = module.served(self.site, rc.pinned_public())
        self.assertEqual(len(served), len(original))
        for catalog, _ in served.values():
            self.assertEqual({row['deviceIdentifier']: row['status'] for row in catalog['models']},
                             {'apple,j313': 'enabled', 'apple,j414s': 'enabled', 'apple,j416s': 'disabled'})
            old = next(value for value in original.values() if value['channel'] == catalog['channel'])
            self.assertEqual([{**row, 'status': 'enabled'} for row in catalog['models']], old['models'])
            self.assertGreater(catalog['sequence'], 1000)

    def test_the_neo_returns_to_testing_first_and_to_beta_with_both_halves_passed(self):
        neo, holds, record = {'apple,j700'}, self.root/'held.json', self.site/'rc-promotion.json'
        for lane, sequence in (('testing', 300), ('rc', 400)):
            catalog = self.catalog(lane, sequence)
            catalog['models'] = [{**row, 'installationProfile': 'fedora-gnome', 'payloadDigest': 'sha256:' + '2'*64}
                                 for row in catalog['models'] + [{'deviceIdentifier': 'apple,j700', 'status': 'enabled'}]]
            for directory in (self.site, self.site/'Profiles/fedora-gnome'):
                self.write(directory/'channels'/lane, catalog)
                if lane == 'testing':
                    self.write(directory, catalog, envelope=False)
                    self.write(directory/'channels/edge', catalog, plain=False)
        record.write_text(json.dumps({'schema': 1, 'channel': 'rc', 'profiles': {'fedora-gnome': {'neo_tested': False}}}))
        holds.write_text('{}')

        def status(channel):
            return {row['status'] for catalog, _ in module.served(self.site, rc.pinned_public()).values()
                    if catalog['channel'] == channel for row in catalog['models']
                    if row['deviceIdentifier'] == 'apple,j700'}

        self.refused('did not pass on both halves of it: fedora-gnome', module.check, self.site, holds)
        module.sign(self.site, neo, self.key, self.signed, now=1000)
        module.apply(self.site, neo, self.signed)
        module.check(self.site, holds)
        back = {'offer': True, 'held_file': holds}
        with self.assertRaisesRegex(ValueError, 'on its own'):
            module.sign(self.site, neo | {'apple,j313'}, self.key, self.root/'none.json', **back)
        testing = self.root/'testing.json'
        module.sign(self.site, neo, self.key, testing, now=2000, **back)
        module.apply(self.site, neo, testing, **back)
        self.assertEqual((status('testing'), status('rc')), ({'enabled'}, {'disabled'}))
        module.check(self.site, holds)
        gate = module.require_both_neos.__globals__
        half = {'status': 'pass', 'lab': 'dj-lab', 'payload_tag': 'payload-fedora-gnome-1', 'payload_sha256': '2'*64,
                **dict.fromkeys(gate['NEO_HALF_FACTS'], 'x'), **dict.fromkeys(gate['NEO_HALF_CHECKS'], True)}
        qa, beta = self.root/'qa.json', self.root/'beta.json'
        for change in ({'wifi': False}, {'payload_sha256': '3'*64}, {}):
            qa.write_text(json.dumps({'schema': 1, 'profiles': {'fedora-gnome': {'tag': 'payload-fedora-gnome-1'}},
                                      'neo': {'encoder-0': half, 'encoder-1': {**half, **change}}}))
            if change:
                with self.assertRaisesRegex(ValueError, 'encoder-1'):
                    module.sign(self.site, neo, self.key, beta, qa_receipt=qa, **back)
        module.sign(self.site, neo, self.key, beta, now=3000, qa_receipt=qa, **back)
        self.refused('other catalogs|no served', module.apply, self.site, neo, beta, None, True, holds)
        module.apply(self.site, neo, beta, qa_receipt=qa, **back)
        self.assertEqual((status('testing'), status('rc')), ({'enabled'}, {'enabled'}))
        module.check(self.site, holds)

    def test_an_old_clock_still_advances_and_a_second_run_has_nothing_to_do(self):
        module.sign(self.site, HELD, self.key, self.signed, now=1)
        module.apply(self.site, HELD, self.signed)
        self.assertEqual(sorted(catalog['sequence'] for catalog, _ in
                                module.served(self.site, rc.pinned_public()).values()), [101, 201])
        self.refused('no served', module.sign, self.site, HELD, self.key, self.root/'again.json')

    def test_refuses_unknown_macs_every_mac_and_another_key(self):
        output = self.root/'none.json'
        self.refused('does not list', module.sign, self.site, {'apple,j414s', 'apple,j999'}, self.key, output)
        self.refused('every Mac', module.sign, self.site, {'apple,' + board for board in BOARDS}, self.key, output)
        self.refused('pinned root', module.sign, self.site, HELD, self.new_key('other.pem'), output)
        self.assertFalse(output.exists())
        for text in ('', 'j414s', 'apple,j414s apple,j414s', 'apple,../x'):
            with self.assertRaises(ValueError):
                module.requested(text)

    def test_the_site_is_refused_while_a_held_mac_is_offered(self):
        holds = self.root/'held.json'

        def write(**changes):
            holds.write_text(json.dumps({'apple,j414s': {'reason': 'does not start', 'fixed_profiles': [], **changes}}))

        write()
        self.refused(r'withhold-models.yml for apple,j414s: apple,j414s/None/rc, apple,j414s/None/testing',
                     module.check, self.site, holds)
        module.sign(self.site, HELD, self.key, self.signed, now=1000)
        module.apply(self.site, HELD, self.signed)
        module.check(self.site, holds)
        # A new image switches the Mac on again; only a fixed profile may.
        fresh = self.catalog('testing', 2000)
        fresh['models'] = [{**row, 'installationProfile': 'arch-kde'} for row in fresh['models']]
        self.write(self.site/'Profiles/arch-kde/channels/testing', fresh, plain=False)
        self.refused('apple,j414s/arch-kde/testing', module.check, self.site, holds)
        write(fixed_profiles=['arch-kde'])
        module.check(self.site, holds)
        for bad in ({'reason': ''}, {'fixed_profiles': 'arch-kde'}, {'until': 'soon'}):
            write(**bad)
            self.refused('a hold needs', module.check, self.site, holds)

    def test_the_committed_holds_are_kept_and_checked_before_publishing(self):
        supported = json.loads((ROOT/'keys/supported-models.json').read_text())['supported']
        self.assertLessEqual(set(json.loads((ROOT/'keys/held-models.json').read_text())), set(supported))
        pages = (ROOT/'.github/workflows/pages.yml').read_text()
        self.assertLess(pages.index('withhold-models.py check'), pages.index('upload-pages-artifact'))

    def test_a_whole_image_is_held_only_when_asked_for_by_name(self):
        kde = self.catalog('testing', 300)
        kde['models'] = [{**row, 'installationProfile': 'arch-kde'} for row in kde['models']]
        self.write(self.site/'Profiles/arch-kde', kde, envelope=False)
        everyone, before = {'apple,' + board for board in BOARDS}, self.tree()
        for options in ({}, {'profiles': ['arch-kde'], 'offer': True}):
            with self.assertRaisesRegex(ValueError, 'needs its profile by name'):
                module.sign(self.site, everyone, self.key, self.root/'none.json', whole=True, **options)
        with self.assertRaisesRegex(ValueError, 'every Mac'):
            module.sign(self.site, everyone, self.key, self.root/'none.json', profiles=['arch-kde'])
        module.sign(self.site, everyone, self.key, self.signed, now=1000, profiles=['arch-kde'], whole=True)
        with self.assertRaisesRegex(ValueError, 'every Mac'):
            module.apply(self.site, everyone, self.signed, profiles=['arch-kde'])
        self.assertEqual(self.tree(), before)
        module.apply(self.site, everyone, self.signed, profiles=['arch-kde'], whole=True)
        after = self.tree()
        self.assertEqual({name for name in after if after[name] != before[name]},
                         {'Profiles/arch-kde/catalog.json', 'Profiles/arch-kde/catalog.json.sig'})
        held = json.loads(after['Profiles/arch-kde/catalog.json'])
        self.assertEqual({row['status'] for row in held['models']}, {'disabled'})
        module.sign(self.site, everyone, self.key, self.root/'back.json', now=2000, profiles=['arch-kde'], offer=True)
        module.apply(self.site, everyone, self.root/'back.json', profiles=['arch-kde'], offer=True)
        back = json.loads((self.site/'Profiles/arch-kde/catalog.json').read_text())
        self.assertEqual(back['models'], kde['models'])

    def test_apply_refuses_any_other_change(self):
        module.sign(self.site, HELD, self.key, self.signed, now=1000)
        good = json.loads(self.signed.read_text())
        digest = sorted(good)[0]
        catalog = module.served(self.site, rc.pinned_public())[digest][0]
        held = module.held(catalog, HELD, 1000, '2026-12-22T00:00:00Z')

        def attempt(message, new, key=None):
            raw, signature = self.envelope(new, key)
            self.signed.write_text(json.dumps({**good, digest: json.loads(rc.envelope_bytes(raw, signature))}))
            self.refused(message, module.apply, self.site, HELD, self.signed)

        attempt('more than the named', {**held, 'models': held['models'][1:]})
        attempt('more than the named', {**held, 'installer': {}})
        attempt('does not advance', {**held, 'sequence': catalog['sequence']})
        self.signed.write_text(json.dumps({digest: good[digest]}))
        self.refused('other catalogs', module.apply, self.site, HELD, self.signed)
        raw, signature = self.envelope(held, self.new_key('other.pem'))
        self.signed.write_text(json.dumps({**good, digest: json.loads(rc.envelope_bytes(raw, signature))}))
        before = self.tree()
        with self.assertRaises(subprocess.CalledProcessError):
            module.apply(self.site, HELD, self.signed)
        self.assertEqual(self.tree(), before)


if __name__ == '__main__':
    unittest.main()
