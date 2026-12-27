"""No family exception, direct adopter or partial promotion may skip first start."""

import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from qa_fixtures import first_start, write_qa

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from firstboot_qa_gate import validate_adoption_qa, validate_promotion_qa  # noqa: E402


class FirstStartTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.profile = 'arch-kde'
        self.item = dict(repository='aurora-silicon/alarm-aurora', tag='payload-arch-kde-42')
        self.path = write_qa(Path(temporary.name), [self.item])
        self.receipt = json.loads(self.path.read_bytes())
        self.entry = self.receipt['profiles'][self.profile]
        self.entry['families']['A18 Pro'].update(status='known-gap', release_note='No lab row',
                                                issue='https://github.com/example/repo/issues/1')
        self.cases = self.entry['first_start']
        self.catalog = {'models': [
            {'installationProfile': self.profile, 'payloadDigest': 'sha256:' + 'a' * 64, 'payloadArtifact': {
                'sourceURL': 'https://github.com/aurora-silicon/alarm-aurora/releases/download/'
                             'payload-arch-kde-42/payload.zip'}}]}

    def reject(self):
        self.path.write_text(json.dumps(self.receipt))
        with self.assertRaisesRegex(ValueError, 'first_start'):
            validate_adoption_qa(self.path, [self.item], catalogs={self.profile: self.catalog})
        with self.assertRaisesRegex(ValueError, 'first_start'):
            validate_promotion_qa(self.path, {self.profile: (json.dumps(self.catalog).encode(), self.catalog)})

    def test_neither_kind_of_evidence_can_be_waived(self):
        for key in ('lab', 'emulation', 'payload_sha256'):
            with self.subTest(key=key):
                removed = self.cases.pop(key)
                self.reject()
                self.cases[key] = removed
        del self.entry['first_start']
        self.reject()

    def test_every_board_and_independent_neo_variant_is_required(self):
        rows = self.cases['emulation']
        for index, row in enumerate(rows):
            with self.subTest(board=row['board'], cpu=row['cpu_variant'], variant=row['variant']):
                rows.pop(index)
                self.reject()
                rows.insert(index, row)
        rows.append(rows[0])
        self.reject()

    def test_all_public_chip_variants_in_any_order(self):
        rows = self.cases['emulation']
        self.assertEqual(len(rows), 103)
        self.assertEqual(len({(r['board'], r['cpu_variant']) for r in rows}), 100)
        rows.reverse()
        self.path.write_text(json.dumps(self.receipt))
        validate_adoption_qa(self.path, [self.item], catalogs={self.profile: self.catalog})
        validate_promotion_qa(self.path, {self.profile: (json.dumps(self.catalog).encode(), self.catalog)})

    def test_valid_count_cannot_substitute_another_cpu_variant(self):
        rows = self.cases['emulation']
        row = next(r for r in rows if r['board'] == 'j713' and r['cpu_variant'] == '10c-8g')
        for value in ('10c-10g', '10c-9g', 'ten', [], None):
            with self.subTest(cpu=value):
                row['cpu_variant'] = value
                self.reject()
        del row['cpu_variant']
        self.reject()

    def test_template_and_linux_count_must_follow_the_selected_case(self):
        row = self.cases['emulation'][0]
        for key, bad in (('stage1_template_sha256', 'b' * 64), ('linux_cpu_count', 99),
                         ('linux_cpu_count', str(row['linux_cpu_count'])), ('linux_cpu_count', True)):
            original = row[key]
            with self.subTest(key=key, bad=bad):
                row[key] = bad
                self.reject()
                del row[key]
                self.reject()
                row[key] = original
        del self.cases['lab']['stage1_template_sha256']
        self.reject()

    def test_one_case_per_board_is_no_longer_enough(self):
        rows = self.cases['emulation']
        self.cases['emulation'] = list({(row['board'], row['variant']): row for row in rows}.values())
        self.assertEqual(len(self.cases['emulation']), 68)
        self.reject()

    def test_gpu_only_changes_can_share_an_adt_but_need_separate_logs(self):
        rows = self.cases['emulation']
        small, large = [r for r in rows if r['board'] == 'j713']
        small['adt_sha256'] = large['adt_sha256']
        small['handoff_sha256'] = large['handoff_sha256']
        self.path.write_text(json.dumps(self.receipt))
        validate_adoption_qa(self.path, [self.item], catalogs={self.profile: self.catalog})
        small['log_sha256'] = large['log_sha256']
        self.reject()

    def test_same_payload_requires_same_uboot_and_neo_cases_need_distinct_handoffs(self):
        neo = {r['variant']: r for r in self.cases['emulation'] if r['board'] == 'j700'}
        row = neo['noreader-ave1']
        for field, value in [('uboot_sha256', 'a'*64),
                             ('handoff_sha256', neo['reader-ave1']['handoff_sha256']),
                             ('handoff_sha256', neo['noreader-ave']['handoff_sha256'])]:
            with self.subTest(field=field):
                original = row[field]
                row[field] = value
                self.reject()
                row[field] = original

    def test_different_cpu_counts_require_distinct_handoffs(self):
        rows = self.cases['emulation']
        for board in ('j514s', 'j833ct'):
            first, second = [r for r in rows if r['board'] == board]
            self.assertNotEqual(first['linux_cpu_count'], second['linux_cpu_count'])
            previous = second['handoff_sha256']
            second['handoff_sha256'] = first['handoff_sha256']
            with self.subTest(board=board):
                self.reject()
            second['handoff_sha256'] = previous

    def test_trial_uses_configured_stage1_and_has_no_regressions(self):
        lab = self.cases['lab']
        for change in (dict(regressions=['guest differed']), dict(regressions=None),
                       dict(stage1_sha256=lab['stage1_template_sha256'])):
            with self.subTest(change=change):
                self.cases['lab'] = lab | change
                self.reject()

    def test_cpu_reader_and_encoder_changes_require_distinct_adts(self):
        rows = self.cases['emulation']
        a, b = [r for r in rows if r['board'] == 'j514s']
        neo = {r['variant']: r for r in rows if r['board'] == 'j700'}
        for first, second in ((a, b), (neo['reader-ave'], neo['reader-ave1']),
                              (neo['reader-ave'], neo['noreader-ave'])):
            original = first['adt_sha256']
            first['adt_sha256'] = second['adt_sha256']
            self.reject()
            first['adt_sha256'] = original

    def test_reusing_one_mac_or_capture_for_another_case_is_refused(self):
        rows = self.cases['emulation']
        for field in ('adt_sha256', 'handoff_sha256', 'log_sha256', 'board'):
            with self.subTest(field=field):
                previous = rows[1][field]
                rows[1][field] = rows[0][field]
                self.reject()
                rows[1][field] = previous

    def test_kernel_messages_do_not_waive_handoff_regressions(self):
        row = self.cases['emulation'][0]
        for field, bad in [('regressions', ['j700-ave1-active-dart-tunables']),
                           ('regressions', None), ('uboot_sha256', None),
                           ('handoff_sha256', 'unknown'), ('kernel_release', 'unrelated')]:
            with self.subTest(field=field):
                previous = row[field]
                row[field] = bad
                self.reject()
                row[field] = previous

    def test_partial_handoff_or_other_image_is_refused(self):
        for row in (self.cases['lab'], self.cases['emulation'][0]):
            for field, value in [('status', 'known-gap'), ('status', 'fail'), ('stages', ['menu', 'kernel']),
                                 ('stages', ['stage2', 'u-boot', 'menu']), ('menu', 'host'),
                                 ('menu_sha256', 'x'), ('log_sha256', None), ('boot_sha256', 'abc'),
                                 ('payload_sha256', 'b' * 64), ('menu_sha256', 'b' * 64)]:
                with self.subTest(field=field, value=value):
                    before = copy.deepcopy(row)
                    row[field] = value
                    self.reject()
                    row.clear()
                    row.update(before)

    def test_regression_rows_preserve_both_firmware_measurements(self):
        lab = self.cases['lab']
        for system, stub in [('26.6.2', '26.6.2'), ('mBoot-12345.6.7', '27.2'),
                             ('27.3.1', 'iBoot-12345.6.7')]:
            with self.subTest(system=system, stub=stub):
                lab.update(system_firmware=system, stub_firmware=stub)
                self.path.write_text(json.dumps(self.receipt))
                validate_adoption_qa(self.path, [self.item], catalogs={self.profile: self.catalog})
                validate_promotion_qa(self.path, {self.profile: (json.dumps(self.catalog).encode(), self.catalog)})

    def test_missing_or_malformed_lab_observations_are_refused(self):
        lab = self.cases['lab']
        bad_firmware = ('unknown', '27', '27.', '27..2', '27.2 beta', 'mBoot-', 'iBoot-unknown', 27.2)
        for field, invalid in [
            ('system_firmware', bad_firmware), ('stub_firmware', bad_firmware),
            ('root_type', ('ext4', 'tmpfs', True)),
            ('root_path', ('/', '/home', 'root', ['/root'])),
            ('esp_clean_sha256', (True, [], 'a' * 63, 'a' * 65, 'A' * 64, 'g' * 64, 'sha256:' + 'a' * 64)),
            ('stage2', ('   ', 'unknown', 'bad version', 23)),
            ('observed_at', ('2026-02-29T00:00:00+00:00', '2026-12-27T04:35:00',
                             '2026-12-27T04:35:00Z', '2026-12-27T04:35:00+11:00',
                             '2026-12-27T04:35+00:00', '2026-12-27T04:35:00.100+00:00')),
        ]:
            original = lab.pop(field)
            with self.subTest(missing=field):
                self.reject()
            for value in (None, '', *invalid):
                with self.subTest(field=field, value=value):
                    lab[field] = value
                    self.reject()
            lab[field] = original

    def test_no_host_loader_or_unrecovered_trial_can_pass(self):
        lab = self.cases['lab']
        for key, value in [('board', 'j700'), ('board', 'j413'), ('lab', 'unknown'),
                           ('boot_sha256', 'b' * 64), ('stage1_sha256', ''), ('menu', 'grub'),
                           ('menu_sha256', 'c' * 64), ('returned', False), ('one_shot', False),
                           ('watchdog', 1), ('internal_ssd', 'true')]:
            with self.subTest(key=key):
                original, lab[key] = lab[key], value
                self.reject()
                lab[key] = original

    def test_capture_cannot_be_reassigned_between_profiles_of_the_same_delivery(self):
        items = [self.item, dict(self.item, tag='payload-arch-gnome-43')]
        path = write_qa(self.path.parent, items)
        receipt = json.loads(path.read_bytes())
        proof = receipt['profiles']['arch-gnome']['first_start']
        catalog = copy.deepcopy(self.catalog)
        model = catalog['models'][0]
        model['installationProfile'] = 'arch-gnome'
        model['payloadArtifact']['sourceURL'] = model['payloadArtifact']['sourceURL'].replace(
            self.item['tag'], items[1]['tag'])
        catalogs = {self.profile: self.catalog, 'arch-gnome': catalog}
        sources = {k: (json.dumps(v).encode(), v) for k, v in catalogs.items()}
        # A second profile alias may present the same observations in any order.
        proof['emulation'].reverse()
        path.write_text(json.dumps(receipt))
        validate_adoption_qa(path, items, catalogs=catalogs)
        validate_promotion_qa(path, sources)
        for row, field, value in (
                (proof['emulation'][0], 'adt_sha256', 'b' * 64),
                (proof['emulation'][0], 'handoff_sha256', 'c' * 64),
                (proof['lab'], 'stub_firmware', '27.1'),
                (proof['lab'], 'esp_clean_sha256', 'e' * 64),
                (proof['lab'], 'stage1_sha256', 'd' * 64)):
            with self.subTest(field=field):
                original, row[field] = row[field], value
                path.write_text(json.dumps(receipt))
                with self.assertRaisesRegex(ValueError, 'different first-start measurements'):
                    validate_adoption_qa(path, items, catalogs=catalogs)
                with self.assertRaisesRegex(ValueError, 'different first-start measurements'):
                    validate_promotion_qa(path, sources)
                row[field] = original

    def test_different_zips_need_independent_captures_across_the_set(self):
        self.check_independent_logs(first_start('b'*64, 'limine'), 'across different ZIPs')

    def test_one_zip_with_two_installers_needs_separate_first_starts(self):
        self.cases['metadata_sha256'] = 'b' * 64
        self.catalog['models'][0]['metadataDigest'] = 'sha256:' + self.cases['metadata_sha256']
        second = first_start(self.cases['payload_sha256'], 'limine', metadata='c' * 64)
        self.check_independent_logs(second, 'different installer metadata')

    def check_independent_logs(self, second, message):
        profile = 'arch-gnome'
        item = dict(self.item, tag='payload-arch-gnome-43')
        self.receipt['profiles'][profile] = dict(self.entry, **item, first_start=second)
        catalog = copy.deepcopy(self.catalog)
        model = catalog['models'][0]
        model.update(installationProfile=profile, payloadDigest='sha256:' + second['payload_sha256'])
        if 'metadata_sha256' in second:
            model['metadataDigest'] = 'sha256:' + second['metadata_sha256']
        model['payloadArtifact']['sourceURL'] = model['payloadArtifact']['sourceURL'].replace(
            self.item['tag'], item['tag'])
        catalogs = {self.profile: self.catalog, profile: catalog}
        sources = {k: (json.dumps(v).encode(), v) for k, v in catalogs.items()}
        self.path.write_text(json.dumps(self.receipt))
        validate_adoption_qa(self.path, [self.item, item], catalogs=catalogs)
        validate_promotion_qa(self.path, sources)
        for source, target in ((self.cases['lab'], second['lab']),
                               (self.cases['emulation'][0], second['emulation'][0])):
            original = target['log_sha256']
            target['log_sha256'] = source['log_sha256']
            self.path.write_text(json.dumps(self.receipt))
            with self.assertRaisesRegex(ValueError, message):
                validate_adoption_qa(self.path, [self.item, item], catalogs=catalogs)
            with self.assertRaisesRegex(ValueError, message):
                validate_promotion_qa(self.path, sources)
            target['log_sha256'] = original

    def test_catalog_requires_the_exact_profile_even_for_direct_validation(self):
        model = self.catalog['models'][0]
        for profile in ('other', '', None):
            with self.subTest(profile=profile):
                self.catalog['models'] = [model, dict(model, installationProfile=profile)]
                self.reject()
        self.catalog['models'] = [dict(model)]
        del self.catalog['models'][0]['installationProfile']
        self.reject()
        for catalogs in ({}, {self.profile: None}):
            with self.assertRaisesRegex(ValueError, 'missing signed catalog'):
                validate_adoption_qa(self.path, [self.item], catalogs=catalogs)

    def test_promotion_checks_the_catalog_object_against_the_signed_bytes(self):
        raw = json.dumps(self.catalog).encode()
        for catalog in (None, {'models': [dict(self.catalog['models'][0], installationProfile='other')]}):
            with self.subTest(catalog=catalog), self.assertRaisesRegex(ValueError, 'signed bytes'):
                validate_promotion_qa(self.path, {self.profile: (raw, catalog)})

    def test_signed_release_must_match_every_payload_source(self):
        model = self.catalog['models'][0]
        original = model['payloadArtifact']['sourceURL']
        for wrong in (original.replace('alarm-aurora', 'other'), original.replace('42/', '421/'), '', None):
            with self.subTest(wrong=wrong):
                self.catalog['models'] = [model, dict(model, payloadArtifact={'sourceURL': wrong})]
                self.reject()
        self.catalog['models'] = [dict(model, payloadArtifact={'sourceURL': original.replace('alarm-aurora', 'other')})]
        self.reject()
        self.catalog['models'][0]['payloadArtifact']['sourceURL'] = original.replace('42/', '421/')
        self.catalog['note'] = original
        with self.assertRaisesRegex(ValueError, 'not referenced'):
            validate_promotion_qa(self.path, {self.profile: (json.dumps(self.catalog).encode(), self.catalog)})

    def test_split_zip_sources_must_belong_to_the_same_release(self):
        artifact = self.catalog['models'][0]['payloadArtifact']
        url = artifact['sourceURL']
        artifact['parts'] = [{'sourceURL': url + '.001'}, {'sourceURL': url + '.002'}]
        validate_adoption_qa(self.path, [self.item], catalogs={self.profile: self.catalog})
        for wrong in (url.replace('alarm-aurora', 'other'), url.replace('42/', '421/'), '', None):
            with self.subTest(wrong=wrong):
                artifact['parts'][1]['sourceURL'] = wrong
                self.reject()

    def test_promotion_can_bind_by_testing_hash_without_conflicting_release_claims(self):
        raw = json.dumps(self.catalog).encode()
        self.entry['testing_catalog_sha256'] = hashlib.sha256(raw).hexdigest()
        del self.entry['tag'], self.entry['repository']
        self.path.write_text(json.dumps(self.receipt))
        validate_promotion_qa(self.path, {self.profile: (raw, self.catalog)})
        self.entry.update(self.item, repository='another/repository')
        self.path.write_text(json.dumps(self.receipt))
        with self.assertRaisesRegex(ValueError, 'repository differs'):
            validate_promotion_qa(self.path, {self.profile: (raw, self.catalog)})

    def test_metadata_only_refresh_binds_the_original_zip_and_refreshed_metadata(self):
        model = self.catalog['models'][0]
        self.item['tag'] += '-models65'
        self.entry.update(self.item)
        base = model['payloadArtifact']['sourceURL'].rsplit('/', 1)[0]
        self.cases['metadata_sha256'] = 'b' * 64
        model['metadataDigest'] = 'sha256:' + self.cases['metadata_sha256']
        model['metadataArtifact'] = {'sourceURL': base + '-models65/installer-data-arch-kde.json'}
        self.path.write_text(json.dumps(self.receipt))
        validate_adoption_qa(self.path, [self.item], catalogs={self.profile: self.catalog})
        validate_promotion_qa(self.path, {self.profile: (json.dumps(self.catalog).encode(), self.catalog)})
        self.catalog['models'].append(dict(model, metadataArtifact={'sourceURL': base + '/old.json'}))
        self.reject()

    def test_omitting_trial_metadata_only_works_without_an_installer(self):
        model = self.catalog['models'][0]
        self.path.write_text(json.dumps(self.receipt))
        validate_adoption_qa(self.path, [self.item], catalogs={self.profile: self.catalog})
        validate_promotion_qa(self.path, {self.profile: (json.dumps(self.catalog).encode(), self.catalog)})
        for declared in ({'metadataDigest': 'sha256:' + 'b' * 64}, {'metadataArtifact': {}},
                         {'metadataArtifact': None, 'metadataDigest': None}):
            with self.subTest(declared=declared):
                self.catalog['models'] = [model, dict(model, status='disabled', **declared)]
                self.reject()

    def test_same_zip_requires_the_measured_installer_on_every_board(self):
        self.cases['metadata_sha256'] = 'b' * 64
        model = self.catalog['models'][0]
        model['metadataDigest'] = 'sha256:' + self.cases['metadata_sha256']
        held = dict(model, status='disabled')
        self.catalog['models'].append(held)
        self.path.write_text(json.dumps(self.receipt))
        validate_adoption_qa(self.path, [self.item], catalogs={self.profile: self.catalog})
        validate_promotion_qa(self.path, {self.profile: (json.dumps(self.catalog).encode(), self.catalog)})
        del self.cases['metadata_sha256']
        self.reject()
        self.cases['metadata_sha256'] = 'b' * 64
        held['metadataDigest'] = 'sha256:' + 'c' * 64
        self.reject()
        del held['metadataDigest']
        self.reject()
        held['metadataDigest'] = model['metadataDigest']
        for bad in (None, '', 'B' * 64, 'c' * 64):
            self.cases['metadata_sha256'] = bad
            with self.subTest(bad=bad):
                self.reject()

    def test_relabeling_a_receipt_cannot_reuse_the_previous_boot_rows(self):
        self.cases['payload_sha256'] = 'b' * 64
        self.catalog['models'][0]['payloadDigest'] = 'sha256:' + 'b' * 64
        self.reject()

    def test_duplicate_json_keys_are_refused(self):
        self.path.write_text(self.path.read_text().replace('"status": "pass"',
                                                           '"status": "fail", "status": "pass"', 1))
        with self.assertRaisesRegex(ValueError, 'duplicate QA receipt field'):
            validate_adoption_qa(self.path, [self.item])

    def test_mixed_catalog_is_refused_even_with_same_release_tag(self):
        self.catalog['models'].append(dict(self.catalog['models'][0], payloadDigest='sha256:' + 'b' * 64))
        self.reject()

    def test_restore_and_offer_carry_channel_receipts_at_both_steps(self):
        for name in ('restore-images', 'withhold-models'):
            flow = yaml.load((ROOT / f'.github/workflows/{name}.yml').read_text(), Loader=yaml.BaseLoader)
            for job, command in [('sign', 'sign'), ('adopt', 'apply')]:
                steps = flow['jobs'][job]['steps']
                step, = [s for s in steps if f'scripts/{name}.py {command}' in s.get('run', '')]
                with self.subTest(name=name, command=command):
                    body = step['run']
                    self.assertIn('"${qa[@]}"', body)
                    subprocess.run(['bash', '-n'], input=body, text=True, check=True)
                    for field in ('testing_qa', 'rc_qa'):
                        self.assertIn(field, flow['on']['workflow_dispatch']['inputs'])
                        self.assertIn(f'inputs.{field}', step['env'][field.upper()])
                        self.assertIn(f'--{field.replace("_", "-")} "${field.upper()}"', body)
                    if name == 'withhold-models':
                        self.assertIn('--qa-receipt "$QA_RECEIPT"', body)
                    if command == 'apply':
                        # The verified Neo pass is recorded at the site root.
                        pattern = body.split("grep -Ev '", 1)[1].split("'", 1)[0]
                        paths = ('site/installer/rc-promotion.json', 'site/installer/channels/rc/catalog.json',
                                 'site/installer/Profiles/arch-kde/rc-promotion.json', 'keys/held-models.json')
                        check = subprocess.run(['grep', '-Ev', pattern], input='\n'.join(paths) + '\n',
                                               text=True, capture_output=True, check=True)
                        self.assertEqual(check.stdout.splitlines(), list(paths[2:]))

    def test_single_delivery_retry_keeps_the_original_qa_inputs(self):
        flow = yaml.load((ROOT / '.github/workflows/adopt-delivery.yml').read_text(), Loader=yaml.BaseLoader)
        record, = [step for step in flow['jobs']['adopt']['steps'] if step.get('id') == 'record']
        self.assertEqual(record['env']['QA_RECEIPT'], '${{ inputs.qa-receipt }}')
        body = record['run']
        subprocess.run(['bash', '-n'], input=body, text=True, check=True)
        retry = body.split('git fetch origin main', 1)[1].split('git rebase origin/main', 1)[0]
        self.assertIn('git --literal-pathspecs diff --quiet "$GITHUB_SHA" origin/main -- "$QA_RECEIPT"', retry)
        self.assertIn('firstboot_qa_gate', retry)
        self.assertIn('channel_policy', retry)
        self.assertIn('neo_edge', retry)
        self.assertIn('exit 1', retry)
        adopt_step, = [step for step in flow['jobs']['adopt']['steps'] if 'adopt-delivery.py' in step.get('run', '')]
        self.assertLess(
            adopt_step['run'].index('git --literal-pathspecs ls-files --error-unmatch -- "$QA_RECEIPT"'),
            adopt_step['run'].index('scripts/adopt-delivery.py'),
        )

    def test_single_and_edge_dispatches_pass_the_required_receipt(self):
        for name in ('adopt-delivery', 'adopt-edge-set'):
            with self.subTest(name=name):
                flow = yaml.load((ROOT / f'.github/workflows/{name}.yml').read_text(), Loader=yaml.BaseLoader)
                self.assertEqual(flow['on']['workflow_dispatch']['inputs']['qa-receipt']['required'], 'true')
                steps = flow['jobs']['adopt']['steps']
                step, = [step for step in steps if f'scripts/{name}.py' in step.get('run', '')]
                self.assertIn('--qa-receipt "$QA_RECEIPT"', step['run'])
                self.assertEqual(step['env']['QA_RECEIPT'], '${{ inputs.qa-receipt }}')
                result = subprocess.run([sys.executable, str(ROOT / f'scripts/{name}.py')],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertIn('--qa-receipt', result.stderr)


if __name__ == '__main__':
    unittest.main()
