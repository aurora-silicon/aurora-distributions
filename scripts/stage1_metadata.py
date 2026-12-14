"""Authenticated Stage 1 release metadata encoder, signer, and fail-closed verifier.

Implements the aurora-installer#488 v1 contract:
- Pure Ed25519 over:
    b"aurora-stage1-release-metadata-v1\\x00" + channel + b"\\x00" + raw_manifest_json_bytes
- Separate pinned keys per channel (stable, beta, nightly, edge) with optional
  pre-staged successor key during rotation.
- Channel-bounded expiry windows (stable <= 90d, beta <= 30d, nightly/edge <= 14d).
- Monotonic sequence numbers and equal-sequence divergence rejection.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import zipfile

DOMAIN = "aurora-stage1-release-metadata-v1"
CHANNELS = ("stable", "beta", "nightly", "edge")
CHANNEL_MAX_EXPIRY_DAYS = {
    "stable": 90,
    "beta": 30,
    "nightly": 14,
    "edge": 14,
}
REQUIRED_MEMBERS = (
    "aura.bin",
    "aura.macho",
    "aura-boot.macho",
    "build_cfg.h",
    "build_tag.h",
    "data/execute-window.json",
)
ED25519_SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SOC_RE = re.compile(r"^[a-z][0-9a-z]{3,15}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?(?:\.\d+)?$")
FW_RE = re.compile(r"^\d+(?:\.\d+)+$")
MAX_ENVELOPE_BYTES = 1_500_000
MAX_MANIFEST_BYTES = 1_048_576


def strict_loads(raw: bytes | str) -> dict:
    """Parse a JSON object while rejecting duplicate keys."""
    def no_dups(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate JSON key: {key}")
            out[key] = value
        return out

    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
    obj = json.loads(text, object_pairs_hook=no_dups)
    if not isinstance(obj, dict):
        raise ValueError("JSON root must be an object")
    return obj


def _parse_utc(value: str) -> datetime.datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError(f"timestamp must be UTC ISO-8601 ending in Z: {value!r}")
    return datetime.datetime.fromisoformat(value[:-1] + "+00:00")


def _format_utc(ts: datetime.datetime) -> str:
    utc = ts.astimezone(datetime.timezone.utc).replace(microsecond=0)
    return utc.isoformat().replace("+00:00", "Z")


def _fw_tuple(version: str) -> tuple[int, ...]:
    if not isinstance(version, str) or not FW_RE.fullmatch(version):
        raise ValueError(f"invalid firmware version: {version!r}")
    return tuple(int(part) for part in version.split("."))


def resolve_installed_channel(channel_file: Path) -> str:
    """Resolve /etc/aurora/channel: missing -> stable; invalid (incl. testing/rc) -> fail closed."""
    if not channel_file.exists() and not channel_file.is_symlink():
        return "stable"
    if channel_file.is_symlink() or not channel_file.is_file():
        raise ValueError(f"channel file must be a regular file: {channel_file}")
    value = channel_file.read_text(encoding="utf-8").strip()
    if value not in CHANNELS:
        raise ValueError(f"unsupported channel in {channel_file}: {value!r}")
    return value


def signed_bytes(channel: str, raw_manifest: bytes) -> bytes:
    if channel not in CHANNELS:
        raise ValueError(f"unsupported channel: {channel!r}")
    if not (0 < len(raw_manifest) <= MAX_MANIFEST_BYTES):
        raise ValueError("manifest size out of bounds")
    return DOMAIN.encode("ascii") + b"\x00" + channel.encode("ascii") + b"\x00" + raw_manifest


def pubkey_fingerprint(raw_pub: bytes) -> str:
    if len(raw_pub) != 32:
        raise ValueError(f"Ed25519 public key must be 32 bytes, got {len(raw_pub)}")
    return hashlib.sha256(raw_pub).hexdigest()


def derive_pubkey_from_pem(priv_pem: Path) -> bytes:
    der = subprocess.check_output(
        ["openssl", "pkey", "-in", str(priv_pem), "-pubout", "-outform", "DER"],
        stderr=subprocess.PIPE,
    )
    if len(der) != len(ED25519_SPKI_PREFIX) + 32 or not der.startswith(ED25519_SPKI_PREFIX):
        raise ValueError("private key is not an Ed25519 key")
    return der[-32:]


def load_channel_keys(keys_dir: Path, channel: str) -> dict[str, bytes]:
    """Load pinned 32-byte raw Ed25519 public key(s) for a channel.

    Requires keys_dir/pins.json listing allowed SHA-256 fingerprints per channel,
    plus regular (non-symlink) <channel>.pub (and optional <channel>.successor.pub).
    """
    if channel not in CHANNELS:
        raise ValueError(f"unsupported channel: {channel!r}")
    pins_path = keys_dir / "pins.json"
    if pins_path.is_symlink() or not pins_path.is_file():
        raise ValueError(f"missing pinned Stage 1 key manifest: {pins_path}")
    pins_doc = strict_loads(pins_path.read_bytes())
    if (
        set(pins_doc) != {"schema_version", "channels"}
        or type(pins_doc["schema_version"]) is not int
        or pins_doc["schema_version"] != 1
        or not isinstance(pins_doc["channels"], dict)
    ):
        raise ValueError(f"invalid pins.json schema: {pins_path}")

    allowed = pins_doc["channels"].get(channel)
    if not isinstance(allowed, list) or not allowed:
        raise ValueError(f"no pinned public key fingerprints configured for channel {channel!r}")
    pinned: set[str] = set()
    for fp in allowed:
        if not isinstance(fp, str) or not SHA256_RE.fullmatch(fp):
            raise ValueError(f"invalid pinned fingerprint for {channel}: {fp!r}")
        pinned.add(fp)

    loaded: dict[str, bytes] = {}
    primary = keys_dir / f"{channel}.pub"
    if primary.is_symlink() or not primary.is_file():
        raise ValueError(f"missing or unsafe primary public key: {primary}")
    for candidate in (primary, keys_dir / f"{channel}.successor.pub"):
        if not candidate.exists() and not candidate.is_symlink():
            continue
        if candidate.is_symlink() or not candidate.is_file():
            raise ValueError(f"unsafe public key file: {candidate}")
        raw = candidate.read_bytes()
        fp = pubkey_fingerprint(raw)
        if fp not in pinned:
            raise ValueError(f"unpinned public key fingerprint {fp} at {candidate}")
        loaded[fp] = raw

    if not loaded:
        raise ValueError(f"no usable pinned public keys for channel {channel!r}")
    return loaded


def validate_release_entry(entry: dict) -> None:
    required = {
        "tag", "version", "commit", "prerelease", "release_url",
        "format", "min_firmware", "socs", "archive", "members",
    }
    if not isinstance(entry, dict) or set(entry) != required:
        raise ValueError("release entry keys invalid")
    version = entry["version"]
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise ValueError(f"invalid release version: {version!r}")
    if entry["tag"] != "v" + version:
        raise ValueError(f"tag {entry['tag']!r} must equal v{version}")
    if not isinstance(entry["commit"], str) or not COMMIT_RE.fullmatch(entry["commit"]):
        raise ValueError("invalid commit SHA")
    if not isinstance(entry["prerelease"], bool):
        raise ValueError("prerelease must be bool")
    if not isinstance(entry["release_url"], str) or not entry["release_url"].startswith("https://"):
        raise ValueError("release_url must be https")
    if entry["format"] != "slim-stage1-v1":
        raise ValueError(f"unsupported Stage 1 format: {entry['format']!r}")
    if _fw_tuple(entry["min_firmware"]) < (27, 2):
        raise ValueError("min_firmware must be >= 27.2")
    socs = entry["socs"]
    if not isinstance(socs, list) or not socs or len(set(socs)) != len(socs):
        raise ValueError("socs must be a non-empty unique list")
    for soc in socs:
        if not isinstance(soc, str) or not SOC_RE.fullmatch(soc):
            raise ValueError(f"invalid SoC id: {soc!r}")

    arch = entry["archive"]
    if not isinstance(arch, dict) or set(arch) != {"name", "url", "size", "sha256"}:
        raise ValueError("archive object invalid")
    expected_name = f"aura-{version}-stage1.zip"
    if arch["name"] != expected_name or "debug" in arch["name"]:
        raise ValueError(f"archive name {arch['name']!r} must equal {expected_name!r}")
    if not isinstance(arch["url"], str) or not arch["url"].startswith("https://"):
        raise ValueError("archive url must be https")
    if type(arch["size"]) is not int or arch["size"] <= 0:
        raise ValueError("archive size invalid")
    if not isinstance(arch["sha256"], str) or not SHA256_RE.fullmatch(arch["sha256"]):
        raise ValueError("archive sha256 invalid")

    members = entry["members"]
    if not isinstance(members, dict) or set(members) != set(REQUIRED_MEMBERS):
        raise ValueError("members must match exact required Stage 1 member set")
    for name, info in members.items():
        if name.endswith(".elf") or "debug" in name:
            raise ValueError(f"forbidden debug member: {name}")
        if not isinstance(info, dict) or set(info) != {"size", "sha256"}:
            raise ValueError(f"invalid member record: {name}")
        if type(info["size"]) is not int or info["size"] <= 0:
            raise ValueError(f"invalid member size: {name}")
        if not isinstance(info["sha256"], str) or not SHA256_RE.fullmatch(info["sha256"]):
            raise ValueError(f"invalid member sha256: {name}")


def load_release_request(request_path: Path) -> dict:
    if request_path.is_symlink() or not request_path.is_file():
        raise ValueError(f"unsafe or missing request file: {request_path}")
    doc = strict_loads(request_path.read_bytes())
    if (
        set(doc) != {"schema_version", "domain", "release"}
        or type(doc["schema_version"]) is not int
        or doc["schema_version"] != 1
        or doc["domain"] != DOMAIN
    ):
        raise ValueError(f"invalid Stage 1 release request header: {request_path}")
    validate_release_entry(doc["release"])
    return doc["release"]


def verify_stage1_zip(zip_path: Path, release_entry: dict) -> None:
    if zip_path.is_symlink() or not zip_path.is_file():
        raise ValueError(f"unsafe or missing Stage 1 archive: {zip_path}")
    raw = zip_path.read_bytes()
    arch = release_entry["archive"]
    if len(raw) != arch["size"] or hashlib.sha256(raw).hexdigest() != arch["sha256"]:
        raise ValueError("Stage 1 archive size or SHA-256 mismatch")
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"corrupt Stage 1 zip member: {bad}")
        names = zf.namelist()
        if len(set(names)) != len(names):
            raise ValueError("duplicate zip members in Stage 1 archive")
        for name in names:
            if name.endswith(".elf"):
                raise ValueError(f"forbidden debug ELF member in Stage 1 zip: {name}")
        for member, expected in release_entry["members"].items():
            if member not in names:
                raise ValueError(f"missing required member: {member}")
            data = zf.read(member)
            if len(data) != expected["size"] or hashlib.sha256(data).hexdigest() != expected["sha256"]:
                raise ValueError(f"member {member} size or SHA-256 mismatch")


def sign_manifest_openssl(
    channel: str,
    raw_manifest: bytes,
    priv_pem: Path,
    pub_raw: bytes,
) -> tuple[dict, bytes]:
    """Sign raw_manifest with an Ed25519 PEM private key and return (envelope, raw_sig)."""
    payload = signed_bytes(channel, raw_manifest)
    fp = pubkey_fingerprint(pub_raw)
    with tempfile.TemporaryDirectory(prefix="stage1-sign-") as td:
        tmp = Path(td)
        msg_path = tmp / "msg"
        sig_path = tmp / "sig"
        msg_path.write_bytes(payload)
        subprocess.run(
            [
                "openssl", "pkeyutl", "-sign", "-rawin",
                "-inkey", str(priv_pem),
                "-in", str(msg_path),
                "-out", str(sig_path),
            ],
            check=True,
            capture_output=True,
        )
        sig = sig_path.read_bytes()
    if len(sig) != 64:
        raise ValueError(f"unexpected signature length: {len(sig)}")
    envelope = {
        "schema_version": 1,
        "domain": DOMAIN,
        "channel": channel,
        "key_fingerprint": fp,
        "manifest": base64.b64encode(raw_manifest).decode("ascii"),
        "signature": base64.b64encode(sig).decode("ascii"),
    }
    return envelope, sig


def verify_envelope(
    envelope_bytes: bytes,
    *,
    expected_channel: str,
    keys_by_fingerprint: dict[str, bytes],
    now: datetime.datetime | None = None,
    check_expiry: bool = True,
    last_verified_sequence: int = 0,
    last_verified_sha256: str | None = None,
) -> tuple[dict, bytes, bytes, str]:
    """Verify a signed Stage 1 channel envelope; returns (manifest, raw_manifest, raw_sig, raw_sha256)."""
    if expected_channel not in CHANNELS:
        raise ValueError(f"unknown channel: {expected_channel!r}")
    if not (0 < len(envelope_bytes) <= MAX_ENVELOPE_BYTES):
        raise ValueError("envelope size out of bounds")

    env = strict_loads(envelope_bytes)
    if set(env) != {"schema_version", "domain", "channel", "key_fingerprint", "manifest", "signature"}:
        raise ValueError("envelope keys invalid")
    if env["schema_version"] != 1 or type(env["schema_version"]) is not int:
        raise ValueError("unsupported envelope schema_version")
    if env["domain"] != DOMAIN:
        raise ValueError("envelope domain mismatch")
    if env["channel"] != expected_channel:
        raise ValueError("envelope channel mismatch")

    fp = env["key_fingerprint"]
    if not isinstance(fp, str) or fp not in keys_by_fingerprint:
        raise ValueError(f"unpinned or mismatched envelope key_fingerprint: {fp!r}")
    raw_pub = keys_by_fingerprint[fp]
    if pubkey_fingerprint(raw_pub) != fp:
        raise ValueError("public key fingerprint mismatch")

    raw_manifest = base64.b64decode(env["manifest"], validate=True)
    raw_sha256 = hashlib.sha256(raw_manifest).hexdigest()
    sig = base64.b64decode(env["signature"], validate=True)
    if len(sig) != 64:
        raise ValueError("invalid signature byte length")

    payload = signed_bytes(expected_channel, raw_manifest)
    with tempfile.TemporaryDirectory(prefix="stage1-verify-") as td:
        tmp = Path(td)
        key_der = tmp / "pub.der"
        msg_path = tmp / "msg"
        sig_path = tmp / "sig"
        key_der.write_bytes(ED25519_SPKI_PREFIX + raw_pub)
        msg_path.write_bytes(payload)
        sig_path.write_bytes(sig)
        res = subprocess.run(
            [
                "openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER",
                "-inkey", str(key_der), "-rawin",
                "-in", str(msg_path), "-sigfile", str(sig_path),
            ],
            capture_output=True,
        )
        if res.returncode != 0:
            raise ValueError("Ed25519 signature verification failed")

    manifest = strict_loads(raw_manifest)
    if set(manifest) != {
        "schema_version", "channel", "sequence", "issued_at",
        "expires_at", "default_tag", "releases",
    }:
        raise ValueError("manifest keys invalid")
    if manifest["schema_version"] != 1 or type(manifest["schema_version"]) is not int:
        raise ValueError("unsupported manifest schema_version")
    if manifest["channel"] != expected_channel:
        raise ValueError("manifest channel mismatch")

    seq = manifest["sequence"]
    if type(seq) is not int or seq < 1:
        raise ValueError("manifest sequence must be positive int")
    if seq < last_verified_sequence:
        raise ValueError(f"stale manifest sequence {seq} < {last_verified_sequence}")
    if seq == last_verified_sequence and last_verified_sha256 is not None and raw_sha256 != last_verified_sha256:
        raise ValueError(f"divergent manifest at equal sequence {seq}")

    issued = _parse_utc(manifest["issued_at"])
    expires = _parse_utc(manifest["expires_at"])
    if expires <= issued:
        raise ValueError("expires_at must be after issued_at")
    max_window = datetime.timedelta(days=CHANNEL_MAX_EXPIRY_DAYS[expected_channel])
    if (expires - issued) > max_window:
        raise ValueError(
            f"channel {expected_channel} expiry window exceeds max {CHANNEL_MAX_EXPIRY_DAYS[expected_channel]} days"
        )
    if check_expiry:
        check_now = now or datetime.datetime.now(datetime.timezone.utc)
        if check_now < issued:
            raise ValueError("manifest not yet valid (now < issued_at)")
        if check_now >= expires:
            raise ValueError("manifest expired (now >= expires_at)")

    releases = manifest["releases"]
    if not isinstance(releases, list):
        raise ValueError("releases must be a list")
    tags: set[str] = set()
    for rel in releases:
        validate_release_entry(rel)
        if rel["tag"] in tags:
            raise ValueError(f"duplicate release tag: {rel['tag']}")
        tags.add(rel["tag"])

    default_tag = manifest["default_tag"]
    if default_tag is not None and default_tag not in tags:
        raise ValueError("default_tag not present in releases")
    return manifest, raw_manifest, sig, raw_sha256


def verify_site(
    site: Path,
    keys_dir: Path,
    *,
    now: datetime.datetime | None = None,
    check_expiry: bool = False,
) -> int:
    """Verify every published Stage 1 channel under site/stage1/channels/."""
    channels_root = site / "stage1" / "channels"
    if not channels_root.exists() and not channels_root.is_symlink():
        return 0
    if channels_root.is_symlink() or not channels_root.is_dir():
        raise ValueError(f"unsafe Stage 1 channels directory: {channels_root}")

    count = 0
    for child in sorted(channels_root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            raise ValueError(f"unexpected entry under {channels_root}: {child}")
        channel = child.name
        if channel not in CHANNELS:
            raise ValueError(f"unknown Stage 1 channel directory: {channel!r}")
        envelope_path = child / "manifest.signed.json"
        if envelope_path.is_symlink() or not envelope_path.is_file():
            raise ValueError(f"missing or unsafe envelope: {envelope_path}")
        if envelope_path.stat().st_size > MAX_ENVELOPE_BYTES:
            raise ValueError(f"envelope exceeds size limit: {envelope_path}")

        keys = load_channel_keys(keys_dir, channel)
        _, raw_manifest, raw_sig, _ = verify_envelope(
            envelope_path.read_bytes(),
            expected_channel=channel,
            keys_by_fingerprint=keys,
            now=now,
            check_expiry=check_expiry,
        )

        plain_path = child / "manifest.json"
        sig_path = child / "manifest.json.sig"
        if plain_path.is_symlink() or not plain_path.is_file():
            raise ValueError(f"missing or unsafe detached manifest: {plain_path}")
        if sig_path.is_symlink() or not sig_path.is_file():
            raise ValueError(f"missing or unsafe detached signature: {sig_path}")
        if plain_path.read_bytes() != raw_manifest or sig_path.read_bytes() != raw_sig:
            raise ValueError(f"detached manifest or signature differs from signed envelope: {child}")
        count += 1

    return count


def select_release(
    manifest: dict,
    *,
    soc: str,
    target_firmware: str,
    requested_tag: str | None = None,
) -> dict:
    tag = requested_tag if requested_tag is not None else manifest["default_tag"]
    if not tag:
        raise ValueError(f"channel {manifest['channel']} has no available default_tag")
    matches = [r for r in manifest["releases"] if r["tag"] == tag]
    if not matches:
        raise ValueError(f"tag {tag!r} not found in authenticated channel {manifest['channel']}")
    rel = matches[0]
    if soc not in rel["socs"]:
        raise ValueError(f"SoC {soc!r} not authorized by {tag}")
    if _fw_tuple(target_firmware) < _fw_tuple(rel["min_firmware"]):
        raise ValueError(f"firmware {target_firmware} below required {rel['min_firmware']}")
    return rel


def build_and_sign_channel(
    *,
    site: Path,
    keys_dir: Path,
    channel: str,
    request_path: Path,
    priv_pem: Path,
    set_default: bool = True,
    replace_releases: bool = False,
    expiry_days: int | None = None,
    now: datetime.datetime | None = None,
) -> dict:
    """Update and sign site/stage1/channels/<channel>/ from an unsigned release request."""
    if channel not in CHANNELS:
        raise ValueError(f"unsupported channel: {channel!r}")
    max_days = CHANNEL_MAX_EXPIRY_DAYS[channel]
    days = max_days if expiry_days is None else expiry_days
    if type(days) is not int or days < 1 or days > max_days:
        raise ValueError(f"expiry_days for {channel} must be between 1 and {max_days}")

    release_entry = load_release_request(request_path)
    keys = load_channel_keys(keys_dir, channel)
    derived_pub = derive_pubkey_from_pem(priv_pem)
    derived_fp = pubkey_fingerprint(derived_pub)
    if derived_fp not in keys:
        raise ValueError(
            f"signing private key public fingerprint {derived_fp} is not pinned for channel {channel}"
        )

    channel_dir = site / "stage1" / "channels" / channel
    prev_seq = 0
    prev_sha: str | None = None
    prev_default: str | None = None
    releases: list[dict] = []

    existing = channel_dir / "manifest.signed.json"
    if existing.exists():
        prev_manifest, _, _, prev_sha = verify_envelope(
            existing.read_bytes(),
            expected_channel=channel,
            keys_by_fingerprint=keys,
            check_expiry=False,
        )
        prev_seq = prev_manifest["sequence"]
        prev_default = prev_manifest["default_tag"]
        if not replace_releases:
            releases = [r for r in prev_manifest["releases"] if r["tag"] != release_entry["tag"]]

    releases.append(release_entry)
    default_tag = release_entry["tag"] if set_default else prev_default
    if default_tag is not None and not any(r["tag"] == default_tag for r in releases):
        default_tag = release_entry["tag"] if set_default else None

    issued_dt = (now or datetime.datetime.now(datetime.timezone.utc)).astimezone(datetime.timezone.utc)
    expires_dt = issued_dt + datetime.timedelta(days=days)
    manifest = {
        "schema_version": 1,
        "channel": channel,
        "sequence": prev_seq + 1,
        "issued_at": _format_utc(issued_dt),
        "expires_at": _format_utc(expires_dt),
        "default_tag": default_tag,
        "releases": releases,
    }
    raw_manifest = (json.dumps(manifest, indent=2) + "\n").encode("utf-8")
    envelope, raw_sig = sign_manifest_openssl(channel, raw_manifest, priv_pem, derived_pub)
    envelope_bytes = (json.dumps(envelope, indent=2) + "\n").encode("utf-8")

    # Verify before touching site/.
    verify_envelope(
        envelope_bytes,
        expected_channel=channel,
        keys_by_fingerprint=keys,
        now=issued_dt,
        check_expiry=True,
        last_verified_sequence=prev_seq,
        last_verified_sha256=prev_sha,
    )

    channel_dir.mkdir(parents=True, exist_ok=True)
    for filename, content in (
        ("manifest.json", raw_manifest),
        ("manifest.json.sig", raw_sig),
        ("manifest.signed.json", envelope_bytes),
    ):
        target = channel_dir / filename
        with tempfile.NamedTemporaryFile(dir=channel_dir, prefix=f".{filename}.", delete=False) as tf:
            tmp = Path(tf.name)
            tf.write(content)
        tmp.replace(target)

    return manifest
