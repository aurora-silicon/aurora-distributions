#!/usr/bin/env python3
"""Validate first-boot QA receipts required before channel adoption or Beta promotion.

Channel publication (`adopt-set` and `promote-rc`) refuses any delivery set
without a passing first-boot QA record covering every supported chip family
(M1, M2, M3, M4, M5, A18 Pro, M6) from either lab (`ryan-lab` or `dj-lab`).
`A18 Pro` (MacBook Neo, J700) is a first-class row: the receipt must prove
`appledrm` (no `simpledrm` fallback), backlight sysfs, external DP, Wi-Fi,
keyboard/trackpad input, and speakers granted.

A family may instead carry a documented known gap: `status: "known-gap"` with a
non-empty GitHub `issue` URL and a non-empty `release_note`. Known gaps are
returned to the caller so they are printed to the step summary and signed into
`rc-promotion.json`, as the release rule requires gaps to be NOTED. `fail`,
missing families, wrong lab, unbound tags and a Neo `simpledrm` fallback stay
refused even as a known gap.

The MacBook Neo (J700) comes with one of two video encoders, and an image that
starts on one half can hang on the other. `require_both_neos` therefore refuses
to promote a set until its receipt holds a passed fresh installation of one of
its own images on BOTH halves. This one can't be a known gap. Adoption into
Testing doesn't ask for it: that is where the two Macs get the images from.
A set can also go to all other Macs first, while keys/held-models.json holds the
Neo back.

An independent first_start record is mandatory for every profile, including
profiles with known gaps. No family exception can waive either boot row.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from first_start import validate_first_start

REQUIRED_CHIP_FAMILIES = ("M1", "M2", "M3", "M4", "M5", "A18 Pro", "M6")
ALLOWED_LABS = frozenset({"ryan-lab", "dj-lab"})
NEO_REQUIRED_BOOLEANS = (
    "backlight_sysfs",
    "external_dp",
    "wifi",
    "input",
    "speakers_granted",
)
TAG_PROFILE_RE = re.compile(
    r"payload-(.+)-[0-9]+(?:-models(?:58|65)|-stage1b23|-edge-alpha\.[1-9][0-9]*)?"
)
NEO_MODEL = "apple,j700"
# The encoder macOS lists under arm-io: `ave` is encoder-0, `ave1` is encoder-1.
NEO_HALVES = ("encoder-0", "encoder-1")
NEO_HALF_CHECKS = ("update", "fresh_install", "first_setup", "second_start",
                   "sleep", "wifi", "sound", "picture")
NEO_HALF_FACTS = ("system_firmware", "stub_firmware", "loader", "kernel", "time", "evidence")
# Reviewed Linux /chosen version readings. Review with each
# firmware change. A newer system can still use the current installer stub.
NEO_INSTALL_FIRMWARE = {
    "system_firmware": ("27.2", "27.3", "27.3.1", "mBoot-20457.41.3", "mBoot-20457.61.4"),
    "stub_firmware": ("27.2", "mBoot-20457.41.3"),
}
SHA256_RE = re.compile(r"[0-9a-f]{64}")
MAX_RECEIPT_BYTES = 2 * 1024 * 1024
KNOWN_GAP = "known-gap"
ISSUE_URL_RE = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:issues|pull)/[0-9]+")


def _read_bounded_bytes(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or unsafe first-boot QA receipt: {path}")
    size = path.stat().st_size
    if size <= 0 or size > MAX_RECEIPT_BYTES:
        raise ValueError(f"invalid first-boot QA receipt size ({size} bytes): {path}")
    return path.read_bytes()


def _unique_fields(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError(f"duplicate QA receipt field: {key}")
        record[key] = value
    return record


def _reject_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON constant in QA receipt: {token}")


def load_qa_receipt(receipt_path: Path | str) -> tuple[dict[str, Any], str]:
    """Load and structurally validate a schema-1 first-boot QA receipt."""
    if receipt_path is None:
        raise ValueError("a first-boot QA receipt is required")
    path = Path(receipt_path)
    raw = _read_bounded_bytes(path)
    try:
        data = json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in first-boot QA receipt {path}: {exc}") from exc
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1:
        raise ValueError(f"first-boot QA receipt must have schema == 1: {path}")
    profiles = data.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError(f"first-boot QA receipt has no profiles: {path}")
    return data, hashlib.sha256(raw).hexdigest()


def _validate_family_record(profile: str, family: str, record: Any) -> dict[str, str] | None:
    """Validate one family record; return a known-gap note or None for a pass."""
    if not isinstance(record, dict):
        raise ValueError(f"{profile}/{family}: missing or invalid QA record")
    status = record.get("status")
    if status not in ("pass", KNOWN_GAP):
        raise ValueError(
            f"{profile}/{family}: first-boot QA did not pass (status={status!r})"
        )
    lab = record.get("lab")
    if not isinstance(lab, str) or lab not in ALLOWED_LABS:
        raise ValueError(
            f"{profile}/{family}: invalid lab provenance {lab!r} "
            f"(expected one of {sorted(ALLOWED_LABS)})"
        )
    for field in ("board", "evidence"):
        val = record.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"{profile}/{family}: missing non-empty {field!r}")
    if family == "A18 Pro" and record.get("display_driver") == "simpledrm":
        raise ValueError(
            f"{profile}/A18 Pro: Neo internal panel must use 'appledrm' "
            "(simpledrm fallback is not allowed, not even as a known gap)"
        )
    if status == KNOWN_GAP:
        issue = record.get("issue")
        if not isinstance(issue, str) or not ISSUE_URL_RE.fullmatch(issue):
            raise ValueError(
                f"{profile}/{family}: known gap needs a GitHub issue URL (got {issue!r})"
            )
        note = record.get("release_note")
        if not isinstance(note, str) or not note.strip():
            raise ValueError(f"{profile}/{family}: known gap needs a non-empty 'release_note'")
        return {"profile": profile, "family": family, "board": record["board"],
                "issue": issue, "release_note": note.strip()}
    if family == "A18 Pro":
        driver = record.get("display_driver")
        if driver != "appledrm":
            raise ValueError(
                f"{profile}/A18 Pro: Neo internal panel must use 'appledrm' "
                f"(got {driver!r}; simpledrm fallback is not allowed)"
            )
        for flag in NEO_REQUIRED_BOOLEANS:
            if record.get(flag) is not True:
                raise ValueError(
                    f"{profile}/A18 Pro: Neo check {flag!r} must be true (got {record.get(flag)!r})"
                )
    return None


def _validate_profile_families(
    profile: str, entry: Any, gaps: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise ValueError(f"{profile}: invalid QA profile entry")
    families = entry.get("families")
    if not isinstance(families, dict):
        raise ValueError(f"{profile}: missing families map in QA receipt")
    missing = [fam for fam in REQUIRED_CHIP_FAMILIES if fam not in families]
    if missing:
        raise ValueError(
            f"{profile}: missing required chip family QA records: {', '.join(missing)}"
        )
    for family in REQUIRED_CHIP_FAMILIES:
        gap = _validate_family_record(profile, family, families[family])
        if gap is not None and gaps is not None:
            gaps.append(gap)
    return entry


def validate_adoption_qa(
    receipt_path: Path | str,
    items: Sequence[Mapping[str, Any]],
    gaps: list[dict[str, str]] | None = None,
    *,
    catalogs: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """Validate that every delivery in `items` has a passing 7-family QA record.

    Families recorded as known gaps are appended to `gaps` when it is given.
    Collection and set preflight only know delivery tags. Each adopter must
    also pass the authenticated catalogs before it can replace a served file.
    Returns the SHA-256 hex digest of the validated receipt.
    """
    data, digest = load_qa_receipt(receipt_path)
    profiles = data["profiles"]
    log_payloads = {}
    for item in items:
        repo = item["repository"]
        tag = item["tag"]
        match = TAG_PROFILE_RE.fullmatch(tag)
        if not match:
            raise ValueError(f"cannot determine profile from delivery tag: {tag}")
        profile = match[1]
        if profile not in profiles:
            raise ValueError(f"{profile}: missing from first-boot QA receipt")
        entry = _validate_profile_families(profile, profiles[profile], gaps)
        if entry.get("repository") != repo or entry.get("tag") != tag:
            raise ValueError(
                f"{profile}: QA receipt covers ({entry.get('repository')!r}, {entry.get('tag')!r}), "
                f"expected ({repo!r}, {tag!r})"
            )
        catalog = catalogs.get(profile) if catalogs is not None else None
        if catalogs is not None and not isinstance(catalog, Mapping):
            raise ValueError(f"{profile}: missing signed catalog for adoption")
        validate_first_start(profile, entry, ALLOWED_LABS, catalog, log_payloads=log_payloads)
    return digest


def _catalog_references_tag(catalog: Mapping[str, Any], tag: str) -> bool:
    """Return True if the Testing catalog references the exact payload release tag."""
    needle = f"/releases/download/{tag}/"
    for model in catalog.get("models", []):
        if not isinstance(model, dict):
            continue
        for key in ("artifactUrl", "payloadUrl", "url", "imageUrl"):
            val = model.get(key)
            if isinstance(val, str) and needle in val:
                return True
        for group_key in ("artifacts", "parts", "files"):
            group = model.get(group_key)
            if isinstance(group, list):
                for part in group:
                    if isinstance(part, dict):
                        for key in ("url", "artifactUrl"):
                            val = part.get(key)
                            if isinstance(val, str) and needle in val:
                                return True
        for key in ("payloadArtifact", "metadataArtifact"):
            artifact = model.get(key)
            if isinstance(artifact, dict) and isinstance(artifact.get("sourceURL"), str):
                if needle in artifact["sourceURL"]:
                    return True
    return False


def validate_promotion_qa(
    receipt_path: Path | str,
    sources: Mapping[str, tuple[bytes, Mapping[str, Any]]],
    gaps: list[dict[str, str]] | None = None,
) -> str:
    """Validate that every profile in `sources` has a passing 7-family QA record
    bound to the Testing catalog being promoted to Beta (rc).

    Families recorded as known gaps are appended to `gaps` when it is given.
    Returns the SHA-256 hex digest of the validated receipt.
    """
    data, digest = load_qa_receipt(receipt_path)
    profiles = data["profiles"]
    log_payloads = {}
    for profile, (testing_raw, testing_catalog) in sorted(sources.items()):
        if not isinstance(testing_catalog, Mapping) or json.loads(testing_raw) != testing_catalog:
            raise ValueError(f"{profile}: Testing catalog differs from the signed bytes")
        if profile not in profiles:
            raise ValueError(f"{profile}: missing from first-boot QA receipt")
        entry = _validate_profile_families(profile, profiles[profile], gaps)
        tag = entry.get("tag")
        expected_sha = entry.get("testing_catalog_sha256")
        actual_sha = hashlib.sha256(testing_raw).hexdigest()
        if expected_sha is not None:
            if expected_sha != actual_sha:
                raise ValueError(
                    f"{profile}: QA receipt testing_catalog_sha256 mismatch "
                    f"({expected_sha!r} != {actual_sha!r})"
                )
        elif isinstance(tag, str) and tag:
            if not _catalog_references_tag(testing_catalog, tag):
                raise ValueError(
                    f"{profile}: QA receipt tag {tag!r} is not referenced by the Testing catalog"
                )
        else:
            raise ValueError(
                f"{profile}: QA receipt entry must bind either 'tag' or 'testing_catalog_sha256'"
            )
        validate_first_start(profile, entry, ALLOWED_LABS, testing_catalog,
                             catalog_bound=expected_sha is not None, log_payloads=log_payloads)
    return digest


def _neo_payload_digest(catalog: Mapping[str, Any]) -> str | None:
    for model in catalog.get("models", []):
        if isinstance(model, dict) and model.get("deviceIdentifier") == NEO_MODEL:
            return str(model.get("payloadDigest", "")).removeprefix("sha256:")
    return None


def require_both_neos(
    receipt_path: Path | str,
    sources: Mapping[str, tuple[bytes, Mapping[str, Any]]],
) -> None:
    """Refuse a promotion unless both halves of the MacBook Neo passed with its files.

    The installed image must be one the receipt covers and one of the promoted
    profiles, with the exact payload digest the Neo's catalog row names.
    """
    data, _ = load_qa_receipt(receipt_path)
    halves = data.get("neo")
    if not isinstance(halves, dict):
        halves = {}
    unknown = sorted(set(halves) - set(NEO_HALVES))
    if unknown:
        raise ValueError(f"MacBook Neo: unknown half in QA receipt: {', '.join(unknown)}")
    tags = {entry.get("tag"): profile for profile, entry in data["profiles"].items()
            if isinstance(entry, dict) and isinstance(entry.get("tag"), str)}
    problems = []
    for half in NEO_HALVES:
        record = halves.get(half)
        if not isinstance(record, dict):
            problems.append(f"{half}: not tested")
            continue
        if record.get("status") != "pass":
            problems.append(f"{half}: status is {record.get('status')!r}, only 'pass' counts")
            continue
        if not isinstance(record.get("lab"), str) or record["lab"] not in ALLOWED_LABS:
            problems.append(f"{half}: invalid lab {record.get('lab')!r}")
        problems += [f"{half}: missing {fact!r}" for fact in NEO_HALF_FACTS
                     if not isinstance(record.get(fact), str) or not record[fact].strip()]
        for key, supported in NEO_INSTALL_FIRMWARE.items():
            value = record.get(key)
            if isinstance(value, str) and value.strip() and value not in supported:
                problems.append(f"{half}: {key!r} does not cover a current fresh install")
        problems += [f"{half}: check {check!r} must be true" for check in NEO_HALF_CHECKS
                     if record.get(check) is not True]
        digest = record.get("payload_sha256")
        if not isinstance(digest, str) or SHA256_RE.fullmatch(digest) is None:
            problems.append(f"{half}: 'payload_sha256' must be the installed image's SHA-256")
        tag = record.get("payload_tag")
        profile = tags.get(tag) if isinstance(tag, str) else None
        if profile is None:
            problems.append(f"{half}: installed image {tag!r} is not in this set")
        elif profile not in sources:
            problems.append(f"{half}: installed image {tag!r} is not being promoted")
        elif _neo_payload_digest(sources[profile][1]) != digest:
            problems.append(f"{half}: 'payload_sha256' is not the image {profile} offers the Neo")
    if problems:
        raise ValueError("both halves of the MacBook Neo must pass before anything goes public: "
                         + "; ".join(problems))


def neo_tested(
    receipt_path: Path | str,
    sources: Mapping[str, tuple[bytes, Mapping[str, Any]]],
    held_file: Path,
) -> bool:
    """False while the committed holds keep the Neo away from every one of these profiles.

    Otherwise both halves must have passed. The answer is kept in the promotion
    record, and the site refuses a Beta that offers the Neo without a True there.
    """
    hold = json.loads(_read_bounded_bytes(held_file)).get(NEO_MODEL)
    if hold is not None and not set(sources) & set(hold["fixed_profiles"]):
        return False
    require_both_neos(receipt_path, sources)
    return True


def report_known_gaps(gaps: Sequence[Mapping[str, str]], stream=None) -> None:
    """Print known gaps to stderr and, under GitHub Actions, the step summary."""
    import os
    import sys

    if not gaps:
        return
    lines = ["### First-boot QA known gaps (must be NOTED in the release notes)", ""]
    for gap in gaps:
        lines.append(
            f"- `{gap['profile']}` / {gap['family']} ({gap['board']}): "
            f"{gap['release_note']} ({gap['issue']})"
        )
    text = "\n".join(lines) + "\n"
    print(text, file=stream or sys.stderr, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)
