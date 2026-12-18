import base64
import datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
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

        self.keys = {}
        self.ml = {}
        self.roots = {}
        self.pins = {"schema_version": 2, "root_id": "synthetic"}
        for name, algorithm in (("ed25519", "ED25519"), ("mldsa87", "ML-DSA-87")):
            key, der = self._generate("root-" + name, algorithm)
            self.roots[name] = key
            self.pins[name + "_sha384"] = hashlib.sha384(der).hexdigest()
        pins = (f"{self.pins['ed25519_sha384']}  ED25519.der\n"
                f"{self.pins['mldsa87_sha384']}  ML-DSA-87.der\n").encode("ascii")
        (self.keys_dir / "root-pins.sha384").write_bytes(pins)
        self.digest = hashlib.sha384(pins).hexdigest()
        for attr, value in (("ROOT_ID", "synthetic"), ("ROOT_PINS_SHA384", self.digest)):
            mock_pin = patch.object(sm.trust, attr, value)
            mock_pin.start()
            self.addCleanup(mock_pin.stop)
        self._authenticate("revoked-subkeys.txt", b"AURORA-REVOKED-SUBKEYS-V1\n")
        for channel in sm.CHANNELS:
            self._delegate(channel, channel)

    def _generate(self, name, algorithm):
        key = self.root / (name + ".pem")
        subprocess.run(["openssl", "genpkey", "-algorithm", algorithm, "-out", str(key)], check=True)
        der = subprocess.check_output(["openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"])
        (self.keys_dir / (name + ".der")).write_bytes(der)
        return key, der

    def _authenticate(self, name, data):
        (self.keys_dir / name).write_bytes(data)
        for algorithm, key in self.roots.items():
            (self.keys_dir / f"{Path(name).stem}.root-{algorithm}.sig").write_bytes(sm.trust.sign(key, data))

    def _delegate(self, channel, stem):
        self.keys[stem] = _gen_ed25519(self.root, stem)
        _, pub, fp = self.keys[stem]
        (self.keys_dir / (stem + ".pub")).write_bytes(pub)
        self.ml[stem], der = self._generate(stem + "-mldsa65", "ML-DSA-65")
        body = (
            "AURORA-SUBKEY-CERT-V1\n"
            "purpose=stage1-metadata\n"
            f"channel={channel}\n"
            f"subkey-ed25519-raw-sha256={fp}\n"
            f"subkey-mldsa65-der-sha256={hashlib.sha256(der).hexdigest()}\n"
            "root=synthetic\n"
            f"root-pins-file-sha384={self.digest}\n"
            "not-before=2026-12-01T00:00:00Z\n"
            "not-after=2027-12-01T00:00:00Z\n"
        )
        self._authenticate(stem + "-subkey-cert.txt", body.encode("ascii"))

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
            mldsa_priv_pem=self.ml["beta"],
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
            mldsa_priv_pem=self.ml["beta"],
            now=self.now + datetime.timedelta(hours=1),
        )
        self.assertEqual(m2["sequence"], 2)
        self.assertEqual(m2["default_tag"], "v1.0.0b22")
        self.assertEqual({r["tag"] for r in m2["releases"]}, {"v1.0.0b21", "v1.0.0b22"})

    def test_successor_key_rotation(self):
        self._delegate("stable", "stable.successor")
        _, entry = _make_stage1_zip(self.root, "1.0.0")
        req = self._write_request(entry)
        sm.build_and_sign_channel(
            site=self.site,
            keys_dir=self.keys_dir,
            channel="stable",
            request_path=req,
            priv_pem=self.keys["stable.successor"][0],
            mldsa_priv_pem=self.ml["stable.successor"],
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
                mldsa_priv_pem=self.ml["nightly"],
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
            mldsa_priv_pem=self.ml["nightly"],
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
        with self.assertRaisesRegex(ValueError, "missing or unsafe public file"):
            sm.load_channel_keys(self.keys_dir, "edge")

        link.unlink()
        link.write_bytes(b"\x11" * 32)
        with self.assertRaisesRegex(ValueError, "certificate binding mismatch"):
            sm.load_channel_keys(self.keys_dir, "edge")

    def _publish(self):
        _, entry = _make_stage1_zip(self.root)
        sm.build_and_sign_channel(
            site=self.site, keys_dir=self.keys_dir, channel="beta",
            request_path=self._write_request(entry), priv_pem=self.keys["beta"][0],
            mldsa_priv_pem=self.ml["beta"], now=self.now,
        )
        return self.site / "stage1/channels/beta"

    def test_both_metadata_signatures_required(self):
        root = self._publish()
        envelope = json.loads((root / "manifest.signed.json").read_bytes())
        keys = sm.load_channel_keys(self.keys_dir, "beta")
        for field in ("signature", "signature_mldsa65", "key_fingerprint", "key_fingerprint_mldsa65"):
            for mutation in ("missing", "forged"):
                altered = envelope.copy()
                old = altered.pop(field)
                if mutation == "forged":
                    altered[field] = ("B" if old[0] == "A" else "A") + old[1:]
                with self.subTest(field=field, mutation=mutation), self.assertRaises(ValueError):
                    sm.verify_envelope(json.dumps(altered).encode(), expected_channel="beta",
                                       keys_by_fingerprint=keys, now=self.now)
        envelope["schema_version"] = 1
        with self.assertRaisesRegex(ValueError, "schema_version"):
            sm.verify_envelope(json.dumps(envelope).encode(), expected_channel="beta",
                               keys_by_fingerprint=keys, now=self.now)
        (root / "manifest.json.mldsa65.sig").unlink()
        with self.assertRaises(ValueError):
            sm.verify_site(self.site, self.keys_dir, now=self.now)

    def test_both_root_signatures_and_pins_required(self):
        self._publish()
        for path in sorted(self.keys_dir.iterdir()):
            if not path.name.startswith(("beta", "root", "revoked")):
                continue
            data = path.read_bytes()
            for mutation in ("missing", "forged"):
                path.unlink()
                if mutation == "forged":
                    path.write_bytes(bytes([data[0] ^ 1]) + data[1:])
                with self.subTest(path=path.name, mutation=mutation), self.assertRaises(ValueError):
                    sm.verify_site(self.site, self.keys_dir, now=self.now)
                path.write_bytes(data)

    def test_signed_revocation_and_certificate_policy(self):
        self._publish()
        header = b"AURORA-REVOKED-SUBKEYS-V1\n"
        for file in ("beta.pub", "beta-mldsa65.der"):
            fp = hashlib.sha256((self.keys_dir / file).read_bytes()).hexdigest()
            self._authenticate("revoked-subkeys.txt", header + fp.encode() + b"\n")
            with self.assertRaisesRegex(ValueError, "revoked"):
                sm.verify_site(self.site, self.keys_dir, now=self.now)
        self._authenticate("revoked-subkeys.txt", header + b"0" * 64 + b"\n")
        self.assertEqual(sm.verify_site(self.site, self.keys_dir, now=self.now), 1)
        name = "beta-subkey-cert.txt"
        cert = (self.keys_dir / name).read_bytes()
        for old, new in ((b"channel=beta", b"channel=edge"),
                         (b"stage1-metadata", b"other"),
                         (b"root=synthetic", b"root=other"),
                         (b"2026-12-01", b"2026-12-15"),
                         (b"2027-12-01T00:00:00Z", b"2026-12-14T12:00:00Z")):
            self._authenticate(name, cert.replace(old, new))
            with self.subTest(field=old), self.assertRaises(ValueError):
                sm.verify_site(self.site, self.keys_dir, now=self.now, check_expiry=False)

    def test_manifest_uses_whole_utc_seconds(self):
        for stamp in ("2026-12-10T00:00:00.1Z", "20261210T000000Z", "2026-12-10T00:00Z"):
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                sm._parse_utc(stamp)

    def test_signed_beta_issuance_and_lifetime(self):
        root = self._publish()
        cert = "beta-subkey-cert.txt"
        body = (self.keys_dir / cert).read_bytes()
        self._authenticate(cert, body.replace(b"2026-12-01", b"2026-12-10"))
        envelope = json.loads((root / "manifest.signed.json").read_bytes())
        manifest = json.loads((root / "manifest.json").read_bytes())
        now = datetime.datetime(2026, 12, 18, tzinfo=datetime.timezone.utc)
        for issued, expires, error in (
            ("2026-12-09", "2027-01-05", "certificate outside validity"),
            ("2026-12-10", "2027-01-10", "expiry window exceeds"),
            ("2026-12-10", "2027-01-09", None),
        ):
            with self.subTest(issued=issued, expires=expires):
                manifest.update(issued_at=issued + "T00:00:00Z", expires_at=expires + "T00:00:00Z")
                raw = json.dumps(manifest).encode()
                msg = sm.signed_bytes("beta", raw)
                envelope["manifest"] = base64.b64encode(raw).decode("ascii")
                (root / "manifest.json").write_bytes(raw)
                for key, field, path in (
                    (self.keys["beta"][0], "signature", "manifest.json.sig"),
                    (self.ml["beta"], "signature_mldsa65", "manifest.json.mldsa65.sig"),
                ):
                    signature = sm.trust.sign(key, msg)
                    envelope[field] = base64.b64encode(signature).decode("ascii")
                    (root / path).write_bytes(signature)
                (root / "manifest.signed.json").write_text(json.dumps(envelope))
                if error is None:
                    self.assertEqual(sm.verify_site(self.site, self.keys_dir, now=now, check_expiry=True), 1)
                else:
                    with self.assertRaisesRegex(ValueError, error):
                        sm.verify_site(self.site, self.keys_dir, now=now, check_expiry=True)

    def test_mismatched_private_half_cannot_publish(self):
        _, entry = _make_stage1_zip(self.root)
        for ed, ml in (("beta", "stable"), ("stable", "beta")):
            with self.assertRaises(ValueError):
                sm.build_and_sign_channel(
                    site=self.site, keys_dir=self.keys_dir, channel="beta",
                    request_path=self._write_request(entry), priv_pem=self.keys[ed][0],
                    mldsa_priv_pem=self.ml[ml], now=self.now,
                )
            self.assertFalse((self.site / "stage1").exists())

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
        # CLI uses wall time. Issue a current synthetic certificate.
        current = datetime.datetime.now(datetime.timezone.utc)
        cert = (self.keys_dir / "beta-subkey-cert.txt").read_text().split("not-before=")[0]
        cert += f"not-before={sm._format_utc(current - datetime.timedelta(days=1))}\n"
        cert += f"not-after={sm._format_utc(current + datetime.timedelta(days=90))}\n"
        self._authenticate("beta-subkey-cert.txt", cert.encode("ascii"))
        # Exercise the CLI in a subprocess with independent, test-only root pins.
        script = str(ROOT / "scripts/verify-stage1-metadata.py")
        cli = [sys.executable, "-c", (
            "import runpy,sys; sys.path.insert(0,sys.argv[1]); import stage1_trust as t; "
            f"t.ROOT_ID='synthetic'; t.ROOT_PINS_SHA384='{self.digest}'; "
            "sys.argv=sys.argv[2:]; runpy.run_path(sys.argv[0],run_name='__main__')"
        ), str(ROOT / "scripts"), script]

        subprocess.run([*cli, "verify-keys", "--channel", "beta", "--keys-dir", str(self.keys_dir)],
                       check=True, capture_output=True)
        subprocess.run([*cli, "verify-request", "--tag", entry["tag"], "--request", str(req), "--zip", str(zpath)], check=True, capture_output=True)
        subprocess.run(
            [
                *cli, "sign",
                "--site", str(self.site),
                "--keys-dir", str(self.keys_dir),
                "--channel", "beta",
                "--request", str(req),
                "--mldsa-private-key", str(self.ml["beta"]),
                "--private-key", str(self.keys["beta"][0]),
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                *cli, "verify",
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

    def test_workflows_running_stage1_verification_install_openssl(self):
        triggers = (
            "scripts/verify-catalogs",
            "scripts/adopt-set.py",
            "scripts/verify-stage1-metadata.py",
        )
        matched = []
        for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
            text = path.read_text(encoding="utf-8")
            positions = [text.index(t) for t in triggers if t in text]
            if not positions:
                continue
            matched.append(path.name)
            setup = "bash scripts/ci-stage1-openssl"
            self.assertIn(setup, text, f"{path.name} missing {setup}")
            self.assertLess(
                text.index(setup),
                min(positions),
                f"{path.name} must run {setup} before Stage 1 verification",
            )
        for required in (
            "adopt-delivery.yml",
            "adopt-edge-set.yml",
            "adopt-set.yml",
            "catalog-validation.yml",
            "pages.yml",
            "publish-stage1-metadata.yml",
        ):
            self.assertIn(required, matched)


if __name__ == "__main__":
    unittest.main()
