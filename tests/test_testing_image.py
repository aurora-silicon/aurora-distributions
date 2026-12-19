import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class TestingImageTests(unittest.TestCase):
    def setUp(self):
        source = (ROOT / '.github/workflows/build-payload.yml').read_text()
        step = source.split('      - name: Authenticate the completed image build\n', 1)[1]
        step = step.split('      - name:', 1)[0]
        self.assertIn("inputs.edge-train-revision == ''", step)
        self.assertIn("inputs.neo-edge-evidence == ''", step)
        self.script = '\n'.join(
            line[10:] for line in step.rsplit("python3 - <<'PY'\n", 1)[1].split('\n          PY', 1)[0].splitlines()
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.files = self.root / 'filesystems'
        self.files.mkdir()

    def run_check(self, profile, image_profile=None, optimize=False):
        (self.files / 'image.json').write_text(json.dumps({
            'installation_profile': image_profile or profile,
        }))
        return subprocess.run(
            [sys.executable, '-O' if optimize else '-B', '-c', self.script],
            cwd=self.root, env=dict(os.environ, PROFILE=profile), capture_output=True, text=True,
        )

    def test_testing_images(self):
        profiles = [f'{distro}-{desktop}' for distro in ('nixos', 'fedora', 'arch', 'debian')
                    for desktop in ('gnome', 'minimal', 'kde')] + ['ubuntu-gnome', 'ubuntu-minimal']
        for profile in profiles:
            with self.subTest(profile=profile):
                result = self.run_check(profile)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_edge_proof_prevents_testing_publication(self):
        (self.files / 'edge-image-proof.json').write_text('{}')
        for profile in ('nixos-kde', 'fedora-kde', 'arch-kde', 'debian-kde', 'ubuntu-gnome'):
            for optimize in (False, True):
                with self.subTest(profile=profile, optimize=optimize):
                    result = self.run_check(profile, optimize=optimize)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('Edge image', result.stderr)

    def test_wrong_profile(self):
        result = self.run_check('nixos-kde', 'nixos-minimal', optimize=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('profile', result.stderr)


if __name__ == '__main__':
    unittest.main()
