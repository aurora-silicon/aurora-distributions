# SPDX-License-Identifier: MIT
"""Offline integration with aurora-platform/attestation on PYTHONPATH."""
import base64
import dataclasses
import datetime as dt
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from test_stage1_metadata import _make_stage1_zip
import stage1_hybrid as hybrid

try:
    from sep_stage1 import manifest as platform
except ModuleNotFoundError as exc:
    if exc.name != "sep_stage1":
        raise
    platform = None


@unittest.skipUnless(platform, "requires Platform sep_stage1 on PYTHONPATH")
class Stage1HybridTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.archive, cls.release = _make_stage1_zip(cls.root)
        cls.now = dt.datetime(2026, 12, 15, 10, tzinfo=dt.timezone.utc)
        cls.pins = {}
        cls.signers = {}
        for channel in hybrid.metadata.CHANNELS:
            cls.signers[channel] = {}
            cls.pins[channel] = {}
            for alg, _, _, _ in hybrid.RECORDS:
                kid = f"test-{channel}-{alg}"
                path = cls.root / kid
                subprocess.run(["openssl", "genpkey", "-algorithm", alg, "-out", path],
                               check=True, timeout=10)
                der = subprocess.check_output(["openssl", "pkey", "-in", path,
                                               "-pubout", "-outform", "DER"], timeout=10)
                cls.pins[channel][alg] = kid, hashlib.sha384(der).hexdigest()

                def sign(message, key=path):
                    with tempfile.NamedTemporaryFile() as data:
                        data.write(message)
                        data.flush()
                        return subprocess.check_output([
                            "openssl", "pkeyutl", "-sign", "-inkey", key, "-rawin",
                            "-in", data.name], timeout=10)

                cls.signers[channel][alg] = hybrid.Signer(kid, der, sign)

    def issue(self, channel, **kwargs):
        args = dict(days=1, pins=self.pins, signers=self.signers[channel], now=self.now)
        args.update(kwargs)
        return hybrid.issue(platform, self.archive, self.release, channel=channel, **args)

    def test_all_channels(self):
        with zipfile.ZipFile(self.archive) as zf:
            expected = hashlib.sha384(zf.read("aura-boot.macho")).hexdigest()
        for channel in self.pins:
            with self.subTest(channel=channel):
                raw = self.issue(channel)
                doc = json.loads(raw)
                self.assertEqual(doc["stage1_sha384"], expected)
                self.assertEqual(doc["release_id"], self.release["tag"])
                self.assertEqual([x["record_size"] for x in doc["signatures"]], [128, 7261])
                for entry in doc["signatures"]:
                    key = base64.b64decode(entry["public_key_b64"], validate=True)
                    sig = base64.b64decode(entry["sig_b64"], validate=True)
                    frame = platform.encode_signature_record(entry["alg"], key, sig)
                    self.assertEqual(len(frame), 8192)
                    decoded = platform.decode_signature_record(frame)
                    self.assertEqual(decoded.record_size, entry["record_size"])
                    self.assertEqual((decoded.alg, decoded.pubkey_der, decoded.signature),
                                     (entry["alg"], key, sig))
                trusted = [platform.TrustedSigningKey(kid, alg, pubkey_sha384=pin)
                           for alg, (kid, pin) in self.pins[channel].items()]

                def valid(data, when=self.now):
                    return platform.verify_hybrid_manifest(
                        data, trusted_keys=trusted, now=when, require_channel=channel).valid

                self.assertTrue(valid(raw))
                self.assertFalse(valid(raw, self.now + dt.timedelta(days=1)))
                self.assertFalse(valid(dict(doc, stage1_sha384="0" * 96)))
                for entry in doc["signatures"]:
                    self.assertFalse(valid(dict(doc, signatures=[entry])))
                self.assertGreater(len(raw), 8192)  # JSON is separate from boot records.

    def test_preflight_before_either_signer(self):
        keys = {k: dataclasses.replace(v, sign=Mock()) for k, v in self.signers["edge"].items()}
        other = self.signers["beta"]["ml-dsa-87"]
        with self.assertRaises(ValueError):
            self.issue("edge", signers={**keys, "ml-dsa-87": other})
        with self.assertRaises(ValueError):
            self.issue("edge", signers=keys, days=15)
        with self.assertRaises(ValueError):
            self.issue("edge", signers={"ed25519": keys["ed25519"]})
        with patch.object(platform, "SIGNATURE_RECORD_HEADER_SIZE", 24):
            with self.assertRaisesRegex(ValueError, "unsupported Platform contract"):
                self.issue("edge", signers=keys)
        for signer in keys.values():
            signer.sign.assert_not_called()

    def test_reject_failed_signer(self):
        for alg, _, _, size in hybrid.RECORDS:
            keys = self.signers["edge"].copy()
            keys[alg] = dataclasses.replace(keys[alg], sign=Mock(return_value=bytes(size)))
            with self.assertRaisesRegex(ValueError, "Platform rejected"):
                self.issue("edge", signers=keys)

    def test_release_binding_and_layout(self):
        raw = self.issue("beta")
        archive, release = _make_stage1_zip(self.root, "1.0.0b22")
        opts = dict(channel="beta", pins=self.pins, now=self.now)
        with self.assertRaisesRegex(ValueError, "selected Stage 1"):
            hybrid.verify_release(platform, raw, archive, release, **opts)
        for index, old_extent in enumerate((256, 7680)):
            for extent in (old_extent, 8192, None):
                with self.subTest(index=index, extent=extent):
                    doc = json.loads(raw)
                    entry = doc["signatures"][index]
                    if extent is None:
                        del entry["record_size"]
                    else:
                        entry["record_size"] = extent
                    with self.assertRaises(ValueError):
                        hybrid.verify_release(platform, json.dumps(doc).encode(),
                                              self.archive, self.release, **opts)

    def test_library_only_consumer(self):
        raw = self.issue("edge")
        opts = dict(channel="edge", pins=self.pins, now=self.now)
        with patch.object(hybrid.shutil, "which", return_value=None):
            hybrid.verify_release(platform, raw, self.archive, self.release, **opts)
            for index in (0, 1):
                obj = json.loads(raw)
                entry = obj["signatures"][index]
                entry["sig_b64"] = base64.b64encode(
                    bytes(hybrid.RECORDS[index][3])).decode("ascii")
                with self.assertRaisesRegex(ValueError, "Platform rejected"):
                    hybrid.verify_release(platform, json.dumps(obj).encode(),
                                          self.archive, self.release, **opts)
