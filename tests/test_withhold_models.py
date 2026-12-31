"""Holding Macs back: only their rows change, in every served Beta and Testing copy."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from qa_fixtures import first_start, write_qa

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('withhold_models', ROOT/'scripts/withhold-models.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
rc = module.rc

HELD = {'apple,j414s', 'apple,j416s'}
BOARDS = ('j313', 'j414s', 'j416s')
PAYLOAD = {'testing': 'a' * 64, 'rc': 'b' * 64, 'stable': 'c' * 64}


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
                'models': [{'deviceIdentifier': 'apple,' + board, 'status': 'enabled',
                            'installationProfile': 'fedora-gnome', 'payloadDigest': 'sha256:' + PAYLOAD[channel]}
                           for board in BOARDS]}

    def receipt(self, channel, profile='fedora-gnome'):
        item = dict(repository='aurora-silicon/test', tag=f'payload-{profile}-42')
        return write_qa(self.root, [item], PAYLOAD[channel]).rename(self.root/f'{channel}-{profile}.json')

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

    def test_restoring_an_offer_requires_the_installer_digest_in_each_channel(self):
        for channel in ('testing', 'rc'):
            catalog = self.catalog(channel, 100)
            for model in catalog['models']:
                model['metadataDigest'] = 'sha256:' + 'd' * 64
            receipt = self.receipt(channel)
            paths = dict(testing_qa=None, rc_qa=None)
            paths[channel + '_qa'] = receipt
            with self.subTest(channel=channel), self.assertRaisesRegex(ValueError, 'metadata_sha256'):
                module.check_offer_qa([catalog], **paths)
            data = json.loads(receipt.read_bytes())
            proof = data['profiles']['fedora-gnome']['first_start']
            proof['metadata_sha256'] = 'd' * 64
            receipt.write_text(json.dumps(data))
            module.check_offer_qa([catalog], **paths)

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
        back = {'offer': True, 'held_file': holds, 'testing_qa': self.receipt('testing'), 'rc_qa': self.receipt('rc')}
        with self.assertRaisesRegex(ValueError, 'holds back these Macs'):
            module.sign(self.site, HELD, self.key, self.root/'none.json', **back)
        module.sign(self.site, HELD, self.key, self.signed, now=1000)
        module.apply(self.site, HELD, self.signed)
        before = self.tree()
        # The list still holds one of the two, so neither comes back.
        with self.assertRaisesRegex(ValueError, 'still holds back apple,j416s/fedora-gnome'):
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
            catalog['models'] = [{**row, 'installationProfile': 'fedora-gnome', 'payloadDigest': 'sha256:' + PAYLOAD[lane]}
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
        back = {'offer': True, 'held_file': holds, 'testing_qa': self.receipt('testing')}
        with self.assertRaisesRegex(ValueError, 'on its own'):
            module.sign(self.site, neo | {'apple,j313'}, self.key, self.root/'none.json', **back)
        testing = self.root/'testing.json'
        module.sign(self.site, neo, self.key, testing, now=2000, **back)
        module.apply(self.site, neo, testing, **back)
        self.assertEqual((status('testing'), status('rc')), ({'enabled'}, {'disabled'}))
        module.check(self.site, holds)
        gate = module.require_both_neos.__globals__
        half = {'status': 'pass', 'lab': 'dj-lab', 'payload_tag': 'payload-fedora-gnome-1', 'payload_sha256': PAYLOAD['rc'],
                **dict.fromkeys(gate['NEO_HALF_FACTS'], 'x'), **dict.fromkeys(gate['NEO_HALF_CHECKS'], True)}
        half.update(system_firmware='27.2', stub_firmware='27.2')
        qa, beta = self.root/'qa.json', self.root/'beta.json'
        back = {'offer': True, 'held_file': holds, 'rc_qa': self.receipt('rc')}
        for change in ({'wifi': False}, {'payload_sha256': '3'*64}, {'stub_firmware': 'unknown'}, {}):
            qa.write_text(json.dumps({'schema': 1, 'profiles': {'fedora-gnome': {'tag': 'payload-fedora-gnome-1'}},
                                      'neo': {'encoder-0': half, 'encoder-1': {**half, 'system_firmware': '27.3', **change}}}))
            if change:
                with self.assertRaisesRegex(ValueError, 'encoder-1'):
                    module.sign(self.site, neo, self.key, beta, qa_receipt=qa, **back)
        # Proof from both Neos is independent of this image's first-start rows.
        with self.assertRaisesRegex(ValueError, '--rc-qa'):
            module.sign(self.site, neo, self.key, beta, offer=True, held_file=holds, qa_receipt=qa)
        module.sign(self.site, neo, self.key, beta, now=3000, qa_receipt=qa, **back)
        with self.assertRaisesRegex(ValueError, '--rc-qa'):
            module.apply(self.site, neo, beta, offer=True, held_file=holds, qa_receipt=qa)
        self.assertEqual(status('rc'), {'disabled'})
        self.refused('other catalogs|no served', module.apply, self.site, neo, beta, None, True, holds)
        module.apply(self.site, neo, beta, qa_receipt=qa, **back)
        self.assertEqual((status('testing'), status('rc')), ({'enabled'}, {'enabled'}))
        profile = json.loads(record.read_bytes())['profiles']['fedora-gnome']
        self.assertEqual(profile['neo_payload_digest'], 'sha256:' + PAYLOAD['rc'])
        module.check(self.site, holds)
        data = json.loads(record.read_bytes())
        del data['profiles']['fedora-gnome']['neo_payload_digest']
        record.write_text(json.dumps(data))
        self.refused('did not pass on both halves', module.check, self.site, holds)

    def test_same_delivery_cannot_swap_cases_between_channels(self):
        testing = self.catalog('testing', 100)
        beta = dict(testing, channel='rc')
        qa, rc_qa = self.receipt('testing'), self.receipt('rc')
        data = json.loads(qa.read_bytes())
        proof = data['profiles']['fedora-gnome']['first_start']
        rows = proof['emulation']
        neo = [r for r in rows if r['board'] == 'j700']
        small, large = [r for r in rows if r['board'] == 'j713']
        # GPU-only variants can legitimately have identical trees.
        small['adt_sha256'] = large['adt_sha256']
        small['handoff_sha256'] = large['handoff_sha256']
        qa.write_text(json.dumps(data))
        rc_qa.write_text(json.dumps(data))
        module.check_offer_qa([testing, beta], qa, rc_qa)
        for left, right in ((neo[0], neo[1]), (neo[0], neo[2]), (small, large), (proof['lab'], rows[0])):
            left['log_sha256'], right['log_sha256'] = right['log_sha256'], left['log_sha256']
            rc_qa.write_text(json.dumps(data))
            module.check_offer_qa([beta], qa, rc_qa)
            for catalogs in ([testing, beta], [beta, testing]):
                with self.subTest(board=left['board'], first=catalogs[0]['channel']), self.assertRaisesRegex(
                        ValueError, 'different first-start measurements'):
                    module.check_offer_qa(catalogs, qa, rc_qa)
            left['log_sha256'], right['log_sha256'] = right['log_sha256'], left['log_sha256']

    def test_same_zip_with_different_installer_metadata_needs_new_logs(self):
        testing = self.catalog('testing', 100)
        beta = self.catalog('rc', 200)
        qa, rc_qa = self.receipt('testing'), self.receipt('rc')
        profile = 'fedora-gnome'
        payload = PAYLOAD['testing']
        for catalog, metadata, path in ((testing, 'd' * 64, qa), (beta, 'e' * 64, rc_qa)):
            for row in catalog['models']:
                row.update(payloadDigest='sha256:' + payload, metadataDigest='sha256:' + metadata)
            data = json.loads(path.read_bytes())
            data['profiles'][profile]['first_start'] = first_start(payload, metadata=metadata)
            path.write_text(json.dumps(data))
        proof = json.loads(qa.read_bytes())['profiles'][profile]['first_start']
        refreshed = json.loads(rc_qa.read_bytes())
        other = refreshed['profiles'][profile]['first_start']
        # Both receipts match their own catalog, including the unchanged ZIP.
        module.check_offer_qa([testing, beta], qa, rc_qa)
        for left, right in ((proof['lab'], other['lab']), (proof['emulation'][0], other['emulation'][0])):
            saved = right['log_sha256']
            right['log_sha256'] = left['log_sha256']
            rc_qa.write_text(json.dumps(refreshed))
            for catalogs in ([testing, beta], [beta, testing]):
                with self.subTest(board=right['board'], first=catalogs[0]['channel']), self.assertRaisesRegex(
                        ValueError, 'different installer metadata'):
                    module.check_offer_qa(catalogs, qa, rc_qa)
            right['log_sha256'] = saved

    def test_offer_checks_each_zip_even_when_the_catalog_input_is_an_iterator(self):
        testing = self.catalog('testing', 100)
        beta = self.catalog('rc', 200)
        qa, rc_qa = self.receipt('testing'), self.receipt('rc')
        # Identical images can use one receipt for both channels and aliases.
        same = dict(testing, channel='rc')
        module.check_offer_qa([testing, same, same], qa, qa)
        module.check_offer_qa([testing, beta], qa, rc_qa)
        proof = json.loads(rc_qa.read_bytes())
        lab = proof['profiles']['fedora-gnome']['first_start']['lab']
        lab['log_sha256'] = json.loads(qa.read_bytes())['profiles']['fedora-gnome']['first_start']['lab']['log_sha256']
        rc_qa.write_text(json.dumps(proof))
        for catalogs in ([testing, beta], iter([testing, beta])):
            with self.assertRaisesRegex(ValueError, 'across different ZIPs'):
                module.check_offer_qa(catalogs, qa, rc_qa)
        del proof['profiles']['fedora-gnome']['first_start']['lab']
        rc_qa.write_text(json.dumps(proof))
        with self.assertRaisesRegex(ValueError, 'first_start/lab'):
            module.check_offer_qa(iter([testing, beta]), qa, rc_qa)

    def test_offer_rechecks_separate_channel_receipts_before_any_write(self):
        module.sign(self.site, HELD, self.key, self.signed, now=1000)
        module.apply(self.site, HELD, self.signed)
        before = self.tree()
        output = self.root/'offer.json'
        testing, beta = self.receipt('testing'), self.receipt('rc')
        valid = dict(testing_qa=testing, rc_qa=beta)
        bad = self.receipt('rc', 'arch-kde')
        for action in ('sign', 'apply'):
            def offer(**options):
                if action == 'sign':
                    module.sign(self.site, HELD, self.key, output, offer=True, **options)
                else:
                    module.apply(self.site, HELD, output, offer=True, **options)

            for error, options in [
                ('--rc-qa', dict(testing_qa=testing)),
                ('--testing-qa', dict(rc_qa=beta)),
                ('differs from the signed catalog', dict(testing_qa=beta, rc_qa=beta)),
                ('differs from the signed catalog', dict(testing_qa=beta, rc_qa=testing)),
                ('rc/fedora-gnome: missing', dict(testing_qa=testing, rc_qa=bad)),
            ]:
                with self.subTest(action=action, error=error), self.assertRaisesRegex(ValueError, error):
                    offer(**options)
            original = testing.read_bytes()
            for field in ('lab', 'emulation'):
                partial = json.loads(original)
                del partial['profiles']['fedora-gnome']['first_start'][field]
                testing.write_text(json.dumps(partial))
                with self.subTest(action=action, field=field), self.assertRaisesRegex(ValueError, 'first_start'):
                    offer(**valid)
            testing.write_bytes(original)
            self.assertEqual(self.tree(), before)
            if action == 'sign':
                self.assertFalse(output.exists())
                offer(**valid)

    def test_reoffer_matches_the_release_even_after_resigning_a_held_beta(self):
        receipt = self.receipt('rc')
        catalog = self.catalog('rc', 300)
        source = 'https://github.com/aurora-silicon/test/releases/download/payload-fedora-gnome-42/os.zip'
        for row in catalog['models']:
            row['payloadArtifact'] = {'sourceURL': source}
        catalog['models'][1]['status'] = 'disabled'
        self.write(self.site/'channels/rc', catalog)
        before = self.tree()
        original = json.loads(receipt.read_bytes())
        entry = original['profiles']['fedora-gnome']
        # The Testing hash predates the new sequence, channel and hold state.
        entry['testing_catalog_sha256'] = 'f'*64
        for action in ('sign', 'apply'):
            def offer():
                if action == 'sign':
                    module.sign(self.site, HELD, self.key, self.signed, offer=True, rc_qa=receipt)
                else:
                    module.apply(self.site, HELD, self.signed, offer=True, rc_qa=receipt)
            for key, value in [('repository', 'other/test'), ('tag', 'payload-fedora-gnome-420')]:
                saved = entry.pop(key)
                for invalid in (None, value):
                    if invalid:
                        entry[key] = invalid
                    receipt.write_text(json.dumps(original))
                    with self.subTest(action=action, key=key, invalid=invalid), self.assertRaisesRegex(ValueError, key):
                        offer()
                    self.assertEqual(self.tree(), before)
                entry[key] = saved
            receipt.write_text(json.dumps(original))
            offer()
        self.assertNotEqual(self.tree(), before)

    def test_offer_rejects_mixed_or_missing_profiles(self):
        for profile in ('arch-kde', None):
            catalog = self.catalog('rc', 300)
            catalog['models'][0]['installationProfile'] = profile
            catalog['models'][1]['status'] = 'disabled'
            self.write(self.site/'channels/rc', catalog)
            with self.subTest(profile=profile), self.assertRaisesRegex(ValueError, 'one installationProfile'):
                module.sign(self.site, HELD, self.key, self.root/'none.json', offer=True,
                            rc_qa=self.receipt('rc'))

    def test_beta_only_offer_checks_every_affected_catalog(self):
        other = self.site/'Profiles/arch-kde/channels/rc'
        for directory, profile in ((self.site/'channels/rc', 'fedora-gnome'), (other, 'arch-kde')):
            catalog = self.catalog('rc', 300)
            for row in catalog['models']:
                row['installationProfile'] = profile
                row['status'] = 'disabled'
            self.write(directory, catalog)
        with self.assertRaisesRegex(ValueError, 'rc/arch-kde: missing'):
            module.sign(self.site, HELD, self.key, self.signed, offer=True, rc_qa=self.receipt('rc'))
        options = dict(profiles=['arch-kde'], offer=True, rc_qa=self.receipt('rc', 'arch-kde'))
        module.sign(self.site, HELD, self.key, self.signed, **options)
        module.apply(self.site, HELD, self.signed, **options)
        rows = json.loads((other/'catalog.json').read_bytes())['models']
        self.assertEqual({row['deviceIdentifier'] for row in rows if row['status'] == 'enabled'}, HELD)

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
        self.refused(r'withhold-models.yml for apple,j414s: apple,j414s/fedora-gnome/rc, apple,j414s/fedora-gnome/testing',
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
        options = dict(profiles=['arch-kde'], offer=True, testing_qa=self.receipt('testing', 'arch-kde'))
        module.sign(self.site, everyone, self.key, self.root/'back.json', now=2000, **options)
        module.apply(self.site, everyone, self.root/'back.json', **options)
        back = json.loads((self.site/'Profiles/arch-kde/catalog.json').read_text())
        self.assertEqual(back['models'], kde['models'])

    def test_offer_refuses_failed_family_and_sign_prevalidates_neo_record(self):
        module.sign(self.site, HELD, self.key, self.signed, now=1000)
        module.apply(self.site, HELD, self.signed)
        bad_testing = self.receipt('testing', 'fedora-gnome')
        data = json.loads(bad_testing.read_text())
        data['profiles']['fedora-gnome']['families']['M2']['status'] = 'fail'
        bad_testing.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'first-boot QA did not pass'):
            module.sign(self.site, HELD, self.key, self.root/'bad-offer.json', now=2000, offer=True,
                        testing_qa=bad_testing, rc_qa=self.receipt('rc', 'fedora-gnome'))

        # Holding and re-offering Neo in Beta must fail at sign() if rc-promotion.json lacks the profile.
        holds = self.root/'held.json'
        holds.write_text('{}')
        for lane, sequence in (('testing', 300), ('rc', 400)):
            catalog = self.catalog(lane, sequence)
            catalog['models'] = [{**row, 'installationProfile': 'fedora-gnome', 'payloadDigest': 'sha256:' + PAYLOAD[lane]}
                                 for row in catalog['models'] + [{'deviceIdentifier': 'apple,j700', 'status': 'enabled'}]]
            for directory in (self.site, self.site/'Profiles/fedora-gnome'):
                self.write(directory/'channels'/lane, catalog)
                if lane == 'testing':
                    self.write(directory, catalog, envelope=False)
                    self.write(directory/'channels/edge', catalog, plain=False)
        (self.site / rc.RECEIPT).write_text(json.dumps({'schema': 1, 'channel': 'rc', 'profiles': {}}))
        neo_hold = self.root/'neo-hold.json'
        module.sign(self.site, {module.NEO}, self.key, neo_hold, now=3000)
        module.apply(self.site, {module.NEO}, neo_hold)
        neo_qa = self.receipt('rc', 'fedora-gnome')
        neo_data = json.loads(neo_qa.read_text())
        neo_data['neo'] = {
            half: {
                'status': 'pass', 'lab': 'ryan-lab', 'system_firmware': '27.2', 'stub_firmware': '27.2',
                'loader': '1.0.0b23.2', 'kernel': '7.4-test', 'time': '2026-12-28T00:00:00Z',
                'evidence': 'fixture', 'payload_tag': neo_data['profiles']['fedora-gnome']['tag'],
                'payload_sha256': neo_data['profiles']['fedora-gnome']['first_start']['payload_sha256'],
                'update': True, 'fresh_install': True, 'first_setup': True, 'second_start': True,
                'sleep': True, 'wifi': True, 'sound': True, 'picture': True,
            }
            for half in ('encoder-0', 'encoder-1')
        }
        neo_qa.write_text(json.dumps(neo_data))
        with self.assertRaisesRegex(ValueError, 'missing Beta promotion record'):
            module.sign(self.site, {module.NEO}, self.key, self.root/'neo-offer.json', now=4000, offer=True,
                        held_file=holds, qa_receipt=neo_qa, testing_qa=self.receipt('testing', 'fedora-gnome'), rc_qa=neo_qa)
        self.assertFalse((self.root/'neo-offer.json').exists())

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
