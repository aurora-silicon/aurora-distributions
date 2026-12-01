#!/usr/bin/env python3
"""Verify that every downloadable asset URL in signed catalogs exists and matches its declared size.

Multipart payloads exceed GitHub Releases' 2 GiB asset limit, so only their
`.partNN` assets are uploaded while the whole-file `payloadArtifact.sourceURL`
stays informational for installer lineage compatibility. This check therefore
verifies `metadataArtifact.sourceURL`, every `part.sourceURL` when `parts` is
present, and `payloadArtifact.sourceURL` only for single-file payloads.
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
USER_AGENT = 'aurora-catalog-url-check'


def catalog_asset_urls(catalog):
    """Return a dict mapping each downloadable asset URL in `catalog` to its declared sizeBytes."""
    assets = {}

    def record(url, size):
        if not isinstance(url, str) or not url.startswith('https://'):
            raise ValueError(f'invalid asset URL: {url!r}')
        if url in assets and assets[url] != size:
            raise ValueError(
                f'conflicting declared sizes for {url}: {assets[url]} vs {size}'
            )
        assets[url] = size

    for model in catalog.get('models', []):
        if model.get('status') == 'disabled':
            continue
        metadata = model.get('metadataArtifact')
        if metadata:
            record(metadata.get('sourceURL'), metadata.get('sizeBytes'))
        payload = model.get('payloadArtifact')
        if payload:
            parts = payload.get('parts')
            if parts:
                for part in parts:
                    record(part.get('sourceURL'), part.get('sizeBytes'))
            else:
                record(payload.get('sourceURL'), payload.get('sizeBytes'))
    return assets


def collect_site_assets(site):
    """Collect downloadable asset URLs from every catalog.json and catalog.signed.json under `site`."""
    assets = {}

    def merge(catalog):
        for url, size in catalog_asset_urls(catalog).items():
            if url in assets and assets[url] != size:
                raise ValueError(
                    f'conflicting declared sizes for {url}: {assets[url]} vs {size}'
                )
            assets[url] = size

    for path in sorted(site.rglob('catalog.json')):
        merge(json.loads(path.read_text()))
    for path in sorted(site.rglob('catalog.signed.json')):
        envelope = json.loads(path.read_text())
        raw = base64.b64decode(envelope['catalog'], validate=True)
        merge(json.loads(raw))
    return assets


class HeadRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Preserve HTTP HEAD across redirects (Python 3.12's default drops HEAD to GET)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and req.get_method() == 'HEAD':
            redirected.method = 'HEAD'
        return redirected


HEAD_OPENER = urllib.request.build_opener(HeadRedirectHandler())


def head_asset(url, timeout=30, opener=HEAD_OPENER.open):
    """Return (status, content_length_or_none) for an HTTP HEAD request."""
    request = urllib.request.Request(
        url, method='HEAD', headers={'User-Agent': USER_AGENT}
    )
    with opener(request, timeout=timeout) as response:
        length = response.headers.get('Content-Length') if response.headers else None
        return response.status, (int(length) if length is not None else None)


def check_one(url, expected_size, head=head_asset, retries=1):
    """Check one URL; return None on success or an error string on failure."""
    last_error = None
    for attempt in range(retries + 1):
        try:
            status, content_length = head(url)
            if status != 200:
                return f'{url}: HTTP {status}'
            if expected_size is not None:
                if content_length is None:
                    return (
                        f'{url}: missing Content-Length header '
                        f'(declared sizeBytes {expected_size})'
                    )
                if content_length != expected_size:
                    return (
                        f'{url}: Content-Length {content_length} != '
                        f'declared sizeBytes {expected_size}'
                    )
            return None
        except urllib.error.HTTPError as error:
            last_error = f'{url}: HTTP {error.code}'
            if error.code < 500 or attempt == retries:
                return last_error
        except Exception as error:
            last_error = f'{url}: {error}'
            if attempt == retries:
                return last_error
    return last_error


def verify_asset_urls(assets, head=head_asset, workers=8):
    """HEAD-check every URL in `assets`; raise ValueError listing all failures."""
    if not assets:
        return 0
    items = sorted(assets.items())
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        results = list(pool.map(lambda item: check_one(item[0], item[1], head=head), items))
    failures = [error for error in results if error is not None]
    if failures:
        raise ValueError('broken catalog asset URLs:\n  ' + '\n  '.join(failures))
    return len(items)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', type=Path, default=ROOT / 'site')
    parser.add_argument('--workers', type=int, default=8)
    args = parser.parse_args()
    assets = collect_site_assets(args.site)
    try:
        count = verify_asset_urls(assets, workers=args.workers)
    except ValueError as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    print(f'Verified {count} unique downloadable catalog asset URLs')


if __name__ == '__main__':
    main()
