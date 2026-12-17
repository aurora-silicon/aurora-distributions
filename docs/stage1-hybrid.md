# Stage 1 hybrid release manifests

The release helper in `scripts/stage1_hybrid.py` issues a detached [Platform manifest](https://github.com/aurora-silicon/aurora-platform/pull/85) for one release. Its input is the selected, validated release entry and its matching archive. Recovery selects `aura-boot.macho`, so the helper hashes that member with SHA-384. A modified boot object needs a separate approval. This manifest cannot establish what a particular Mac enrolled.

The caller supplies the Platform manifest module, the expected channel, one independently provisioned pin pair for that channel and two signing callbacks. Each callback takes the canonical message bytes and returns a raw signature. The callbacks retain custody of the keys. Each pin is a key ID and the lowercase SHA-384 digest of the exact DER SubjectPublicKeyInfo bytes. The verifier requires both Ed25519 and ML-DSA-87. Change the two pins together during rotation. Keep test pins outside the release trust store.

`issue` verifies the archive and both pins before calling the signers. It checks its output with `verify_release` before returning any bytes. Consumers call `verify_release` with their own selected channel, trusted pins, release entry and archive. They must still check the channel index, expiry, version and rollback policy independently. The helper does not publish, install, change channel selection or provision keys.

Each Platform ASIG v1 record occupies its own 8,192-byte frame. The `record_size` field counts the 20-byte header, DER public key and signature. It excludes trailing zero padding.

| Algorithm | DER public key | Signature | Used bytes | Padding |
|---|---:|---:|---:|---:|
| Ed25519 | 44 | 64 | 128 | 8,064 |
| ML-DSA-87 | 2,614 | 4,627 | 7,261 | 931 |

The two frames require 16,384 bytes. The detached JSON travels separately. Platform signs all top-level fields except `signatures`. The release verifier independently requires the exact used size for each algorithm. Earlier drafts used budgets of 256 and 7,680 bytes and must be regenerated. This helper does not append the frames to the boot payload.

On minimal systems without the OpenSSL executable, the consumer uses Platform’s callback interface with Python cryptography and requires its Ed25519 and ML-DSA-87 key types. Selection happens before verification. A failed signature is final. If neither backend is available, verification stops.

## Reproduce the integration check

Use a trusted checkout of Aurora Platform at `9faec07b39d89a5cd5dd53a83ac9377a628f5012`, an OpenSSL build with ML-DSA-87 and Python cryptography with ML-DSA-87. From the distributions repository run

```sh
export PYTHONPATH=/path/to/aurora-platform/attestation
python3 -c 'from sep_stage1 import manifest'
python3 -m unittest discover -s tests -p 'test_stage1*.py' -v
```

The integration tests create disposable keys for four channels and a synthetic archive. They skip when the Platform package is absent. A skipped integration test provides no release evidence.

## Stage 1 channel metadata

The channel index uses a separate chain from the detached Platform manifest above.
Use OpenSSL 3.5 or later. The verifier pins the root ID and the SHA-384 digest
of the exact two-line root-pins.sha384 file in scripts/stage1_trust.py. Each
line pins one DER SubjectPublicKeyInfo. Provision keys/stage1-metadata locally,
independently of the downloaded site.

Both root signatures (Ed25519 and ML-DSA-87) cover the exact bytes of each
of these files, including the final LF. Replace .txt with .root-ed25519.sig
or .root-mldsa87.sig to locate each raw signature.

* The channel-subkey-cert.txt certificate binds the purpose, channel, SHA-256
  of the raw Ed25519 public key and ML-DSA-65 DER, root ID, root pins digest
  and UTC validity interval. For beta the public files are beta.pub and
  beta-mldsa65.der. The certificate must be valid at issuance and verification.
* revoked-subkeys.txt starts with AURORA-REVOKED-SUBKEYS-V1 followed by LF.
  Each subsequent line contains one lowercase SHA-256 digest and LF. Listing
  either half revokes the pair. Distribute list updates with the trusted keys.
  A stale installation will only know about the revocations it has received.

The protected environment supplies both channel PEMs. Envelope schema 2 adds
key_fingerprint_mldsa65 and signature_mldsa65 to the existing Ed25519 fields.
Both signatures cover the v1 domain, NUL, channel, NUL and exact manifest bytes.
The manifest and unsigned release request retain schema 1. Both signatures
must verify before publication. The site includes manifest.signed.json plus
manifest.json, manifest.json.sig and manifest.json.mldsa65.sig for comparison.

Run this check against the published tree with the locally provisioned keys.

```sh
python3 scripts/verify-stage1-metadata.py verify --site site --keys-dir keys/stage1-metadata --check-expiry
```

A count of zero means no channels were present. Before dispatch, confirm the
requested channel is provisioned and the intended release request hash matches
the archive review. Root keys stay offline.
