import base64
import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import stage1_metadata as sm  # noqa: E402


def _gen_ed25519(tmp: Path, name: str) -> tuple[Path, bytes, str]:
    priv = tmp / f"{name}.pem"
    subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(priv)], check=True, capture_output=True)
    raw_pub = sm.derive_pubkey_from_pem(priv)
    return priv, raw_pub, sm.pubkey_fingerprint(raw_pub)


def _make_stage1_zip(tmp: Path, version: str = "1.0.0b21") -> tuple[Path, dict]:
    zpath = tmp / f"aura-{version}-stage1.zip"
    payloads = {
        "aura.bin": b"AURA-STAGE1-BIN-" + version.encode("ascii"),
        "aura.macho": b"AURA-STAGE1-MACHO-" + version.encode("ascii"),
        "aura-boot.macho": b"AURA-BOOT-MACHO-" + version.encode("ascii"),
        "build_cfg.h": b"#define RELEASE\n#define CHAINLOADING\n",
        "build_tag.h": f'#define BUILD_TAG "{version}"\n'.encode("ascii"),
        "data/execute-window.json": b'{"schema": 1}\n',
    }
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in payloads.items():
            zf.writestr(name, data)
    raw = zpath.read_bytes()
    tag = f"v{version}"
    entry = {
        "tag": tag,
        "version": version,
        "commit": "4dbe902be7f3acf7f17b06449001354798955908",
        "prerelease": "b" in version,
        "release_url": f"https://github.com/aurora-silicon/aura/releases/tag/{tag}",
        "format": "slim-stage1-v1",
        "min_firmware": "27.2",
        "socs": ["t8112", "t6040", "t8140", "t6050"],
        "archive": {
            "name": zpath.name,
            "url": f"https://github.com/aurora-silicon/aura/releases/download/{tag}/{zpath.name}",
            "size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        },
        "members": {
            name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in payloads.items()
        },
    }
    return zpath, entry


class Stage1MetadataTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="test-stage1-meta-")
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)
        self.site = self.root / "site"
        self.site.mkdir()
        self.keys_dir = self.root / "keys/stage1-metadata"
        self.keys_dir.mkdir(parents=True)
        self.now = datetime.datetime(2026, 12, 14, 12, 0, 0, tzinfo=datetime.timezone.utc)

        self.keys: dict[str, tuple[Path, bytes, str]] = {}
        pins: dict[str, list[str]] = {}
        for ch in sm.CHANNELS:
            priv, pub, fp = _gen_ed25519(self.root, ch)
            self.keys[ch] = (priv, pub, fp)
            (self.keys_dir / f"{ch}.pub").write_bytes(pub)
            pins[ch] = [fp]
        (self.keys_dir / "pins.json").write_text(
            json.dumps({"schema_version": 1, "channels": pins}, indent=2) + "\n",
            encoding="utf-8",
        )

    def _write_request(self, entry: dict, name: str = "req.json") -> Path:
        path = self.root / name
        path.write_text(
            json.dumps({"schema_version": 1, "domain": sm.DOMAIN, "release": entry}, indent=2) + "\n",
            encoding="utf-8",
        )
        return path

    def test_empty_site_verifies_cleanly(self):
        self.assertEqual(sm.verify_site(self.site, self.keys_dir, now=self.now, check_expiry=True), 0)

    def test_sign_verify_select_and_monotonic_sequence(self):
        z1, e1 = _make_stage1_zip(self.root, "1.0.0b21")
        req1 = self._write_request(e1, "req1.json")
        sm.verify_stage1_zip(z1, e1)

        m1 = sm.build_and_sign_channel(
            site=self.site,
            keys_dir=self.keys_dir,
            channel="beta",
            request_path=req1,
            priv_pem=self.keys["beta"][0],
            now=self.now,
        )
        self.assertEqual(m1["sequence"], 1)
        self.assertEqual(m1["default_tag"], "v1.0.0b21")
        self.assertEqual(sm.verify_site(self.site, self.keys_dir, now=self.now, check_expiry=True), 1)

        rel = sm.select_release(m1, soc="t8112", target_firmware="27.2")
        self.assertEqual(rel["tag"], "v1.0.0b21")
        with self.assertRaisesRegex(ValueError, "below required"):
            sm.select_release(m1, soc="t8112", target_firmware="26.6.2")
        with self.assertRaisesRegex(ValueError, "not authorized"):
            sm.select_release(m1, soc="t9999", target_firmware="27.2")

        # Second publish increments sequence and preserves prior tag.
        _, e2 = _make_stage1_zip(self.root, "1.0.0b22")
        req2 = self._write_request(e2, "req2.json")
        m2 = sm.build_and_sign_channel(
            site=self.site,
            keys_dir=self.keys_dir,
            channel="beta",
            request_path=req2,
            priv_pem=self.keys["beta"][0],
            now=self.now + datetime.timedelta(hours=1),
        )
        self.assertEqual(m2["sequence"], 2)
        self.assertEqual(m2["default_tag"], "v1.0.0b22")
        self.assertEqual({r["tag"] for r in m2["releases"]}, {"v1.0.0b21", "v1.0.0b22"})

    def test_successor_key_rotation(self):
        priv2, pub2, fp2 = _gen_ed25519(self.root, "stable-next")
        (self.keys_dir / "stable.successor.pub").write_bytes(pub2)
        pins = json.loads((self.keys_dir / "pins.json").read_text(encoding="utf-8"))
        pins["channels"]["stable"].append(fp2)
        (self.keys_dir / "pins.json").write_text(json.dumps(pins) + "\n", encoding="utf-8")

        _, entry = _make_stage1_zip(self.root, "1.0.0")
        req = self._write_request(entry)
        sm.build_and_sign_channel(
            site=self.site,
            keys_dir=self.keys_dir,
            channel="stable",
            request_path=req,
            priv_pem=priv2,
            now=self.now,
        )
        self.assertEqual(sm.verify_site(self.site, self.keys_dir, now=self.now, check_expiry=True), 1)

    def test_rejects_expiry_window_exceeding_channel_policy(self):
        _, entry = _make_stage1_zip(self.root, "1.0.0b21")
        req = self._write_request(entry)
        with self.assertRaisesRegex(ValueError, "between 1 and 14"):
            sm.build_and_sign_channel(
                site=self.site,
                keys_dir=self.keys_dir,
                channel="nightly",
                request_path=req,
                priv_pem=self.keys["nightly"][0],
                expiry_days=15,
                now=self.now,
            )

    def test_rejects_channel_substitution_tamper_clock_rollback_and_equivocation(self):
        _, entry = _make_stage1_zip(self.root, "1.0.0b21")
        req = self._write_request(entry)
        sm.build_and_sign_channel(
            site=self.site,
            keys_dir=self.keys_dir,
            channel="nightly",
            request_path=req,
            priv_pem=self.keys["nightly"][0],
            now=self.now,
        )
        env_path = self.site / "stage1/channels/nightly/manifest.signed.json"
        env_bytes = env_path.read_bytes()
        nightly_keys = sm.load_channel_keys(self.keys_dir, "nightly")
        stable_keys = sm.load_channel_keys(self.keys_dir, "stable")

        # Cross-channel substitution fails.
        with self.assertRaisesRegex(ValueError, "channel mismatch"):
            sm.verify_envelope(env_bytes, expected_channel="stable", keys_by_fingerprint=stable_keys, now=self.now)

        # Not-yet-valid and expired fail closed.
        with self.assertRaisesRegex(ValueError, "not yet valid"):
            sm.verify_envelope(
                env_bytes,
                expected_channel="nightly",
                keys_by_fingerprint=nightly_keys,
                now=self.now - datetime.timedelta(seconds=1),
            )
        with self.assertRaisesRegex(ValueError, "expired"):
            sm.verify_envelope(
                env_bytes,
                expected_channel="nightly",
                keys_by_fingerprint=nightly_keys,
                now=self.now + datetime.timedelta(days=14),
            )

        # Rollback and equal-sequence divergence fail closed.
        _, _, _, raw_sha = sm.verify_envelope(
            env_bytes, expected_channel="nightly", keys_by_fingerprint=nightly_keys, now=self.now,
        )
        with self.assertRaisesRegex(ValueError, "stale manifest sequence"):
            sm.verify_envelope(
                env_bytes,
                expected_channel="nightly",
                keys_by_fingerprint=nightly_keys,
                now=self.now,
                last_verified_sequence=2,
            )
        with self.assertRaisesRegex(ValueError, "divergent manifest"):
            sm.verify_envelope(
                env_bytes,
                expected_channel="nightly",
                keys_by_fingerprint=nightly_keys,
                now=self.now,
                last_verified_sequence=1,
                last_verified_sha256="0" * 64,
            )
        # Same sequence + same SHA-256 is accepted.
        sm.verify_envelope(
            env_bytes,
            expected_channel="nightly",
            keys_by_fingerprint=nightly_keys,
            now=self.now,
            last_verified_sequence=1,
            last_verified_sha256=raw_sha,
        )

        # Detached file mismatch fails verify_site.
        (self.site / "stage1/channels/nightly/manifest.json").write_text("{}\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "differs from signed envelope"):
            sm.verify_site(self.site, self.keys_dir, now=self.now, check_expiry=True)

        # Tampered signature fails.
        env = json.loads(env_bytes.decode("utf-8"))
        env["signature"] = base64.b64encode(b"\x00" * 64).decode("ascii")
        with self.assertRaisesRegex(ValueError, "Ed25519 signature verification failed"):
            sm.verify_envelope(
                json.dumps(env).encode("utf-8"),
                expected_channel="nightly",
                keys_by_fingerprint=nightly_keys,
                now=self.now,
            )

    def test_rejects_symlink_and_unpinned_key(self):
        target = self.root / "other.pub"
        target.write_bytes(self.keys["edge"][1])
        link = self.keys_dir / "edge.pub"
        link.unlink()
        link.symlink_to(target)
        with self.assertRaisesRegex(ValueError, "missing or unsafe primary public key"):
            sm.load_channel_keys(self.keys_dir, "edge")

        link.unlink()
        link.write_bytes(b"\x11" * 32)
        with self.assertRaisesRegex(ValueError, "unpinned public key"):
            sm.load_channel_keys(self.keys_dir, "edge")

    def test_channel_file_policy_and_zip_tamper(self):
        ch_file = self.root / "channel"
        self.assertEqual(sm.resolve_installed_channel(ch_file), "stable")
        for valid in sm.CHANNELS:
            ch_file.write_text(valid + "\n", encoding="utf-8")
            self.assertEqual(sm.resolve_installed_channel(ch_file), valid)
        for refused in ("testing", "rc", "alpha", ""):
            ch_file.write_text(refused + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unsupported channel"):
                sm.resolve_installed_channel(ch_file)

        zpath, entry = _make_stage1_zip(self.root, "1.0.0b21")
        with zipfile.ZipFile(zpath, "a") as zf:
            zf.writestr("aura.elf", b"elf")
        raw = zpath.read_bytes()
        entry["archive"]["size"] = len(raw)
        entry["archive"]["sha256"] = hashlib.sha256(raw).hexdigest()
        with self.assertRaisesRegex(ValueError, "forbidden debug ELF"):
            sm.verify_stage1_zip(zpath, entry)

    def test_cli_round_trip_and_workflow_contract(self):
        zpath, entry = _make_stage1_zip(self.root, "1.0.0b21")
        req = self._write_request(entry)
        script = str(ROOT / "scripts/verify-stage1-metadata.py")

        subprocess.run([sys.executable, script, "verify-request", "--request", str(req), "--zip", str(zpath)], check=True, capture_output=True)
        subprocess.run(
            [
                sys.executable, script, "sign",
                "--site", str(self.site),
                "--keys-dir", str(self.keys_dir),
                "--channel", "beta",
                "--request", str(req),
                "--private-key", str(self.keys["beta"][0]),
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                sys.executable, script, "verify",
                "--site", str(self.site),
                "--keys-dir", str(self.keys_dir),
                "--check-expiry",
            ],
            check=True,
            capture_output=True,
        )

        wf = (ROOT / ".github/workflows/publish-stage1-metadata.yml").read_text(encoding="utf-8")
        self.assertIn("environment: stage1-metadata-${{ inputs.channel }}", wf)
        self.assertIn("STAGE1_METADATA_SIGNING_KEY", wf)
        self.assertIn("verify-stage1-metadata.py verify", wf)
        vc = (ROOT / "scripts/verify-catalogs").read_text(encoding="utf-8")
        self.assertIn("verify-stage1-metadata.py", vc)


if __name__ == "__main__":
    unittest.main()
