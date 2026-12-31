"""Beta (rc) promotion: an exact, authenticated Testing set, signed for rc only."""
import base64
import importlib.util
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from qa_fixtures import first_start

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('promote_rc', ROOT/'scripts/promote-rc.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

PROFILES = ('fedora-gnome', 'arch-kde')
MODELS = ['apple,j274', 'apple,j616s', 'apple,j700']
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
        held = self.root/'held-models.json'
        held.write_text('{}')
        patcher = patch.object(module, 'HELD_LIST', held)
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
                               'payloadArtifact': {'sourceURL': 'https://github.com/aurora-silicon/test/releases/download/'
                                                                f'payload-{profile}-1/payload.zip'}}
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
        if 'qa_receipt' not in arguments:
            arguments['qa_receipt'] = self.qa_receipt(source=source)
        self.qa = arguments['qa_receipt']
        module.sign(source, self.models, self.site, self.key, self.root/output, arguments.pop('label', 'beta.1'),
                    REVISION, now=1797800000, **arguments)
        return self.root/output

    def apply(self, *args, **kwargs):
        kwargs.setdefault('qa_receipt', self.qa)
        module.apply(*args, **kwargs)

    def expected(self, **changes):
        values = {'label': 'beta.1', 'source_revision': REVISION, 'installer_release_tag': None,
                  'allow_older': False}
        values.update(changes)
        return values

    def served(self, path):
        envelope = json.loads(path.read_text())
        raw = base64.b64decode(envelope['catalog'])
        module.verify(raw, base64.b64decode(envelope['signature']), self.public)
        return json.loads(raw)

    def test_beta_serves_the_exact_testing_set_signed_for_rc(self):
        before = self.snapshot(self.site)
        signed = self.sign(installer_release_tag='v0.2.0-beta.1')
        self.apply(signed, self.root/'source', self.models, self.site,
                     self.expected(installer_release_tag='v0.2.0-beta.1'))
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

    def test_full_first_start_receipt_survives_sign_and_apply(self):
        # Use the tag binding emitted by first-boot QA, without a Testing hash.
        profiles = ('arch-gnome', 'arch-kde', 'arch-minimal', 'debian-gnome', 'debian-kde',
                    'debian-minimal', 'fedora-gnome', 'fedora-kde', 'fedora-minimal',
                    'nixos-gnome', 'nixos-kde', 'nixos-minimal', 'omarchy-hyprland',
                    'ubuntu-gnome', 'ubuntu-minimal')
        self.models = ROOT/'keys/supported-models.json'
        models = json.loads(self.models.read_bytes())['supported']
        qa = self.qa_receipt()
        data = json.loads(qa.read_bytes())
        families = {family: dict(status='known-gap', board='none', lab='ryan-lab',
                                 evidence='synthetic', issue='https://github.com/example/repo/issues/1',
                                 release_note=f'No {family} fixture')
                    for family in data['profiles'][PROFILES[0]]['families']}
        for profile in profiles:
            payload = hashlib.sha256(profile.encode()).hexdigest()
            metadata = hashlib.sha256((profile + '-installer').encode()).hexdigest()
            tag = f'payload-{profile}-1'
            menu = 'limine' if profile.startswith(('arch-', 'omarchy-')) else 'grub'
            proof = first_start(payload, menu, metadata=metadata)
            data['profiles'][profile] = dict(repository='aurora-silicon/test', tag=tag,
                                             families=families, first_start=proof)
            catalog = self.catalog_for(profile)
            model = catalog['models'][0]
            model.update(payloadDigest='sha256:' + payload, metadataDigest='sha256:' + metadata)
            artifact = model['payloadArtifact']
            artifact['parts'] = [dict(sourceURL=artifact['sourceURL'] + suffix)
                                 for suffix in ('.part00', '.part01')]
            catalog['models'] = [dict(model, deviceIdentifier=name) for name in models]
            self.write_profile(self.site, profile, catalog)

        for half in data['neo'].values():
            half['payload_sha256'] = data['profiles'][PROFILES[0]]['first_start']['payload_sha256']

        def encode():
            return (json.dumps(data, separators=(',', ':')) + '\n').encode()

        raw = encode()
        qa.write_bytes(raw)
        before = self.snapshot(self.site)
        with patch.object(module, 'report_known_gaps'):
            signed = self.sign(qa_receipt=qa)
            # Complete emulation cannot substitute for a returned lab boot.
            lab = data['profiles'][profiles[-1]]['first_start']['lab']
            lab['returned'] = False
            qa.write_bytes(encode())
            with self.assertRaisesRegex(ValueError, 'ubuntu-minimal/first_start/lab: returned'):
                self.sign(output='unreturned', qa_receipt=qa)
            self.assertFalse((self.root/'unreturned').exists())
            with self.assertRaisesRegex(ValueError, 'ubuntu-minimal/first_start/lab: returned'):
                self.apply(signed, self.root/'source', self.models, self.site, self.expected())
            self.assertEqual(self.snapshot(self.site), before)
            lab['returned'] = True

            # One missing combination on the last image stops the entire set.
            rows = data['profiles'][profiles[-1]]['first_start']['emulation']
            removed = rows.pop()
            qa.write_bytes(encode())
            with self.assertRaisesRegex(ValueError, 'ubuntu-minimal/first_start'):
                self.sign(output='incomplete', qa_receipt=qa)
            self.assertFalse((self.root/'incomplete').exists())
            with self.assertRaisesRegex(ValueError, 'ubuntu-minimal/first_start'):
                self.apply(signed, self.root/'source', self.models, self.site, self.expected())
            self.assertEqual(self.snapshot(self.site), before)

            # A structurally valid replacement must still match the original receipt.
            rows.append(removed)
            removed['log_sha256'] = 'e' * 64
            qa.write_bytes(encode())
            with self.assertRaisesRegex(ValueError, 'different first-boot QA receipt'):
                self.apply(signed, self.root/'source', self.models, self.site, self.expected())
            self.assertEqual(self.snapshot(self.site), before)
            qa.write_bytes(raw)
            self.apply(signed, self.root/'source', self.models, self.site, self.expected())

        record = module.served_receipt(self.site)
        self.assertEqual(record['qa_receipt_sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(len(record['qa_known_gaps']), 105)
        self.assertEqual(set(record['profiles']), set(profiles))
        for profile in profiles:
            directory = self.site/'Profiles'/profile/'channels'
            rc = self.served(directory/'rc/catalog.signed.json')
            self.assertEqual(rc['models'], self.served(directory/'testing/catalog.signed.json')['models'])
            self.assertTrue(record['profiles'][profile]['neo_tested'])

    def test_sequence_advances_above_the_served_beta_floor(self):
        self.write_profile(self.site, 'arch-kde', rc_sequence=1797900000)
        signed = self.sign()
        rc = self.served(signed/'Profiles/arch-kde/channels/rc/catalog.signed.json')
        self.assertEqual(rc['sequence'], 1797900001)
        self.apply(signed, self.root/'source', self.models, self.site, self.expected())
        with self.assertRaisesRegex(ValueError, 'does not advance'):
            self.apply(signed, self.root/'source', self.models, self.site, self.expected())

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
            self.apply(signed, self.root/'source', self.models, self.site, self.expected())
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
            self.apply(signed, self.root/'source', self.models, self.site, self.expected())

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

    def qa_receipt(self, name='qa.json', gap_family=None, source=None, neo_profile=PROFILES[0], **neo):
        boards = {'M1': 'j316s', 'M2': 'j473', 'M3': 'j615', 'M4': 'j713', 'M5': 'k114s',
                  'A18 Pro': 'j700', 'M6': 'k114x'}
        profiles = {}
        for profile in PROFILES:
            raw = ((source or self.site)/'Profiles'/profile/'catalog.json').read_bytes()
            families = {family: {'status': 'pass', 'lab': 'ryan-lab', 'board': board,
                                 'evidence': f'https://example.invalid/{board}'}
                        for family, board in boards.items()}
            families['A18 Pro'].update({'display_driver': 'appledrm', 'backlight_sysfs': True,
                                        'external_dp': True, 'wifi': True, 'input': True,
                                        'speakers_granted': True})
            if gap_family is not None and profile == PROFILES[0]:
                families[gap_family].update({
                    'status': 'known-gap', 'release_note': 'first boot reports one failed unit',
                    'issue': 'https://github.com/aurora-silicon/aurora-platform/issues/999'})
            profiles[profile] = {'testing_catalog_sha256': hashlib.sha256(raw).hexdigest(),
                                 'repository': 'aurora-silicon/test', 'tag': f'payload-{profile}-1',
                                 'families': families,
                                 'first_start': dict(first_start('2'*64), metadata_sha256='1'*64)}
        path = self.root/name
        half = {'status': 'pass', 'lab': 'dj-lab', 'payload_tag': f'payload-{neo_profile}-1',
                'payload_sha256': '2'*64, 'system_firmware': '27.2', 'stub_firmware': '27.2', 'loader': '1.0.0b23.3',
                'kernel': '7.4.0', 'time': '2026-12-27 16:00 AEDT', 'evidence': 'https://example.invalid/neo',
                **dict.fromkeys(('update', 'fresh_install', 'first_setup', 'second_start', 'sleep',
                                 'wifi', 'sound', 'picture'), True)}
        halves = {'encoder-0': half, 'encoder-1': {**half, 'system_firmware': '27.3', **neo}}
        path.write_text(json.dumps({'schema': 1, 'profiles': profiles, 'neo': halves}))
        return path

    def test_neo_needs_release_fields_even_with_testing_digest(self):
        qa = self.qa_receipt()
        data = json.loads(qa.read_bytes())
        profile = data['profiles'][PROFILES[0]]
        self.assertIn('testing_catalog_sha256', profile)
        del profile['repository'], profile['tag']
        qa.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'installed image .* is not in this set'):
            self.sign(qa_receipt=qa)
        self.assertFalse((self.root/'signed').exists())

    def test_both_neo_halves_must_have_installed_a_promoted_image(self):
        for change, message in (({'status': 'known-gap'}, "only 'pass' counts"),
                                ({'status': 'fail'}, "only 'pass' counts"),
                                ({'fresh_install': False}, "'fresh_install' must be true"),
                                ({'system_firmware': ' '}, "missing 'system_firmware'"),
                                ({'payload_tag': 'payload-fedora-gnome-2'}, 'is not in this set'),
                                ({'payload_sha256': '3'*64}, 'is not the image fedora-gnome offers the Neo')):
            with self.subTest(change), self.assertRaisesRegex(ValueError, 'encoder-1: .*' + message):
                self.sign(qa_receipt=self.qa_receipt(**change))
        qa = self.qa_receipt()
        with self.assertRaisesRegex(ValueError, 'encoder-1: installed image .* is not being promoted'):
            self.sign(qa_receipt=qa, selected=['arch-kde'])
        signed = self.sign(qa_receipt=qa)
        data = json.loads(qa.read_text())
        del data['neo']
        qa.write_text(json.dumps(data))
        before = self.snapshot(self.site)
        with self.assertRaisesRegex(ValueError, 'encoder-0: not tested; encoder-1: not tested'):
            module.apply(signed, self.root/'source', self.models, self.site, self.expected(), qa_receipt=qa)
        self.assertEqual(self.snapshot(self.site), before)

    def test_neo_requires_both_firmware_readings_for_each_fresh_install(self):
        for half in ('encoder-0', 'encoder-1'):
            for key in ('system_firmware', 'stub_firmware'):
                for wrong in (None, 'unknown', 27.2, [], '26.6', 'mBoot-10000.0.0', '27.2 '):
                    with self.subTest(half=half, key=key, wrong=wrong):
                        qa = self.qa_receipt()
                        data = json.loads(qa.read_text())
                        if wrong is None:
                            del data['neo'][half][key]
                        else:
                            data['neo'][half][key] = wrong
                        qa.write_text(json.dumps(data))
                        with self.assertRaisesRegex(ValueError, half + ': .*' + key):
                            self.sign(qa_receipt=qa)
        for wrong in ('27.3', 'mBoot-20457.61.4'):
            with self.subTest(stub=wrong), self.assertRaisesRegex(ValueError, 'encoder-1: .*stub_firmware'):
                self.sign(qa_receipt=self.qa_receipt(stub_firmware=wrong))

    def test_neo_receipt_accepts_reviewed_firmware_pairs(self):
        for system, stub in [('27.2', '27.2'), ('27.3.1', '27.2'),
                             ('mBoot-20457.61.4', 'mBoot-20457.41.3')]:
            with self.subTest(system=system, stub=stub):
                qa = self.qa_receipt(system_firmware=system, stub_firmware=stub)
                self.sign(output=f'signed-{system}', qa_receipt=qa)

    def test_neo_rechecks_stub_firmware_before_apply(self):
        qa = self.qa_receipt()
        signed = self.sign(qa_receipt=qa)
        data = json.loads(qa.read_text())
        data['neo']['encoder-0']['stub_firmware'] = '26.6'
        qa.write_text(json.dumps(data))
        before = self.snapshot(self.site)
        with self.assertRaisesRegex(ValueError, 'encoder-0: .*stub_firmware'):
            module.apply(signed, self.root/'source', self.models, self.site, self.expected(), qa_receipt=qa)
        self.assertEqual(self.snapshot(self.site), before)

    def test_neo_promotion_record_matches_each_image_at_apply(self):
        signed = self.sign()
        path = signed/'rc-promotion.json'
        receipt = json.loads(path.read_bytes())
        for record in receipt['profiles'].values():
            self.assertEqual(record['neo_payload_digest'], 'sha256:' + '2'*64)
        before = self.snapshot(self.site)
        record = receipt['profiles'][PROFILES[0]]
        for wrong in (None, 'sha256:' + '3'*64):
            record.pop('neo_payload_digest', None)
            if wrong:
                record['neo_payload_digest'] = wrong
            path.write_text(json.dumps(receipt))
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, 'Neo promotion record'):
                self.apply(signed, self.root/'source', self.models, self.site, self.expected())
            self.assertEqual(self.snapshot(self.site), before)

    def test_the_other_macs_get_a_set_while_the_neo_is_held(self):
        qa = self.qa_receipt()
        data = json.loads(qa.read_text())
        del data['neo']
        qa.write_text(json.dumps(data))
        held = self.root/'held.json'
        with patch.object(module, 'HELD_LIST', held):
            held.write_text(json.dumps({'apple,j700': {'reason': 'x', 'fixed_profiles': [PROFILES[1]]}}))
            with self.assertRaisesRegex(ValueError, 'encoder-0: not tested'):
                self.sign(qa_receipt=qa)
            held.write_text(json.dumps({'apple,j700': {'reason': 'x', 'fixed_profiles': []}}))
            # The hold defers only the two physical Neo rows. Every held
            # board and the internal SSD trial still count for each image.
            partial = self.root/'partial.json'
            for field in ('emulation', 'lab'):
                entry = data['profiles'][PROFILES[1]]['first_start']
                missing = entry.pop(field)
                partial.write_text(json.dumps(data))
                entry[field] = missing
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'first_start'):
                    self.sign(qa_receipt=partial)
            signed = self.sign(qa_receipt=qa)
            module.apply(signed, self.root/'source', self.models, self.site, self.expected(), qa_receipt=qa)
        record = json.loads((self.site/'rc-promotion.json').read_text())
        self.assertEqual({entry['neo_tested'] for entry in record['profiles'].values()}, {False})
        # Taken off the list after signing: the unsigned step asks for both halves again.
        held.write_text('{}')
        with patch.object(module, 'HELD_LIST', held), self.assertRaisesRegex(ValueError, 'encoder-0: not tested'):
            module.apply(signed, self.root/'source', self.models, self.site, self.expected(), qa_receipt=qa)

    def test_known_gaps_are_signed_into_the_promotion_receipt(self):
        qa = self.qa_receipt(gap_family='M3')
        signed = self.sign(qa_receipt=qa)
        receipt = json.loads((signed/'rc-promotion.json').read_text())
        self.assertEqual(receipt['qa_receipt_sha256'], hashlib.sha256(qa.read_bytes()).hexdigest())
        self.assertEqual([(gap['profile'], gap['family'], gap['board']) for gap in receipt['qa_known_gaps']],
                         [(PROFILES[0], 'M3', 'j615')])
        clean = self.qa_receipt('clean.json')
        before = self.snapshot(self.site)
        with self.assertRaisesRegex(ValueError, 'different first-boot QA receipt'):
            self.apply(signed, self.root/'source', self.models, self.site, self.expected(), qa_receipt=clean)
        self.assertEqual(self.snapshot(self.site), before)
        self.apply(signed, self.root/'source', self.models, self.site, self.expected(), qa_receipt=qa)
        served = json.loads((self.site/'rc-promotion.json').read_text())
        self.assertEqual(served['qa_known_gaps'], receipt['qa_known_gaps'])

    def test_neither_sign_nor_apply_can_omit_the_first_start_checks(self):
        receipt = self.qa_receipt()
        data = json.loads(receipt.read_bytes())
        del data['profiles'][PROFILES[-1]]['first_start']['lab']
        receipt.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'first_start/lab'):
            self.sign(qa_receipt=receipt)
        self.assertFalse((self.root / 'signed').exists())
        with self.assertRaisesRegex(ValueError, 'receipt is required'):
            self.sign(qa_receipt=None)
        signed = self.sign(qa_receipt=self.qa_receipt('complete.json'))
        before = self.snapshot(self.site)
        for path in (receipt, None):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'first_start/lab|receipt is required'):
                module.apply(signed, self.root/'source', self.models, self.site, self.expected(), qa_receipt=path)
            self.assertEqual(self.snapshot(self.site), before)

    def test_signed_catalog_hash_does_not_replace_installer_evidence(self):
        receipt = self.qa_receipt()
        data = json.loads(receipt.read_bytes())
        del data['profiles'][PROFILES[-1]]['first_start']['metadata_sha256']
        receipt.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'metadata_sha256'):
            self.sign(qa_receipt=receipt)
        signed = self.sign(qa_receipt=self.qa_receipt('complete.json'))
        before = self.snapshot(self.site)
        with self.assertRaisesRegex(ValueError, 'metadata_sha256'):
            module.apply(signed, self.root/'source', self.models, self.site, self.expected(), qa_receipt=receipt)
        self.assertEqual(self.snapshot(self.site), before)

    def test_a_failed_family_refuses_to_sign(self):
        qa = self.qa_receipt()
        data = json.loads(qa.read_text())
        data['profiles'][PROFILES[0]]['families']['M4']['status'] = 'fail'
        qa.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'did not pass'):
            self.sign(qa_receipt=qa)

    def test_apply_is_bound_to_the_dispatch_inputs(self):
        signed = self.sign(installer_release_tag='v0.2.0-beta.1')
        before = self.snapshot(self.site)
        for change in ({'label': 'beta.2'}, {'source_revision': 'b'*40}, {'installer_release_tag': None},
                       {'allow_older': True}):
            with self.subTest(change), self.assertRaisesRegex(ValueError, 'another'):
                self.apply(signed, self.root/'source', self.models, self.site,
                             self.expected(**{'installer_release_tag': 'v0.2.0-beta.1', **change}))
        self.assertEqual(self.snapshot(self.site), before)

    def write_root_rc(self, sequence):
        root = self.site/'channels/rc'
        root.mkdir(parents=True, exist_ok=True)
        empty = json.dumps({'schemaVersion': 5, 'sequence': sequence, 'issuedAt': 'x',
                            'channel': 'rc', 'models': []}).encode()
        (root/'catalog.signed.json').write_bytes(self.envelope(empty))

    def test_the_root_fallback_raises_the_fedora_gnome_floor(self):
        self.write_root_rc(1797950000)
        signed = self.sign()
        rc = self.served(signed/'Profiles/fedora-gnome/channels/rc/catalog.signed.json')
        self.assertEqual(rc['sequence'], 1797950001)
        self.assertEqual(self.served(signed/'Profiles/arch-kde/channels/rc/catalog.signed.json')['sequence'],
                         1797800000)
        # A root copy that moved past the signed sequence blocks adoption.
        self.write_root_rc(1797960000)
        with self.assertRaisesRegex(ValueError, 'does not advance'):
            self.apply(signed, self.root/'source', self.models, self.site, self.expected())

    def test_the_root_fallback_must_authenticate(self):
        self.write_root_rc(1)
        path = self.site/'channels/rc/catalog.signed.json'
        envelope = json.loads(path.read_text())
        envelope['signature'] = base64.b64encode(b'\x00'*64).decode()
        path.write_text(json.dumps(envelope))
        with self.assertRaises(subprocess.CalledProcessError):
            self.sign()

    def older_source(self):
        source = self.root/'source'
        shutil.copytree(self.site, source)
        self.write_profile(source, 'arch-kde', self.catalog_for('arch-kde', sequence=1797600000))

    def test_an_older_testing_set_needs_allow_older_and_records_it(self):
        self.older_source()
        with self.assertRaisesRegex(ValueError, 'allow-older'):
            self.sign()
        signed = self.sign(output='older', allow_older=True)
        receipt = json.loads((signed/'rc-promotion.json').read_text())
        self.assertIs(receipt['allow_older'], True)
        self.assertEqual(receipt['profiles']['arch-kde']['testing_sequence'], 1797600000)
        self.apply(signed, self.root/'source', self.models, self.site, self.expected(allow_older=True))

    def test_apply_rechecks_testing_after_signing(self):
        signed = self.sign()
        for change in ('replacement', 'hold'):
            updated = self.catalog_for('arch-kde', sequence=1797700001)
            for row in updated['models']:
                if change == 'replacement':
                    row['payloadDigest'] = 'sha256:' + '3'*64
                    row['payloadArtifact']['sourceURL'] = (
                        'https://github.com/aurora-silicon/test/releases/download/payload-arch-kde-2/payload.zip')
                else:
                    row['status'] = 'disabled'
            self.write_testing('arch-kde', updated)
            before = self.snapshot(self.site)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, 'arch-kde: .*allow-older'):
                self.apply(signed, self.root/'source', self.models, self.site, self.expected())
            self.assertEqual(self.snapshot(self.site), before)

    def test_unselected_testing_advance_does_not_block_apply(self):
        selected = ['fedora-gnome']
        signed = self.sign(selected=selected)
        self.write_testing('arch-kde', self.catalog_for('arch-kde', sequence=1797700001))
        before = self.snapshot(self.site)
        self.apply(signed, self.root/'source', self.models, self.site, self.expected(), selected=selected)
        after = self.snapshot(self.site)
        self.assertEqual({p: after[p] for p in after if 'arch-kde' in p.parts},
                         {p: before[p] for p in before if 'arch-kde' in p.parts})

    def test_beta_never_moves_to_a_set_older_than_its_current_source(self):
        signed = self.sign()
        self.apply(signed, self.root/'source', self.models, self.site, self.expected())
        older = self.root/'older-source'
        shutil.copytree(self.site, older)
        self.write_profile(older, 'arch-kde', self.catalog_for('arch-kde', sequence=1797600000))
        with self.assertRaisesRegex(ValueError, 'served Beta came from'):
            module.sign(older, self.models, self.site, self.key, self.root/'o3', 'beta.2', REVISION,
                        now=1797900000, allow_older=True, qa_receipt=self.qa_receipt(source=older))

    def test_named_profiles_go_to_beta_and_the_rest_stays_as_served(self):
        first = self.sign(installer_release_tag='v0.2.0-beta.1', qa_receipt=self.qa_receipt(gap_family='M3'))
        self.apply(first, self.root/'source', self.models, self.site,
                     self.expected(installer_release_tag='v0.2.0-beta.1'))
        served = json.loads((self.site/'rc-promotion.json').read_text())
        # Fedora GNOME's Testing catalog holds a Mac back, so only Arch KDE can go out.
        held = self.catalog_for('fedora-gnome')
        held['models'][0]['status'] = 'disabled'
        self.write_testing('fedora-gnome', held)
        self.write_testing('arch-kde', self.catalog_for('arch-kde', sequence=1797700001))
        shutil.rmtree(self.root/'source')
        with self.assertRaisesRegex(ValueError, 'fedora-gnome: Testing is not a complete'):
            self.sign('all', label='beta.2')
        before = self.snapshot(self.site)
        shutil.rmtree(self.root/'source')
        signed = self.sign('one', label='beta.2', selected=['arch-kde'],
                           qa_receipt=self.qa_receipt(neo_profile='arch-kde'))
        for selected in (None, ['fedora-gnome'], ['arch-kde', 'fedora-gnome']):
            with self.subTest(selected), self.assertRaises(ValueError):
                self.apply(signed, self.root/'source', self.models, self.site,
                             self.expected(label='beta.2'), selected=selected)
        self.assertEqual(self.snapshot(self.site), before)
        self.apply(signed, self.root/'source', self.models, self.site,
                     self.expected(label='beta.2'), selected=['arch-kde'])
        after = self.snapshot(self.site)
        self.assertEqual({str(path) for path in after if before.get(path) != after[path]},
                         {f'Profiles/arch-kde/channels/rc/{name}' for name in
                          ('catalog.json', 'catalog.json.sig', 'catalog.signed.json')} | {'rc-promotion.json'})
        record = json.loads((self.site/'rc-promotion.json').read_text())
        self.assertEqual(record['label'], 'beta.2')
        self.assertEqual(record['profiles']['arch-kde']['testing_sequence'], 1797700001)
        kept = record['profiles']['fedora-gnome']
        self.assertEqual({**kept, **served['profiles']['fedora-gnome']}, kept)
        self.assertEqual((kept['label'], kept['installer_release_tag'], kept['qa_receipt_sha256']),
                         ('beta.1', 'v0.2.0-beta.1', served['qa_receipt_sha256']))
        self.assertEqual(record['qa_known_gaps'], served['qa_known_gaps'])

    def write_testing(self, profile, catalog):
        directory = self.site/'Profiles'/profile
        raw = (json.dumps(catalog, indent=2) + '\n').encode()
        signature = self.sign_bytes(raw)
        (directory/'catalog.json').write_bytes(raw)
        (directory/'catalog.json.sig').write_bytes(signature)
        (directory/'channels/testing/catalog.signed.json').write_bytes(self.envelope(raw, signature))

    def test_named_profiles_must_exist_once(self):
        self.assertIsNone(module.selected_profiles(' '))
        self.assertEqual(module.selected_profiles('b-kde a-kde'), ['a-kde', 'b-kde'])
        with self.assertRaisesRegex(ValueError, 'once'):
            module.selected_profiles('a-kde a-kde')
        with self.assertRaisesRegex(ValueError, 'no such Testing profile: arch-gnome'):
            self.sign(selected=['arch-gnome'])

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
        apply_step = next(step for step in adopt['steps'] if step.get('name') == 'Authenticate and apply the Beta catalogs')
        self.assertEqual(apply_step['env']['LABEL'], '${{ inputs.label }}')
        self.assertEqual(apply_step['env']['REQUESTED_REVISION'], '${{ inputs.testing-revision }}')
        self.assertEqual(apply_step['env']['DISPATCH_SHA'], '${{ github.sha }}')
        self.assertEqual(apply_step['env']['INSTALLER_TAG'], '${{ inputs.installer-release-tag }}')
        self.assertEqual(apply_step['env']['ALLOW_OLDER'], '${{ inputs.allow-older }}')
        self.assertNotIn('source-revision"', apply_step['run'])
        self.assertEqual(apply_step['env']['PROFILES'], '${{ inputs.profiles }}')


if __name__ == '__main__':
    unittest.main()
