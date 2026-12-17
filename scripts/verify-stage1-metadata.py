#!/usr/bin/env python3
"""Verify or sign authenticated Stage 1 release channel metadata."""

from __future__ import annotations

import argparse
import datetime
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import stage1_metadata  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")

    verify_p = sub.add_parser("verify", help="Verify published site/stage1/channels metadata")
    verify_p.add_argument("--site", type=Path, default=ROOT / "site")
    verify_p.add_argument("--keys-dir", type=Path, default=ROOT / "keys/stage1-metadata")
    verify_p.add_argument("--check-expiry", action="store_true")

    keys_p = sub.add_parser("verify-keys", help="Check the root, delegation and revocations before approval")
    keys_p.add_argument("--keys-dir", type=Path, default=ROOT / "keys/stage1-metadata")
    keys_p.add_argument("--channel", choices=stage1_metadata.CHANNELS, required=True)

    req_p = sub.add_parser("verify-request", help="Verify an unsigned Stage 1 release request against its zip")
    req_p.add_argument("--request", type=Path, required=True)
    req_p.add_argument("--tag")
    req_p.add_argument("--zip", type=Path, required=True)

    sign_p = sub.add_parser("sign", help="Update and sign a Stage 1 channel manifest")
    sign_p.add_argument("--site", type=Path, default=ROOT / "site")
    sign_p.add_argument("--keys-dir", type=Path, default=ROOT / "keys/stage1-metadata")
    sign_p.add_argument("--channel", choices=stage1_metadata.CHANNELS, required=True)
    sign_p.add_argument("--request", type=Path, required=True)
    sign_p.add_argument("--private-key", type=Path, required=True)
    sign_p.add_argument("--mldsa-private-key", type=Path, required=True)
    sign_p.add_argument("--expiry-days", type=int, default=None)
    sign_p.add_argument("--no-set-default", action="store_true")
    sign_p.add_argument("--replace-releases", action="store_true")

    # Allow bare invocation matching verify-channel-catalogs.py (--site ... --keys-dir ...).
    if argv is None:
        argv = sys.argv[1:]
    if not argv or argv[0].startswith("-"):
        argv = ["verify", *argv]

    args = parser.parse_args(argv)
    if args.command == "verify":
        count = stage1_metadata.verify_site(
            args.site, args.keys_dir, check_expiry=args.check_expiry
        )
        print(f"Verified {count} Stage 1 release channel(s)")
        return 0

    if args.command == "verify-keys":
        keys = stage1_metadata.load_channel_keys(args.keys_dir, args.channel)
        now = datetime.datetime.now(datetime.timezone.utc)
        active = [fp for fp, key in keys.items() if key.start <= now < key.end]
        if not active:
            raise ValueError("no active Stage 1 delegation")
        print(f"Verified {args.channel} delegation(s): {', '.join(active)}")
        return 0

    if args.command == "verify-request":
        rel = stage1_metadata.load_release_request(args.request)
        if args.tag is not None and rel["tag"] != args.tag:
            raise ValueError("request tag differs from selected release")
        stage1_metadata.verify_stage1_zip(args.zip, rel)
        print(
            f"Verified Stage 1 request {rel['tag']} "
            f"(archive={rel['archive']['sha256'][:12]}, aura.bin={rel['members']['aura.bin']['sha256'][:12]})"
        )
        return 0

    if args.command == "sign":
        manifest = stage1_metadata.build_and_sign_channel(
            site=args.site,
            keys_dir=args.keys_dir,
            channel=args.channel,
            request_path=args.request,
            priv_pem=args.private_key,
            mldsa_priv_pem=args.mldsa_private_key,
            set_default=not args.no_set_default,
            replace_releases=args.replace_releases,
            expiry_days=args.expiry_days,
        )
        print(
            f"Signed Stage 1 channel {manifest['channel']} "
            f"seq={manifest['sequence']} default={manifest['default_tag']} "
            f"expires={manifest['expires_at']}"
        )
        return 0

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
