import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from qa_fixtures import first_start

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import firstboot_qa_gate as gate  # noqa: E402

ADOPT_SPEC = importlib.util.spec_from_file_location("adopt_set", ROOT / "scripts/adopt-set.py")
adopter = importlib.util.module_from_spec(ADOPT_SPEC)
ADOPT_SPEC.loader.exec_module(adopter)


def _complete_families():
    return {
        "M1": {"status": "pass", "lab": "ryan-lab", "board": "j316s", "evidence": "https://example.invalid/m1"},
        "M2": {"status": "pass", "lab": "ryan-lab", "board": "j473", "evidence": "https://example.invalid/m2"},
        "M3": {"status": "pass", "lab": "ryan-lab", "board": "j615", "evidence": "https://example.invalid/m3"},
        "M4": {"status": "pass", "lab": "ryan-lab", "board": "j713", "evidence": "https://example.invalid/m4"},
        "M5": {"status": "pass", "lab": "ryan-lab", "board": "k114s", "evidence": "https://example.invalid/m5"},
        "A18 Pro": {
            "status": "pass",
            "lab": "dj-lab",
            "board": "j700",
            "display_driver": "appledrm",
            "backlight_sysfs": True,
            "external_dp": True,
            "wifi": True,
            "input": True,
            "speakers_granted": True,
            "evidence": "https://example.invalid/neo",
        },
        "M6": {"status": "pass", "lab": "dj-lab", "board": "k114x", "evidence": "https://example.invalid/m6"},
    }


class FirstBootQAGateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.tmp = Path(self.temporary.name)
        self.items = [
            {"repository": "aurora-silicon/debian-aurora", "tag": "payload-debian-kde-50602324403"},
            {"repository": "aurora-silicon/alarm-aurora", "tag": "payload-arch-kde-50602697593"},
        ]
        self.receipt_data = {
            "schema": 1,
            "profiles": {
                "debian-kde": {
                    "repository": "aurora-silicon/debian-aurora",
                    "tag": "payload-debian-kde-50602324403",
                    "families": _complete_families(),
                    "first_start": first_start(),
                },
                "arch-kde": {
                    "repository": "aurora-silicon/alarm-aurora",
                    "tag": "payload-arch-kde-50602697593",
                    "families": _complete_families(),
                    "first_start": first_start(),
                },
            },
        }

    def _write_receipt(self, data=None, name="receipt.json"):
        path = self.tmp / name
        path.write_text(json.dumps(self.receipt_data if data is None else data))
        return path

    def test_valid_seven_family_receipt_passes_adoption(self):
        path = self._write_receipt()
        digest = gate.validate_adoption_qa(path, self.items)
        self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_missing_chip_family_is_refused(self):
        for missing in ("A18 Pro", "M6", "M1"):
            data = copy.deepcopy(self.receipt_data)
            del data["profiles"]["debian-kde"]["families"][missing]
            path = self._write_receipt(data, f"missing-{missing.replace(' ', '')}.json")
            with self.assertRaisesRegex(ValueError, f"missing required chip family.*{missing}"):
                gate.validate_adoption_qa(path, self.items)

    def test_failed_family_status_is_refused(self):
        data = copy.deepcopy(self.receipt_data)
        data["profiles"]["arch-kde"]["families"]["M4"]["status"] = "fail"
        path = self._write_receipt(data)
        with self.assertRaisesRegex(ValueError, "did not pass"):
            gate.validate_adoption_qa(path, self.items)

    def test_invalid_lab_is_refused(self):
        data = copy.deepcopy(self.receipt_data)
        data["profiles"]["debian-kde"]["families"]["M2"]["lab"] = "unknown-lab"
        path = self._write_receipt(data)
        with self.assertRaisesRegex(ValueError, "invalid lab provenance"):
            gate.validate_adoption_qa(path, self.items)

    def test_neo_simpledrm_fallback_and_missing_checks_are_refused(self):
        data = copy.deepcopy(self.receipt_data)
        data["profiles"]["debian-kde"]["families"]["A18 Pro"]["display_driver"] = "simpledrm"
        path = self._write_receipt(data, "neo-simpledrm.json")
        with self.assertRaisesRegex(ValueError, "appledrm"):
            gate.validate_adoption_qa(path, self.items)

        for flag in gate.NEO_REQUIRED_BOOLEANS:
            data = copy.deepcopy(self.receipt_data)
            data["profiles"]["debian-kde"]["families"]["A18 Pro"][flag] = False
            path = self._write_receipt(data, f"neo-{flag}.json")
            with self.assertRaisesRegex(ValueError, flag):
                gate.validate_adoption_qa(path, self.items)

    def test_stale_payload_tag_is_refused(self):
        data = copy.deepcopy(self.receipt_data)
        data["profiles"]["debian-kde"]["tag"] = "payload-debian-kde-49999999999"
        path = self._write_receipt(data)
        with self.assertRaisesRegex(ValueError, "QA receipt covers"):
            gate.validate_adoption_qa(path, self.items)

    def test_symlink_receipt_is_refused(self):
        target = self._write_receipt(name="real.json")
        link = self.tmp / "link.json"
        link.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "missing or unsafe"):
            gate.validate_adoption_qa(link, self.items)

    def test_adopt_set_refuses_bad_receipt_before_running_adopter(self):
        data = copy.deepcopy(self.receipt_data)
        del data["profiles"]["arch-kde"]
        path = self._write_receipt(data)
        called = []
        with self.assertRaisesRegex(ValueError, "arch-kde: missing"):
            adopter.adopt_set(self.items, "current", self.tmp, lambda *a, **k: called.append(a), qa_receipt=path)
        self.assertEqual(called, [])

    def test_testing_takes_a_set_before_the_neo_halves_are_tested(self):
        path = self._write_receipt(self.receipt_data)
        self.assertNotIn("neo", self.receipt_data)
        called = []
        adopter.adopt_set(self.items, "current", self.tmp, lambda *a, **k: called.append(a), qa_receipt=path)
        self.assertEqual(len(called), len(self.items) + 1)

    def test_promotion_qa_binds_tag_and_catalog_sha(self):
        catalog = {
            "models": [
                {
                    "installationProfile": "debian-kde",
                    "payloadDigest": "sha256:" + "a"*64,
                    "artifactUrl": "https://github.com/aurora-silicon/debian-aurora/releases/download/payload-debian-kde-50602324403/root.img.zst"
                }
            ]
        }
        raw = json.dumps(catalog).encode()
        sources = {"debian-kde": (raw, catalog)}

        path = self._write_receipt()
        gate.validate_promotion_qa(path, sources)

        bad_catalog = {
            "models": [
                {
                    "installationProfile": "debian-kde",
                    "payloadDigest": "sha256:" + "a"*64,
                    "artifactUrl": "https://github.com/aurora-silicon/debian-aurora/releases/download/payload-debian-kde-99999999999/root.img.zst"
                }
            ]
        }
        with self.assertRaisesRegex(ValueError, "not referenced by the Testing catalog"):
            gate.validate_promotion_qa(path, {"debian-kde": (json.dumps(bad_catalog).encode(), bad_catalog)})

        sha_data = copy.deepcopy(self.receipt_data)
        sha_data["profiles"]["debian-kde"]["testing_catalog_sha256"] = hashlib.sha256(raw).hexdigest()
        sha_path = self._write_receipt(sha_data, "sha.json")
        gate.validate_promotion_qa(sha_path, sources)

        sha_data["profiles"]["debian-kde"]["testing_catalog_sha256"] = "0" * 64
        bad_sha_path = self._write_receipt(sha_data, "bad-sha.json")
        with self.assertRaisesRegex(ValueError, "testing_catalog_sha256 mismatch"):
            gate.validate_promotion_qa(bad_sha_path, sources)

    def _known_gap(self, data, profile, family, **extra):
        record = data["profiles"][profile]["families"][family]
        record.update({
            "status": "known-gap",
            "issue": "https://github.com/aurora-silicon/aurora-platform/issues/999",
            "release_note": f"{family} first boot has a known issue",
        })
        record.update(extra)
        return record

    def test_documented_known_gap_is_accepted_and_reported(self):
        data = copy.deepcopy(self.receipt_data)
        self._known_gap(data, "debian-kde", "M3")
        neo = data["profiles"]["arch-kde"]["families"]["A18 Pro"]
        for flag in gate.NEO_REQUIRED_BOOLEANS + ("display_driver",):
            neo.pop(flag)
        self._known_gap(data, "arch-kde", "A18 Pro")
        path = self._write_receipt(data, "gap.json")
        gaps = []
        gate.validate_adoption_qa(path, self.items, gaps)
        self.assertEqual([(g["profile"], g["family"]) for g in gaps],
                         [("debian-kde", "M3"), ("arch-kde", "A18 Pro")])
        self.assertEqual(gaps[0]["issue"], "https://github.com/aurora-silicon/aurora-platform/issues/999")

        summary = self.tmp / "summary.md"
        import io
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            gate.report_known_gaps(gaps, stream=io.StringIO())
        text = summary.read_text()
        self.assertIn("known gaps", text)
        self.assertIn("`debian-kde` / M3 (j615)", text)

    def test_known_gap_without_issue_or_note_is_refused(self):
        for extra, pattern in [({"issue": ""}, "GitHub issue URL"),
                               ({"issue": "see chat"}, "GitHub issue URL"),
                               ({"release_note": " "}, "release_note")]:
            data = copy.deepcopy(self.receipt_data)
            self._known_gap(data, "debian-kde", "M5", **extra)
            path = self._write_receipt(data, "bad-gap.json")
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, pattern):
                gate.validate_adoption_qa(path, self.items)

    def test_known_gap_keeps_lab_and_neo_simpledrm_refusals(self):
        data = copy.deepcopy(self.receipt_data)
        self._known_gap(data, "debian-kde", "A18 Pro", display_driver="simpledrm")
        with self.assertRaisesRegex(ValueError, "simpledrm"):
            gate.validate_adoption_qa(self._write_receipt(data, "gap-neo.json"), self.items)
        data = copy.deepcopy(self.receipt_data)
        self._known_gap(data, "debian-kde", "M2", lab="elsewhere")
        with self.assertRaisesRegex(ValueError, "invalid lab provenance"):
            gate.validate_adoption_qa(self._write_receipt(data, "gap-lab.json"), self.items)

    def test_promotion_returns_known_gaps(self):
        catalog = {"models": [{"installationProfile": "debian-kde", "payloadDigest": "sha256:" + "a"*64,
                               "artifactUrl": "https://github.com/aurora-silicon/debian-aurora/"
                                              "releases/download/payload-debian-kde-50602324403/root.img.zst"}]}
        data = copy.deepcopy(self.receipt_data)
        self._known_gap(data, "debian-kde", "M6")
        gaps = []
        gate.validate_promotion_qa(self._write_receipt(data, "gap-rc.json"),
                                   {"debian-kde": (json.dumps(catalog).encode(), catalog)}, gaps)
        self.assertEqual([(g["profile"], g["family"]) for g in gaps], [("debian-kde", "M6")])

    def test_cli_requires_qa_receipt_for_adopt_and_promote(self):
        adopt_res = subprocess.run(
            [sys.executable, str(ROOT / "scripts/adopt-set.py"), "--deliveries", "[]"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(adopt_res.returncode, 0)
        self.assertIn("--qa-receipt", adopt_res.stderr)

        promote_res = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/promote-rc.py"),
                "sign",
                "--source",
                str(self.tmp),
                "--models",
                str(self.tmp),
                "--current",
                str(self.tmp),
                "--signing-key",
                str(self.tmp),
                "--output",
                str(self.tmp / "out"),
                "--label",
                "beta.1",
                "--source-revision",
                "0" * 40,
            ],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(promote_res.returncode, 0)
        self.assertIn("--qa-receipt", promote_res.stderr)


class CommittedNightlyReceiptTests(unittest.TestCase):
    def test_historical_nightly_receipts_cannot_qualify_new_images(self):
        receipts = sorted((ROOT / "qa/nightly").glob("*.json"))
        self.assertTrue(receipts)
        for path in receipts:
            profiles = json.loads(path.read_bytes())["profiles"]
            historical = path.name.startswith(("20261221-", "20261222-", "20261223-", "20261224-")) or (
                path.name in ("20261227-beta4.json", "20261227-neofix.json"))
            if historical:
                for profile, entry in profiles.items():
                    with self.subTest(receipt=path.name, profile=profile), self.assertRaisesRegex(ValueError, "first_start"):
                        gate.validate_adoption_qa(path, [entry])
            else:
                # Exercise the same cross-image log checks as adoption.
                with self.subTest(receipt=path.name):
                    gate.validate_adoption_qa(path, list(profiles.values()))

    def test_rejects_nonstandard_json_constants_and_unhashable_neo_lab(self):
        with tempfile.TemporaryDirectory() as tmp:
            nan_path = Path(tmp) / "nan.json"
            nan_path.write_text('{"schema": 1, "profiles": {"x": NaN}}')
            with self.assertRaisesRegex(ValueError, "non-standard JSON constant"):
                gate.load_qa_receipt(nan_path)
            bad_lab = Path(tmp) / "lab.json"
            bad_lab.write_text(json.dumps({
                "schema": 1,
                "profiles": {"fedora-gnome": {"tag": "payload-fedora-gnome-1"}},
                "neo": {"encoder-0": {"status": "pass", "lab": ["ryan-lab"]}},
            }))
            with self.assertRaisesRegex(ValueError, "invalid lab"):
                gate.require_both_neos(bad_lab, {})


if __name__ == "__main__":
    unittest.main()
