"""Check both links of the Stage 1 delegation with OpenSSL 3.5 or later."""

from dataclasses import dataclass
import datetime
import hashlib
from pathlib import Path
import re
import subprocess
import tempfile

ED_PREFIX = bytes.fromhex("302a300506032b6570032100")
ML65_PREFIX = bytes.fromhex("308207b2300b0609608648016503040312038207a100")
ML87_PREFIX = bytes.fromhex("30820a32300b060960864801650304031303820a2100")


def read_public(path: Path, limit: int = 65536) -> bytes:
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= limit:
        raise ValueError(f"missing or unsafe public file: {path}")
    return path.read_bytes()


def sign(key: Path, payload: bytes) -> bytes:
    with tempfile.TemporaryDirectory(prefix="stage1-sign-") as td:
        msg = Path(td) / "msg"
        msg.write_bytes(payload)
        return subprocess.check_output(
            ["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", str(key), "-in", str(msg)],
            stdin=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )


def verify(der: bytes, payload: bytes, sig: bytes, algorithm: str) -> None:
    prefix, size, sig_size = {
        "Ed25519": (ED_PREFIX, 44, 64),
        "ML-DSA-65": (ML65_PREFIX, 1974, 3309),
        "ML-DSA-87": (ML87_PREFIX, 2614, 4627),
    }[algorithm]
    if len(der) != size or not der.startswith(prefix) or len(sig) != sig_size:
        raise ValueError(f"invalid {algorithm} public key or signature")
    with tempfile.TemporaryDirectory(prefix="stage1-verify-") as td:
        pub, msg, signature = (Path(td) / name for name in ("pub", "msg", "sig"))
        pub.write_bytes(der)
        msg.write_bytes(payload)
        signature.write_bytes(sig)
        result = subprocess.run(
            ["openssl", "pkeyutl", "-verify", "-rawin", "-pubin", "-keyform", "DER",
             "-inkey", str(pub), "-in", str(msg), "-sigfile", str(signature)],
            capture_output=True,
        )
        if result.returncode:
            raise ValueError(f"{algorithm} signature verification failed")


@dataclass(frozen=True)
class Delegation:
    channel: str
    ed: bytes
    ml: bytes
    start: datetime.datetime
    end: datetime.datetime

    def check(self, channel: str, now: datetime.datetime) -> None:
        if channel != self.channel:
            raise ValueError("certificate channel mismatch")
        if not self.start <= now < self.end:
            raise ValueError("certificate outside validity window")


ROOT_ID = "aurora-production-ryan-20261216T081419Z"
ROOT_PINS_SHA384 = (
    "a83febe7d1cf6dce0c4d53c273d4ceedc8c4ed7d1f159b5655e7cbb6c8db3337fa6bce6d7aeaf5f7c050c8f74067af61"
)


def delegations(directory: Path, channel: str) -> dict[str, Delegation]:
    """Use the locally provisioned root pins. Never take pins from the site."""
    ed_root = read_public(directory / "root-ed25519.der")
    ml_root = read_public(directory / "root-mldsa87.der")
    ed_pin = hashlib.sha384(ed_root).hexdigest()
    ml_pin = hashlib.sha384(ml_root).hexdigest()
    pins = read_public(directory / "root-pins.sha384")
    if (hashlib.sha384(pins).hexdigest() != ROOT_PINS_SHA384
            or pins != f"{ed_pin}  ED25519.der\n{ml_pin}  ML-DSA-87.der\n".encode("ascii")):
        raise ValueError("root pin mismatch")

    def authenticated(name: str) -> bytes:
        message = read_public(directory / (name + ".txt"))
        verify(ed_root, message, read_public(directory / (name + ".root-ed25519.sig")), "Ed25519")
        verify(ml_root, message, read_public(directory / (name + ".root-mldsa87.sig")), "ML-DSA-87")
        return message

    revoked = authenticated("revoked-subkeys")
    if not re.fullmatch(rb"AURORA-REVOKED-SUBKEYS-V1\n(?:[a-f0-9]{64}\n)*", revoked):
        raise ValueError("invalid revocation list")
    blocked = set(revoked.decode("ascii").splitlines()[1:])
    keys = {}
    for stem in (channel, channel + ".successor"):
        if stem != channel and not any(directory.glob(stem + "*")):
            continue
        ed = read_public(directory / (stem + ".pub"))
        ml = read_public(directory / (stem + "-mldsa65.der"))
        if len(ed) != 32 or len(ml) != 1974 or not ml.startswith(ML65_PREFIX):
            raise ValueError("invalid sub-key encoding")
        ed_fp = hashlib.sha256(ed).hexdigest()
        ml_fp = hashlib.sha256(ml).hexdigest()
        cert = authenticated(stem + "-subkey-cert")
        prefix = (
            "AURORA-SUBKEY-CERT-V1\n"
            "purpose=stage1-metadata\n"
            f"channel={channel}\n"
            f"subkey-ed25519-raw-sha256={ed_fp}\n"
            f"subkey-mldsa65-der-sha256={ml_fp}\n"
            f"root={ROOT_ID}\n"
            f"root-pins-file-sha384={ROOT_PINS_SHA384}\n"
        ).encode("ascii")
        if not cert.startswith(prefix):
            raise ValueError("certificate binding mismatch")
        dates = re.fullmatch(rb"not-before=([0-9T:Z-]{20})\nnot-after=([0-9T:Z-]{20})\n", cert[len(prefix):])
        if not dates:
            raise ValueError("invalid certificate dates")
        start, end = (datetime.datetime.strptime(item.decode("ascii"), "%Y-%m-%dT%H:%M:%SZ")
                      .replace(tzinfo=datetime.timezone.utc) for item in dates.groups())
        if start >= end or ed_fp in keys:
            raise ValueError("invalid or duplicate certificate")
        if ed_fp not in blocked and ml_fp not in blocked:
            keys[ed_fp] = Delegation(channel, ed, ml, start, end)
    if not keys:
        raise ValueError("channel keys revoked")
    return keys
