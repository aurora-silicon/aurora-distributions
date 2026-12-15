# SPDX-License-Identifier: MIT
"""Issue one Platform manifest for the Stage 1 Mach-O selected by Recovery.

The caller supplies the selected channel's independent pin pair and signing
callbacks. This module has no access to publication, key storage or enrollment.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import io
import json
import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import stage1_metadata as metadata

SCHEMA = "aurora-stage1-manifest-v1"
# ASIG v1 counts the header and both fields, excluding per-record zero padding.
HEADER_BYTES = 20
RECORDS = tuple((alg, HEADER_BYTES + key + sig, key, sig)
                for alg, key, sig in (("ed25519", 44, 64), ("ml-dsa-87", 2614, 4627)))
MACHO = "aura-boot.macho"


@dataclass(frozen=True)
class Signer:
    key_id: str
    spki_der: bytes
    sign: Callable[[bytes], bytes]


def _check_platform(platform) -> None:
    if (platform.MANIFEST_SCHEMA_VERSION != SCHEMA
            or platform.MAX_BOOT_SIGNATURE_RECORD_BYTES != 8192
            or getattr(platform, "SIGNATURE_RECORD_VERSION", None) != 1
            or getattr(platform, "SIGNATURE_RECORD_HEADER_SIZE", None) != HEADER_BYTES):
        raise ValueError("unsupported Platform contract")


def _macho_digest(archive: Path, release: dict) -> str:
    metadata.validate_release_entry(release)
    metadata.verify_stage1_zip(archive, release)
    raw = archive.read_bytes()
    if hashlib.sha256(raw).hexdigest() != release["archive"]["sha256"]:
        raise ValueError("archive changed after validation")
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        return hashlib.sha384(zf.read(MACHO)).hexdigest()


def issue(platform, archive: Path, release: dict, *, channel: str, days: int,
          pins: dict[str, dict[str, tuple[str, str]]], signers: dict[str, Signer],
          now: dt.datetime | None = None) -> bytes:
    """Return a verified manifest using aurora-platform's sep_stage1.manifest API."""
    _check_platform(platform)
    if channel not in metadata.CHANNELS or channel not in pins:
        raise ValueError("unknown or unpinned channel")
    if type(days) is not int or not 1 <= days <= metadata.CHANNEL_MAX_EXPIRY_DAYS[channel]:
        raise ValueError("expiry outside channel policy")
    required = {item[0] for item in RECORDS}
    if set(signers) != required or set(pins[channel]) != required:
        raise ValueError("one pinned signer per algorithm required")
    stamp = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if stamp.utcoffset() is None:
        raise ValueError("timezone required")
    stamp = stamp.astimezone(dt.timezone.utc).replace(microsecond=0)
    digest = _macho_digest(archive, release)
    doc = {
        "schema_version": SCHEMA,
        "channel": channel,
        "release_id": release["tag"],
        "stage1_sha384": digest,
        "issued_at": metadata._format_utc(stamp),
        "expires_at": metadata._format_utc(stamp + dt.timedelta(days=days)),
    }

    # Check both independent pins before asking either signer to act.
    for alg, _, key_bytes, _ in RECORDS:
        key_id, pin = pins[channel][alg]
        signer = signers[alg]
        if (not key_id or signer.key_id != key_id or len(signer.spki_der) != key_bytes
                or not hmac.compare_digest(platform.pubkey_sha384(signer.spki_der), pin)):
            raise ValueError(f"unexpected {alg} signing key")

    message = platform.canonical_manifest_bytes(doc)
    entries = []
    for alg, extent, _, sig_bytes in RECORDS:
        signer = signers[alg]
        signature = signer.sign(message)
        if len(signature) != sig_bytes:
            raise ValueError(f"invalid {alg} signature length")
        entries.append(platform.SignatureEntry(
            alg=alg, key_id=signer.key_id, record_size=extent,
            public_key_b64=base64.b64encode(signer.spki_der).decode("ascii"),
            sig_b64=base64.b64encode(signature).decode("ascii"),
        ).to_dict())
    doc["signatures"] = entries
    raw = (json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    verify_release(platform, raw, archive, release, channel=channel, pins=pins, now=stamp)
    return raw


def _verify_with_library(alg: str, pem: bytes, message: bytes, signature: bytes) -> bool:
    """Platform callback for minimal images with no OpenSSL executable."""
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ImportError:
        return False

    expected = {"ed25519": Ed25519PublicKey, "ml-dsa-87": MLDSA87PublicKey}
    try:
        key = load_pem_public_key(pem)
        if alg not in expected or not isinstance(key, expected[alg]):
            return False
        key.verify(signature, message)
    except (InvalidSignature, UnsupportedAlgorithm, ValueError):
        return False
    return True


def verify_release(platform, raw: bytes, archive: Path, release: dict, *,
                   channel: str, pins: dict[str, dict[str, tuple[str, str]]],
                   now: dt.datetime | None = None) -> None:
    """Check a detached manifest against the independently selected release and pins."""
    _check_platform(platform)
    if channel not in metadata.CHANNELS or channel not in pins:
        raise ValueError("unknown or unpinned channel")
    if set(pins[channel]) != {item[0] for item in RECORDS}:
        raise ValueError("one pinned key per algorithm required")
    if len(raw) > metadata.MAX_MANIFEST_BYTES:
        raise ValueError("oversize manifest")
    doc = metadata.strict_loads(raw)
    trusted = [platform.TrustedSigningKey(key_id, alg, pubkey_sha384=pin)
               for alg, (key_id, pin) in pins[channel].items()]
    verifiers = None
    if shutil.which("openssl") is None:
        verifiers = {alg: _verify_with_library for alg, *_ in RECORDS}
    result = platform.verify_hybrid_manifest(
        doc, trusted_keys=trusted, now=now, require_channel=channel, verifiers=verifiers)
    if not result.valid or result.manifest is None:
        raise ValueError("Platform rejected the signed Stage 1 manifest")
    manifest = result.manifest
    if manifest.expires_at - manifest.issued_at > dt.timedelta(
            days=metadata.CHANNEL_MAX_EXPIRY_DAYS[channel]):
        raise ValueError("expiry outside channel policy")
    records = manifest.signatures.signatures
    if len(records) != len(RECORDS):
        raise ValueError("expected one signature per algorithm")
    for entry, (alg, extent, key_bytes, sig_bytes) in zip(records, RECORDS):
        if (entry.alg != alg or entry.key_id != pins[channel][alg][0]
                or entry.record_size != extent or len(entry.raw_public_key() or b"") != key_bytes
                or len(entry.raw_signature()) != sig_bytes):
            raise ValueError("unexpected signature record")
    if (manifest.release_id != release["tag"]
            or manifest.stage1_sha384 != _macho_digest(archive, release)):
        raise ValueError("manifest does not match the selected Stage 1 release")
