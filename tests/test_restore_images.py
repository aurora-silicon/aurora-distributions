"""Going back to earlier images: the same rows, a new sequence, only the named profiles."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('restore_images', ROOT/'scripts/restore-images.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
rc = module.rc

ARCH, FEDORA = 'arch-kde', 'fedora-gnome'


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
        self.serve('7.3', 100, held=('apple,j514c',))
        shutil.copytree(self.site, self.earlier)
        self.serve('7.4', 500)

    def new_key(self, name):
        path = self.root/name
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(path)], check=True)
        return path

    def catalog(self, channel, sequence, profile, image, held=()):
        return {'schemaVersion': 5, 'sequence': sequence, 'issuedAt': '2026-12-21T00:00:00Z', 'channel': channel,
                'models': [{'deviceIdentifier': model, 'status': 'disabled' if model in held else 'enabled',
                            'installationProfile': profile, 'payloadDigest': image}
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
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1000)
        self.assertEqual(self.tree(), before)
        module.apply(self.site, self.earlier, [ARCH], self.signed)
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

    def test_the_root_copy_follows_fedora_gnome(self):
        module.sign(self.site, self.earlier, [ARCH, FEDORA], self.key, self.signed, now=1000)
        module.apply(self.site, self.earlier, [ARCH, FEDORA], self.signed)
        for name in ('channels/rc/catalog.signed.json', 'channels/testing/catalog.signed.json', 'catalog.json'):
            self.assertEqual((self.site/name).read_bytes(), (self.site/'Profiles'/FEDORA/name).read_bytes())

    def test_the_sequence_rises_even_with_a_slow_clock(self):
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1)
        module.apply(self.site, self.earlier, [ARCH], self.signed)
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

    def test_nothing_to_restore_is_refused(self):
        self.refused('no Beta images at main', module.sign, self.site, self.earlier, ['nixos-kde'], self.key, self.signed)
        shutil.rmtree(self.earlier/'Profiles'/ARCH)
        self.refused('no Beta images at the earlier', module.sign, self.site, self.earlier, [ARCH], self.key, self.signed)

    def test_apply_takes_only_the_earlier_catalogs(self):
        module.sign(self.site, self.earlier, [ARCH], self.key, self.signed, now=1000)
        self.refused('other catalogs', module.apply, self.site, self.earlier, [ARCH, FEDORA], self.signed)
        good = json.loads(self.signed.read_text())
        digest = next(iter(good))
        catalog = module.plan(self.site, self.earlier, [ARCH], rc.pinned_public())[digest][0]
        offered = {**catalog, 'sequence': 1000,
                   'models': [{**row, 'status': 'enabled'} for row in catalog['models']]}
        for message, changed, key in (('not the earlier', offered, None),
                                      ('does not advance', {**catalog, 'sequence': 400}, None)):
            self.write(self.root/'forged', changed, plain=False, key=key)
            forged = json.loads((self.root/'forged/catalog.signed.json').read_text())
            self.signed.write_text(json.dumps({**good, digest: forged}))
            with self.subTest(message):
                self.refused(message, module.apply, self.site, self.earlier, [ARCH], self.signed)
        self.write(self.root/'forged', {**catalog, 'sequence': 1000}, plain=False, key=self.new_key('other.pem'))
        self.signed.write_text(json.dumps({**good, digest: json.loads((self.root/'forged/catalog.signed.json').read_text())}))
        before = self.tree()
        with self.assertRaises((ValueError, subprocess.CalledProcessError)):
            module.apply(self.site, self.earlier, [ARCH], self.signed)
        self.assertEqual(self.tree(), before)


if __name__ == '__main__':
    unittest.main()
