"""First-start evidence shared by Testing, Edge and Beta catalog checks.

The reviewed QA receipt records measurements. The catalog supplies the payload
digest and the repository supplies the required cases, independently of the
receipt. Keep ADTs and console captures in the private lab evidence store.
"""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re

STAGES = ["stage2", "u-boot", "menu", "kernel"]
MENUS = ("grub", "limine", "systemd-boot")
NEO_VARIANTS = ("reader-ave", "reader-ave1", "noreader-ave", "noreader-ave1")
LAB_BOARDS = ("j316s", "j473", "j615")
MODELS = Path(__file__).resolve().parents[1] / "keys/supported-models.json"


# SHA-256 of the sorted unique [board, cpu_variant] pairs, compact JSON.
# Source and update procedure: docs/RELEASING.md, Image first-start evidence.
FWABI_PAIRS_SHA256 = "64a9c18f9f1aa5a349b0fec2cd43c92e7def6270443a63e6d354cc72b81cdeba"


def _check_coverage(context, cases):
    # Keep the full cohort even for a promotion of a single profile, a held
    # model or a historical Testing revision.
    models = json.loads(MODELS.read_bytes())["supported"]
    if not models or "apple,j700" not in models or len(set(models)) != len(models):
        raise ValueError("invalid first-start model inventory")
    boards = {model.removeprefix("apple,") for model in models}
    if {board for board, _, _ in cases} != boards:
        raise ValueError(f"{context}: emulation does not cover the supported boards")
    pairs = sorted({(board, cpu) for board, cpu, _ in cases})
    encoded = json.dumps(pairs, separators=(",", ":")).encode("ascii")
    if hashlib.sha256(encoded).hexdigest() != FWABI_PAIRS_SHA256:
        raise ValueError(f"{context}: board and CPU/GPU combinations differ from the FWABI inventory")
    expected = {(board, cpu, variant)
                for board, cpu in pairs
                for variant in (NEO_VARIANTS if board == "j700" else ("default",))}
    if cases != expected:
        raise ValueError(f"{context}: require default variants and all four J700 combinations")


def _digest(context, row, name):
    digest = row.get(name)
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError(f"{context}: missing or invalid {name}")
    return digest


def _check_lab_observation(label, lab):
    _digest(label, lab, "esp_clean_sha256")
    # Retain older firmware pairs as regression evidence. Fresh installation
    # coverage on current firmware is a separate release requirement.
    for key in ("system_firmware", "stub_firmware"):
        value = lab.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"(?:[mi]Boot-)?[0-9]+(?:\.[0-9]+)+", value):
            raise ValueError(f"{label}: missing or invalid {key}")
    if lab.get("root_type") != "btrfs" or lab.get("root_path") != "/root":
        raise ValueError(f"{label}: expected the guest to mount the Btrfs root subvolume")
    stage2 = lab.get("stage2")
    if (not isinstance(stage2, str) or not re.fullmatch(r"[A-Za-z0-9_.+-]{1,64}", stage2)
            or stage2.lower() == "unknown"):
        raise ValueError(f"{label}: missing stage2 version")
    stamp = lab.get("observed_at")
    try:
        observed = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        raise ValueError(f"{label}: missing or invalid observed_at") from None
    if not stamp.endswith("+00:00") or observed.isoformat(timespec="seconds") != stamp:
        raise ValueError(f"{label}: expected observed_at in UTC with second precision")


def _release(url):
    """Return the repository and tag from a signed GitHub release asset URL."""
    if isinstance(url, str):
        match = re.fullmatch(
            r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download/([^/?#]+)/[^/?#]+", url)
        if match:
            repo, tag = match.groups()
            owner, name = repo.split("/", 1)
            if owner not in (".", "..") and name not in (".", "..") and tag not in (".", ".."):
                return repo, tag
    return None


def _check_catalog(context, profile, entry, catalog, payload, metadata, catalog_bound):
    models = catalog.get("models")
    if (not isinstance(models, list) or not models or not isinstance(profile, str) or not profile.strip()
            or any(not isinstance(m, dict) or m.get("installationProfile") != profile for m in models)):
        raise ValueError(f"{context}: every signed installationProfile must match the receipt")
    if any(model.get("payloadDigest") != "sha256:" + payload for model in models):
        raise ValueError(f"{context}: payload_sha256 differs from the signed catalog")
    # A metadata-only change can alter the installed ESP without changing
    # the ZIP. Only older catalogs without an installer can use ZIP evidence alone.
    if metadata is None and any("metadataDigest" in m or "metadataArtifact" in m for m in models):
        raise ValueError(f"{context}: missing metadata_sha256 for the signed installer")
    if metadata is not None and any(model.get("metadataDigest") != "sha256:" + metadata for model in models):
        raise ValueError(f"{context}: metadata_sha256 differs from the signed installer")

    # A promoted or re-signed catalog changes its own bytes. The source release
    # of the actual ZIP stays the same, including in held model rows.
    if not any("payloadArtifact" in m or "artifactUrl" in m for m in models):
        return  # Older digest-only records contain no release URL.
    sources = set()
    for model in models:
        artifact = model.get("payloadArtifact", {})
        url = artifact.get("sourceURL") if isinstance(artifact, dict) else None
        sources.add(_release(url if "payloadArtifact" in model else model.get("artifactUrl")))
        if isinstance(artifact, dict) and artifact.get("parts") is not None:
            parts = artifact["parts"]
            if not isinstance(parts, list) or any(not isinstance(part, dict) for part in parts):
                raise ValueError(f"{context}: invalid signed payload parts")
            sources.update(_release(part.get("sourceURL")) for part in parts)
    if len(sources) != 1 or None in sources:
        raise ValueError(f"{context}: missing or mixed signed payload release URLs")
    repo, tag = sources.pop()
    # An exact Testing catalog hash can bind promotion on its own. An offer
    # or restoration must identify the original delivery independently.
    if catalog_bound and "repository" not in entry and "tag" not in entry:
        return
    if entry.get("repository") != repo:
        raise ValueError(f"{context}: repository differs from the signed payload release")
    if entry.get("tag") == tag:
        return
    # The metadata-only 65-model refresh keeps the original ZIP URL. Accept
    # its delivery tag only when every signed metadata URL names that refresh.
    if entry.get("tag") == tag + "-models65" and all(
            isinstance(m.get("metadataArtifact"), dict)
            and _release(m["metadataArtifact"].get("sourceURL")) == (repo, entry["tag"])
            for m in models):
        return
    raise ValueError(f"{context}: tag differs from the signed payload release")


def validate_first_start(profile, entry, labs, catalog=None, *, catalog_bound=False, log_payloads=None):
    """Require a complete emulator matrix and a recovered internal SSD trial."""
    context = f"{profile}/first_start"
    result = entry.get("first_start")
    if (not isinstance(result, dict) or type(result.get("schema")) is not int
            or result["schema"] != 1):
        raise ValueError(f"{context}: required schema-1 image boot evidence missing or invalid")
    payload = _digest(context, result, "payload_sha256")
    metadata = _digest(context, result, "metadata_sha256") if "metadata_sha256" in result else None
    if catalog is not None:
        _check_catalog(context, profile, entry, catalog, payload, metadata, catalog_bound)

    logs, adts, loaders = set(), {}, {}
    templates = set()
    uboots, handoffs = {}, {}
    menus = set()
    releases = set()

    def validate_row(row, label, kind):
        if (not isinstance(row, dict) or row.get("status") != "pass" or row.get("stages") != STAGES
                or row.get("menu") not in MENUS or row.get("payload_sha256") != payload):
            raise ValueError(f"{label}: require this image's Stage 2, U-Boot, menu and kernel")
        release = row.get("kernel_release")
        if not isinstance(release, str) or not re.fullmatch(r"[A-Za-z0-9_.+~-]{1,128}", release):
            raise ValueError(f"{label}: expected a measured kernel release")
        releases.add(release)
        if len(releases) != 1:
            raise ValueError(f"{label}: different kernel releases")
        log = _digest(label, row, "log_sha256")
        if log in logs:
            raise ValueError(f"{label}: reused log_sha256")
        logs.add(log)
        # A trial records a unique boot ID and nonce. A fresh matrix run
        # identifies its full board and variant, even for GPU-only changes.
        # Compare measurements independently of row order and extra notes.
        if log_payloads is not None:
            fields = ("board", "stage1_template_sha256", "boot_sha256", "menu", "menu_sha256", "kernel_release")
            if kind == "emulation":
                fields += ("cpu_variant", "variant", "adt_sha256", "handoff_sha256", "uboot_sha256")
            else:
                fields += ("lab", "stage1_sha256", "stage2", "system_firmware", "stub_firmware",
                           "observed_at", "esp_clean_sha256")
            capture = (kind, *(row.get(key) for key in fields))
            previous_payload, previous_metadata, previous_capture = log_payloads.setdefault(
                log, (payload, metadata, capture))
            if previous_payload != payload:
                raise ValueError(f"{label}: reused log_sha256 across different ZIPs")
            if previous_metadata != metadata:
                raise ValueError(f"{label}: reused log_sha256 across different installer metadata")
            if previous_capture != capture:
                raise ValueError(f"{label}: reused log_sha256 for different first-start measurements")
        menus.add((row["menu"], _digest(label, row, "menu_sha256")))
        if len(menus) != 1:
            raise ValueError(f"{label}: different image menu or EFI entrypoint")
        return _digest(label, row, "boot_sha256")

    emulation = result.get("emulation")
    if not isinstance(emulation, list):
        raise ValueError(f"{context}: missing emulation rows")
    cases = set()
    for index, row in enumerate(emulation):
        label = f"{context}/emulation[{index}]"
        loader = validate_row(row, label, "emulation")
        handoff = _digest(label, row, "handoff_sha256")
        uboot = _digest(label, row, "uboot_sha256")
        if uboots.setdefault(loader, uboot) != uboot:
            raise ValueError(f"{label}: same Stage 2 payload yielded different U-Boot binaries")
        if row.get("regressions") != []:
            raise ValueError(f"{label}: handoff check missing or a regression was detected")
        board, cpu, variant = row.get("board"), row.get("cpu_variant"), row.get("variant")
        if (not isinstance(board, str) or not isinstance(variant, str) or not isinstance(cpu, str)
                or not re.fullmatch(r"[1-9][0-9]*c-[1-9][0-9]*g", cpu)):
            raise ValueError(f"{label}: invalid board, cpu_variant or variant")
        count = row.get("linux_cpu_count")
        if type(count) is not int or str(count) != cpu.partition("c")[0]:
            raise ValueError(f"{label}: Linux CPU count differs from cpu_variant")
        templates.add(_digest(label, row, "stage1_template_sha256"))
        case = (board, cpu, variant)
        if case in cases:
            raise ValueError(f"{label}: duplicate board, cpu_variant and variant")
        cases.add(case)
        adt = _digest(label, row, "adt_sha256")
        # GPU-only differences can be modeled by MMIO with the same ADT.
        identity = (board, cpu.split("-", 1)[0], variant)
        if adts.setdefault(adt, identity) != identity:
            raise ValueError(f"{label}: reused adt_sha256")
        # The handoff contains the CPU map. GPU-only differences can
        # share both the modeled input and the emitted tree.
        if handoffs.setdefault(handoff, identity) != identity:
            raise ValueError(f"{label}: reused handoff_sha256 across boards or variants")
        if loaders.setdefault(board, loader) != loader:
            raise ValueError(f"{label}: board variants used different Stage 2 payloads")
    _check_coverage(context, cases)

    lab = result.get("lab")
    label = f"{context}/lab"
    loader = validate_row(lab, label, "lab")
    configured = _digest(label, lab, "stage1_sha256")
    if configured == _digest(label, lab, "stage1_template_sha256"):
        raise ValueError(f"{label}: expected Stage 1 configured for the trial ESP")
    if lab.get("regressions", []) != []:
        raise ValueError(f"{label}: expected a clean lab observation")
    if templates != {lab["stage1_template_sha256"]}:
        raise ValueError(f"{label}: lab and model must start the same Stage 1 template")
    _check_lab_observation(label, lab)
    board = lab.get("board")
    if (not isinstance(lab.get("lab"), str) or lab["lab"] not in labs or board not in LAB_BOARDS
            or loaders.get(board) != loader):
        raise ValueError(f"{label}: expected lab board with matching image loader")
    for flag in ("internal_ssd", "one_shot", "watchdog", "returned"):
        if lab.get(flag) is not True:
            raise ValueError(f"{label}: {flag} must be true")
