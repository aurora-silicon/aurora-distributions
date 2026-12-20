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
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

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


def load_qa_receipt(receipt_path: Path | str) -> tuple[dict[str, Any], str]:
    """Load and structurally validate a schema-1 first-boot QA receipt."""
    path = Path(receipt_path)
    raw = _read_bounded_bytes(path)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in first-boot QA receipt {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != 1:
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
) -> str:
    """Validate that every delivery in `items` has a passing 7-family QA record.

    Families recorded as known gaps are appended to `gaps` when it is given.
    Returns the SHA-256 hex digest of the validated receipt.
    """
    data, digest = load_qa_receipt(receipt_path)
    profiles = data["profiles"]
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
    # Also scan serialized JSON as a fallback for nested catalog layouts.
    return needle in json.dumps(catalog, separators=(",", ":"))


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
    for profile, (testing_raw, testing_catalog) in sorted(sources.items()):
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
    return digest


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
