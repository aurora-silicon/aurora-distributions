"""Going back to earlier images: the same rows, a new sequence, only the named profiles."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from qa_fixtures import write_qa

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('restore_images', ROOT/'scripts/restore-images.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
rc = module.rc

ARCH, FEDORA = 'arch-kde', 'fedora-gnome'
OLD, NEW = 'a'*64, 'b'*64


class RestoreImagesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.key = self.new_key('key.pem')
        public = subprocess.check_output(['openssl', 'pkey', '-in', str(self.key), '-pubout', '-outform', 'DER'])[-32:]
        patcher = patch.object(rc, 'pinned_public', return_value=public)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.site, self.earlier, self.signed = self.root/'site', self.root/'earlier', self.root/'signed.json'
        self.serve(OLD, 100, held=('apple,j514c',))
        shutil.copytree(self.site, self.earlier)
        self.serve(NEW, 500)
        items = [dict(repository='aurora-silicon/test', tag=f'payload-{profile}-42') for profile in (ARCH, FEDORA)]
        path = write_qa(self.root, items, OLD)
        self.qa = dict(testing_qa=path, rc_qa=path)

    def new_key(self, name):
        path = self.root/name
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(path)], check=True)
        return path

    def catalog(self, channel, sequence, profile, image, held=()):
        return {'schemaVersion': 5, 'sequence': sequence, 'issuedAt': '2026-12-21T00:00:00Z', 'channel': channel,
                'models': [{'deviceIdentifier': model, 'status': 'disabled' if model in held else 'enabled',
                            'installationProfile': profile, 'payloadDigest': 'sha256:' + image}
                           for model in ('apple,j313', 'apple,j514c')]}

    def serve(self, image, sequence, held=()):
        for profile in (ARCH, FEDORA):
            directory = self.site/'Profiles'/profile
            testing = self.catalog('testing', sequence, profile, image, held)
            beta = self.catalog('rc', sequence + 1, profile, image, held)
            for base in (directory, self.site) if profile == FEDORA else (directory,):
                self.write(base, testing, envelope=False)
                self.write(base/'channels/testing', testing, plain=False)
                self.write(base/'channels/rc', beta)
                self.write(base/'channels/stable', {**beta, 'channel': 'stable', 'models': []})

    def write(self, directory, catalog, plain=True, envelope=True, key=None):
        directory.mkdir(parents=True, exist_ok=True)
        raw = (json.dumps(catalog, indent=2) + '\n').encode()
        (self.root/'to-sign').write_bytes(raw)
        subprocess.run(['openssl', 'pkeyutl', '-sign', '-inkey', str(key or self.key), '-rawin',
                        '-in', str(self.root/'to-sign'), '-out', str(self.root/'sig')], check=True)
        signature = (self.root/'sig').read_bytes()
        if envelope:
            (directory/'catalog.signed.json').write_bytes(rc.envelope_bytes(raw, signature))
        if plain:
            (directory/'catalog.json').write_bytes(raw)
            (directory/'catalog.json.sig').write_bytes(signature)

    def tree(self):
        return {str(path.relative_to(self.site)): path.read_bytes() for path in self.site.rglob('*') if path.is_file()}

    def refused(self, message, function, *arguments, **named):
        before = self.tree()
        with self.assertRaisesRegex(ValueError, message):
            function(*arguments, **named)
        self.assertEqual(self.tree(), before)

    def test_only_the_named_profile_goes_back_with_its_held_macs(self):
        before = self.tree()
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1000, **self.qa)
        self.assertEqual(self.tree(), before)
        module.apply(self.site, self.earlier, [ARCH], self.signed, **self.qa)
        after = self.tree()
        self.assertEqual(set(after), set(before))
        self.assertEqual({name for name in after if after[name] != before[name]},
                         {name for name in before if name.startswith(f'Profiles/{ARCH}/') and 'stable' not in name})
        public = rc.pinned_public()
        restored, old = (module.by_path(tree, [ARCH], public) for tree in (self.site, self.earlier))
        for path, (_, catalog) in restored.items():
            self.assertEqual(catalog['models'], old[path][1]['models'])
            self.assertEqual(catalog['sequence'], 1000)
        self.assertEqual({row['status'] for row in catalog['models']}, {'enabled', 'disabled'})

    def test_restore_rechecks_the_old_installer_at_sign_and_apply(self):
        profile = self.earlier/'Profiles'/ARCH
        for channel, sequence in (('testing', 100), ('rc', 101)):
            catalog = self.catalog(channel, sequence, ARCH, OLD)
            for model in catalog['models']:
                model['metadataDigest'] = 'sha256:' + 'd' * 64
            if channel == 'testing':
                self.write(profile, catalog, envelope=False)
            self.write(profile/'channels'/channel, catalog, plain=channel == 'rc')
        args = self.site, self.earlier, [ARCH]
        self.refused('metadata_sha256', module.sign, *args, self.key, self.signed, now=1000, **self.qa)
        receipt = self.qa['testing_qa']
        original = receipt.read_bytes()
        data = json.loads(original)
        data['profiles'][ARCH]['first_start']['metadata_sha256'] = 'd' * 64
        receipt.write_text(json.dumps(data))
        module.sign(*args, self.key, self.signed, now=1000, **self.qa)
        receipt.write_bytes(original)
        self.refused('metadata_sha256', module.apply, *args, self.signed, **self.qa)

    def test_the_root_copy_follows_fedora_gnome(self):
        module.sign(self.site, self.earlier, [ARCH, FEDORA], self.key, self.signed, now=1000, **self.qa)
        module.apply(self.site, self.earlier, [ARCH, FEDORA], self.signed, **self.qa)
        for name in ('channels/rc/catalog.signed.json', 'channels/testing/catalog.signed.json', 'catalog.json'):
            self.assertEqual((self.site/name).read_bytes(), (self.site/'Profiles'/FEDORA/name).read_bytes())

    def test_the_sequence_rises_even_with_a_slow_clock(self):
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1, **self.qa)
        module.apply(self.site, self.earlier, [ARCH], self.signed, **self.qa)
        served = module.by_path(self.site, [ARCH], rc.pinned_public())
        self.assertEqual({catalog['sequence'] for _, catalog in served.values()}, {501, 502})

    def test_a_rehearsal_changes_only_sequence_and_date(self):
        shutil.rmtree(self.earlier)
        shutil.copytree(self.site, self.earlier)
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1000)
        module.apply(self.site, self.earlier, [ARCH], self.signed)
        now, then = (module.by_path(tree, [ARCH], rc.pinned_public()) for tree in (self.site, self.earlier))
        self.assertEqual({path: {**catalog, 'sequence': 0, 'issuedAt': ''} for path, (_, catalog) in now.items()},
                         {path: {**catalog, 'sequence': 0, 'issuedAt': ''} for path, (_, catalog) in then.items()})
        self.assertEqual({catalog['sequence'] for _, catalog in now.values()}, {1000})

    def test_restore_checks_both_channel_receipts_again_before_applying(self):
        old = self.qa['rc_qa']
        data = json.loads(old.read_bytes())
        bad = self.root/'incomplete.json'
        partial = json.loads(old.read_bytes())
        del partial['profiles'][ARCH]['first_start']['lab']
        bad.write_text(json.dumps(partial))
        wrong = self.root/'wrong.json'
        data['profiles'][ARCH]['first_start']['payload_sha256'] = NEW
        wrong.write_text(json.dumps(data))
        args = self.site, self.earlier, [ARCH]
        for action, func, extra in [('sign', module.sign, (self.key, self.signed)),
                                    ('apply', module.apply, (self.signed,))]:
            for message, options in [
                ('--rc-qa', dict(testing_qa=old)),
                ('--testing-qa', dict(rc_qa=old)),
                ('first_start/lab', dict(rc_qa=old, testing_qa=bad)),
                ('differs from the signed catalog', dict(rc_qa=wrong, testing_qa=old)),
            ]:
                with self.subTest(action=action, message=message):
                    self.refused(message, func, *args, *extra, **options)
            if action == 'sign':
                self.assertFalse(self.signed.exists())
                module.sign(*args, *extra, **self.qa)

    def earlier_neo_offer(self):
        path = self.earlier/'Profiles'/ARCH/'channels/rc'
        catalog = json.loads((path/'catalog.json').read_bytes())
        catalog['models'].append(dict(catalog['models'][0], deviceIdentifier='apple,j700'))
        self.write(path, catalog)
        receipt = self.qa['rc_qa']
        gate = module.hold.require_both_neos.__globals__
        half = dict(status='pass', lab='dj-lab', payload_tag='payload-arch-kde-42', payload_sha256=OLD,
                    **dict.fromkeys(gate['NEO_HALF_FACTS'], 'test'), **dict.fromkeys(gate['NEO_HALF_CHECKS'], True))
        data = json.loads(receipt.read_bytes())
        half.update(system_firmware='27.3', stub_firmware='27.2')
        data['neo'] = {'encoder-0': dict(half, lab='ryan-lab', system_firmware='27.2'), 'encoder-1': half}
        return receipt, json.dumps(data)

    def test_restore_does_not_reuse_a_newer_betas_neo_pass(self):
        record = dict(schema=1, channel='rc', profiles={ARCH: dict(neo_tested=True)})
        (self.site/'rc-promotion.json').write_text(json.dumps(record))
        receipt, passed = self.earlier_neo_offer()
        args = self.site, self.earlier, [ARCH]
        self.refused('encoder-0: not tested', module.sign, *args, self.key, self.signed, **self.qa)
        raw = receipt.read_text()
        receipt.write_text(passed)
        module.sign(*args, self.key, self.signed, **self.qa)
        receipt.write_text(raw)
        self.refused('encoder-0: not tested', module.apply, *args, self.signed, **self.qa)
        receipt.write_text(passed)
        module.apply(*args, self.signed, **self.qa)

    def test_qualified_neo_restore_can_publish_without_lowering_the_promotion_floor(self):
        record = dict(schema=1, channel='rc', profiles={
            ARCH: dict(neo_tested=False, testing_sequence=500),
            FEDORA: dict(neo_tested=False, testing_sequence=501)})
        promotion = self.site/'rc-promotion.json'
        holds = self.root/'held.json'
        holds.write_text('{}')
        receipt, passed = self.earlier_neo_offer()
        receipt.write_text(passed)
        self.refused('missing Beta promotion record', module.sign, self.site, self.earlier, [ARCH],
                     self.key, self.signed, **self.qa)
        self.assertFalse(self.signed.exists())
        promotion.write_text(json.dumps(record))
        args = self.site, self.earlier, [ARCH]
        module.sign(*args, self.key, self.signed, **self.qa)
        self.assertEqual(json.loads(promotion.read_bytes()), record)
        module.apply(*args, self.signed, **self.qa)
        module.hold.check(self.site, holds)
        self.assertEqual(rc.previous_promotion(self.site), {ARCH: 500, FEDORA: 501})
        restored = json.loads(promotion.read_bytes())
        self.assertEqual(restored['profiles'][FEDORA], record['profiles'][FEDORA])
        self.assertIs(restored['profiles'][ARCH]['neo_tested'], True)
        self.assertEqual(restored['profiles'][ARCH]['neo_payload_digest'], 'sha256:' + OLD)
        # A restored image that is served with a different ZIP cannot use this pass.
        restored['profiles'][ARCH]['neo_payload_digest'] = 'sha256:' + NEW
        promotion.write_text(json.dumps(restored))
        self.refused('did not pass on both halves', module.hold.check, self.site, holds)

    def test_restore_can_withdraw_without_a_receipt_but_cannot_reenable(self):
        self.serve(OLD, 500)
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1000)
        module.apply(self.site, self.earlier, [ARCH], self.signed)
        # The ZIP stays identical. Only a disabled row becomes enabled.
        path = self.earlier/'Profiles'/ARCH/'channels/rc'
        catalog = json.loads((path/'catalog.json').read_bytes())
        for row in catalog['models']:
            row['status'] = 'enabled'
        self.write(path, catalog)
        output = self.root/'restore-rc.json'
        self.refused('--rc-qa', module.sign, self.site, self.earlier, [ARCH], self.key, output)
        module.sign(self.site, self.earlier, [ARCH], self.key, output, rc_qa=self.qa['rc_qa'])
        module.apply(self.site, self.earlier, [ARCH], output, rc_qa=self.qa['rc_qa'])

    def test_nothing_to_restore_is_refused(self):
        self.refused('no Beta images at main', module.sign, self.site, self.earlier, ['nixos-kde'], self.key, self.signed)
        shutil.rmtree(self.earlier/'Profiles'/ARCH)
        self.refused('no Beta images at the earlier', module.sign, self.site, self.earlier, [ARCH], self.key, self.signed)

    def test_apply_takes_only_the_earlier_catalogs(self):
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1000, **self.qa)
        self.refused('other catalogs', module.apply, self.site, self.earlier, [ARCH, FEDORA], self.signed, **self.qa)
        good = json.loads(self.signed.read_text())
        digest = next(iter(good))
        targets, update = module.plan(self.site, self.earlier, [ARCH], rc.pinned_public(), **self.qa)
        self.assertIsNone(update)
        catalog = targets[digest][0]
        offered = {**catalog, 'sequence': 1000,
                   'models': [{**row, 'status': 'enabled'} for row in catalog['models']]}
        for message, changed, key in (('not the earlier', offered, None),
                                      ('does not advance', {**catalog, 'sequence': 400}, None)):
            self.write(self.root/'forged', changed, plain=False, key=key)
            forged = json.loads((self.root/'forged/catalog.signed.json').read_text())
            self.signed.write_text(json.dumps({**good, digest: forged}))
            with self.subTest(message):
                self.refused(message, module.apply, self.site, self.earlier, [ARCH], self.signed, **self.qa)
        self.write(self.root/'forged', {**catalog, 'sequence': 1000}, plain=False, key=self.new_key('other.pem'))
        self.signed.write_text(json.dumps({**good, digest: json.loads((self.root/'forged/catalog.signed.json').read_text())}))
        before = self.tree()
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            module.apply(self.site, self.earlier, [ARCH], self.signed, **self.qa)
        self.assertEqual(self.tree(), before)

    def _write_legacy(self, entries, held=None):
        legacy = self.root/'legacy.json'
        legacy.write_text(json.dumps({'schema': 1, 'profiles': entries}, indent=2) + '\n')
        held_path = self.root/'held.json'
        held_path.write_text(json.dumps(held if held is not None else {}, indent=2) + '\n')
        return legacy, held_path

    def test_legacy_rollback_accepts_listed_image_and_refuses_unlisted(self):
        legacy, held_path = self._write_legacy({
            ARCH: [{
                'commit': '1' * 40,
                'payload_digest': 'sha256:' + OLD,
                'channels': ['testing', 'rc'],
                'offered_models': ['apple,j313'],
            }],
        }, held={'apple,j514c': {'reason': 'held', 'fixed_profiles': []}})
        # Listed ARCH restores cleanly without receipts while keeping apple,j514c disabled.
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1000,
                    held_file=held_path, legacy_file=legacy)
        module.apply(self.site, self.earlier, [ARCH], self.signed,
                     held_file=held_path, legacy_file=legacy)
        restored = module.by_path(self.site, [ARCH], rc.pinned_public())
        self.assertEqual({cat['sequence'] for _, cat in restored.values()}, {1000})
        # Unlisted FEDORA (not in legacy allowlist) is refused without receipts.
        other = self.root/'other.json'
        self.refused('--rc-qa', module.sign, self.site, self.earlier, [FEDORA], self.key, other,
                     held_file=held_path, legacy_file=legacy)
        self.assertFalse(other.exists())

    def test_legacy_rollback_refuses_currently_held_or_unrecorded_models_or_changed_metadata(self):
        legacy, held_path = self._write_legacy({
            ARCH: [{
                'commit': '1' * 40,
                'payload_digest': 'sha256:' + OLD,
                'channels': ['testing', 'rc'],
                'offered_models': ['apple,j313'],
            }],
        }, held={'apple,j313': {'reason': 'newly held', 'fixed_profiles': []}})
        # Currently held model is refused even when listed in the legacy file.
        self.refused('keys/held-models.json still holds back apple,j313',
                     module.sign, self.site, self.earlier, [ARCH], self.key, self.signed,
                     held_file=held_path, legacy_file=legacy)
        # Model enabled in earlier catalog but not listed in offered_models is refused.
        held_path.write_text('{}')
        path = self.earlier/'Profiles'/ARCH/'channels/rc'
        cat = json.loads((path/'catalog.json').read_bytes())
        for row in cat['models']:
            row['status'] = 'enabled'
        self.write(path, cat)
        self.refused('unrecorded models: apple,j514c',
                     module.sign, self.site, self.earlier, [ARCH], self.key, self.signed,
                     held_file=held_path, legacy_file=legacy)
        # Changed metadataDigest breaks the legacy match and requires receipts.
        cat = json.loads((path/'catalog.json').read_bytes())
        for row in cat['models']:
            row['status'] = 'disabled' if row['deviceIdentifier'] == 'apple,j514c' else 'enabled'
            row['metadataDigest'] = 'sha256:' + 'e' * 64
        self.write(path, cat)
        self.refused('--rc-qa',
                     module.sign, self.site, self.earlier, [ARCH], self.key, self.signed,
                     held_file=held_path, legacy_file=legacy)

    def test_legacy_rollback_with_pre_gate_neo_updates_promotion_and_passes_site_check(self):
        promotion = self.site/'rc-promotion.json'
        promotion.write_text(json.dumps({
            'schema': 1, 'channel': 'rc',
            'profiles': {ARCH: {'neo_tested': True, 'neo_payload_digest': 'sha256:' + NEW, 'testing_sequence': 500}},
        }))
        path = self.earlier/'Profiles'/ARCH/'channels/rc'
        cat = json.loads((path/'catalog.json').read_bytes())
        cat['models'].append(dict(cat['models'][0], deviceIdentifier='apple,j700', status='enabled'))
        self.write(path, cat)
        legacy, held_path = self._write_legacy({
            ARCH: [{
                'commit': '1' * 40,
                'payload_digest': 'sha256:' + OLD,
                'channels': ['testing', 'rc'],
                'neo_pre_gate': True,
                'offered_models': ['apple,j313', 'apple,j700'],
            }],
        })
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1000,
                    held_file=held_path, legacy_file=legacy)
        module.apply(self.site, self.earlier, [ARCH], self.signed,
                     held_file=held_path, legacy_file=legacy)
        module.hold.check(self.site, held_path)
        updated = json.loads(promotion.read_bytes())
        self.assertEqual(updated['profiles'][ARCH]['neo_payload_digest'], 'sha256:' + OLD)
        self.assertEqual(updated['profiles'][ARCH]['testing_sequence'], 500)

    def test_committed_legacy_rollback_allowlist_is_valid(self):
        entries = module.load_legacy_rollback(module.LEGACY_ROLLBACK)
        expected_profiles = {
            'arch-gnome', 'arch-kde', 'arch-minimal',
            'debian-gnome', 'debian-kde', 'debian-minimal',
            'fedora-gnome', 'fedora-kde', 'fedora-minimal',
            'nixos-gnome', 'nixos-kde', 'nixos-minimal',
            'ubuntu-gnome', 'ubuntu-minimal',
        }
        self.assertEqual(set(entries), expected_profiles)
        self.assertNotIn('omarchy-hyprland', entries)
        supported = set(json.loads((ROOT/'keys/supported-models.json').read_bytes())['supported'])
        for profile, records in entries.items():
            self.assertEqual(len(records), 1, profile)
            rec = records[0]
            self.assertEqual(rec['commit'], '5da62c72dd9c110c374f9bf19a4f3fec03bdc0e5')
            self.assertEqual(set(rec['channels']), {'testing', 'rc'})
            self.assertIsNotNone(rec['metadata_digest'])
            self.assertTrue(rec['offered_models'] <= supported, profile)
            # Match against a synthetic catalog with the recorded digests without reading site/.
            synthetic = {
                'schemaVersion': 5, 'channel': 'rc', 'sequence': 1, 'issuedAt': '2026-12-27T00:00:00Z',
                'models': [{
                    'deviceIdentifier': m, 'status': 'enabled', 'installationProfile': profile,
                    'payloadDigest': rec['payload_digest'], 'metadataDigest': rec['metadata_digest'],
                } for m in sorted(rec['offered_models'])],
            }
            empty_holds = self.root/'empty-holds.json'
            empty_holds.write_text('{}')
            self.assertEqual(module.match_legacy(synthetic, entries, empty_holds), rec)

    def test_legacy_rollback_still_enforces_signature_sequence_and_schema(self):
        legacy, held_path = self._write_legacy({
            ARCH: [{
                'commit': '1' * 40,
                'payload_digest': 'sha256:' + OLD,
                'channels': ['testing', 'rc'],
                'offered_models': ['apple,j313'],
            }],
        })
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1000,
                    held_file=held_path, legacy_file=legacy)
        good = json.loads(self.signed.read_text())
        digest = next(iter(good))
        targets, _ = module.plan(self.site, self.earlier, [ARCH], rc.pinned_public(),
                                 held_file=held_path, legacy_file=legacy)
        catalog = targets[digest][0]
        # Non-advancing sequence refused on legacy rollback.
        self.write(self.root/'forged-seq', {**catalog, 'sequence': 400}, plain=False)
        forged_seq = json.loads((self.root/'forged-seq/catalog.signed.json').read_text())
        self.signed.write_text(json.dumps({**good, digest: forged_seq}))
        self.refused('does not advance', module.apply, self.site, self.earlier, [ARCH], self.signed,
                     held_file=held_path, legacy_file=legacy)
        # Wrong signature refused on legacy rollback.
        self.write(self.root/'forged-sig', {**catalog, 'sequence': 1000}, plain=False, key=self.new_key('other2.pem'))
        forged_sig = json.loads((self.root/'forged-sig/catalog.signed.json').read_text())
        self.signed.write_text(json.dumps({**good, digest: forged_sig}))
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            module.apply(self.site, self.earlier, [ARCH], self.signed,
                         held_file=held_path, legacy_file=legacy)
        # Duplicate keys and invalid neo_pre_gate refused in legacy allowlist.
        bad = self.root/'bad-legacy.json'
        bad.write_text('{"schema": 1, "schema": 1, "profiles": {}}')
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            module.load_legacy_rollback(bad)
        bad.write_text(json.dumps({
            'schema': 1,
            'profiles': {ARCH: [{
                'commit': '1' * 40, 'payload_digest': 'sha256:' + OLD,
                'channels': ['testing'], 'neo_pre_gate': True, 'offered_models': ['apple,j313'],
            }]},
        }))
        with self.assertRaisesRegex(ValueError, 'neo_pre_gate'):
            module.load_legacy_rollback(bad)


if __name__ == '__main__':
    unittest.main()
