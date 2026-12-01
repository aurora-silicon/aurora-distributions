import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import check_catalog_urls as checker  # noqa: E402


class CatalogUrlCheckTests(unittest.TestCase):
    def test_multipart_checks_parts_and_metadata_only(self):
        catalog = {
            'schemaVersion': 5,
            'models': [
                {
                    'deviceIdentifier': 'apple,j613',
                    'status': 'enabled',
                    'metadataArtifact': {
                        'sourceURL': 'https://example.invalid/meta.json',
                        'fileName': 'meta.json',
                        'sizeBytes': 100,
                    },
                    'payloadArtifact': {
                        'sourceURL': 'https://example.invalid/unshipped-whole.zip',
                        'fileName': 'unshipped-whole.zip',
                        'sizeBytes': 300,
                        'parts': [
                            {
                                'sourceURL': 'https://example.invalid/unshipped-whole.zip.part00',
                                'fileName': 'unshipped-whole.zip.part00',
                                'sizeBytes': 200,
                            },
                            {
                                'sourceURL': 'https://example.invalid/unshipped-whole.zip.part01',
                                'fileName': 'unshipped-whole.zip.part01',
                                'sizeBytes': 100,
                            },
                        ],
                    },
                }
            ],
        }
        assets = checker.catalog_asset_urls(catalog)
        self.assertEqual(
            assets,
            {
                'https://example.invalid/meta.json': 100,
                'https://example.invalid/unshipped-whole.zip.part00': 200,
                'https://example.invalid/unshipped-whole.zip.part01': 100,
            },
        )
        self.assertNotIn('https://example.invalid/unshipped-whole.zip', assets)

    def test_single_file_payload_checks_source_url(self):
        catalog = {
            'schemaVersion': 5,
            'models': [
                {
                    'deviceIdentifier': 'apple,j613',
                    'status': 'enabled',
                    'metadataArtifact': {
                        'sourceURL': 'https://example.invalid/meta.json',
                        'fileName': 'meta.json',
                        'sizeBytes': 50,
                    },
                    'payloadArtifact': {
                        'sourceURL': 'https://example.invalid/whole.zip',
                        'fileName': 'whole.zip',
                        'sizeBytes': 500,
                    },
                },
                {
                    'deviceIdentifier': 'apple,j413',
                    'status': 'disabled',
                    'metadataArtifact': {
                        'sourceURL': 'https://example.invalid/ignored.json',
                        'fileName': 'ignored.json',
                        'sizeBytes': 10,
                    },
                },
            ],
        }
        self.assertEqual(
            checker.catalog_asset_urls(catalog),
            {
                'https://example.invalid/meta.json': 50,
                'https://example.invalid/whole.zip': 500,
            },
        )

    def test_collect_site_assets_reads_plain_and_signed_envelopes(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = Path(tmp)
            plain = {
                'schemaVersion': 5,
                'models': [
                    {
                        'status': 'enabled',
                        'metadataArtifact': {
                            'sourceURL': 'https://example.invalid/a.json',
                            'sizeBytes': 12,
                        },
                    }
                ],
            }
            signed = {
                'schemaVersion': 5,
                'models': [
                    {
                        'status': 'enabled',
                        'metadataArtifact': {
                            'sourceURL': 'https://example.invalid/b.json',
                            'sizeBytes': 34,
                        },
                    }
                ],
            }
            (site / 'catalog.json').write_text(json.dumps(plain))
            envelope = {
                'schema_version': 1,
                'catalog': base64.b64encode(json.dumps(signed).encode()).decode(),
                'signature': base64.b64encode(b'\0' * 64).decode(),
            }
            (site / 'catalog.signed.json').write_text(json.dumps(envelope))
            self.assertEqual(
                checker.collect_site_assets(site),
                {
                    'https://example.invalid/a.json': 12,
                    'https://example.invalid/b.json': 34,
                },
            )

    def test_conflicting_sizes_fail_closed(self):
        catalog = {
            'schemaVersion': 5,
            'models': [
                {
                    'status': 'enabled',
                    'metadataArtifact': {
                        'sourceURL': 'https://example.invalid/meta.json',
                        'sizeBytes': 10,
                    },
                },
                {
                    'status': 'enabled',
                    'metadataArtifact': {
                        'sourceURL': 'https://example.invalid/meta.json',
                        'sizeBytes': 20,
                    },
                },
            ],
        }
        with self.assertRaisesRegex(ValueError, 'conflicting declared sizes'):
            checker.catalog_asset_urls(catalog)

    def test_verify_asset_urls_catches_404_and_size_mismatch(self):
        assets = {
            'https://example.invalid/ok.bin': 100,
            'https://example.invalid/missing.bin': 200,
            'https://example.invalid/wrong-size.bin': 300,
        }

        def fake_head(url):
            if url.endswith('ok.bin'):
                return 200, 100
            if url.endswith('missing.bin'):
                raise urllib.error.HTTPError(url, 404, 'Not Found', None, None)
            return 200, 301

        with self.assertRaises(ValueError) as ctx:
            checker.verify_asset_urls(assets, head=fake_head, workers=2)
        message = str(ctx.exception)
        self.assertIn('missing.bin: HTTP 404', message)
        self.assertIn('wrong-size.bin: Content-Length 301 != declared sizeBytes 300', message)
        self.assertNotIn('ok.bin', message)

    def test_verify_asset_urls_passes_when_all_match(self):
        assets = {
            'https://example.invalid/a.bin': 10,
            'https://example.invalid/b.bin': 20,
        }
        count = checker.verify_asset_urls(
            assets, head=lambda url: (200, assets[url]), workers=2
        )
        self.assertEqual(count, 2)


if __name__ == '__main__':
    unittest.main()
