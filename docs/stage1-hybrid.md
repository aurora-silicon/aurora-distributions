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
