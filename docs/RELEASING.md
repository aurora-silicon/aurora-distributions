# Aurora distribution releases

Aurora Fedora Remix, Aurora Alarm and Aurora NixOS each have KDE, GNOME and minimal profiles. Image assembly, signed delivery and physical qualification are separate entries in `site/installer/profile-builds.json`. A successful build does not promote a profile to Stable or mark hardware tests complete.

## Renew beta Stage 1 metadata

**Renew before 2027-01-09 UTC.** [Sequence 1](https://github.com/aurora-silicon/aurora-distributions/actions/runs/50188045181) made `v1.0.0b23` the beta default and expires on 2027-01-16 at 23:59:49 UTC. Clients reject expired metadata. For subsequent releases, use the latest verified expiry and allow at least seven days for renewal.

1. On current main, run `python3 scripts/verify-stage1-metadata.py verify --check-expiry`. Record the sequence, default tag and expiry in `site/stage1/channels/beta/manifest.json`. Check that the delegation covers the renewal period and that the signed revocations are current.
2. Verify the current default's public Stage 1 archive and request against the approved release. Use the request JSON SHA-256 for `request_sha256`. For b23 it is `d3211238950ff2330be269131c8f39e3625b97fd024c2df2ef1d429350cf1cfa`.
3. Dispatch `publish-stage1-metadata.yml` on main with `channel=beta`, the verified current default as `aura_tag`, `set_default=true` and the request digest. Check the preparation summary. Ryan must approve the `stage1-metadata-beta` deployment in GitHub.
4. After Pages deploys, verify the [live beta catalog](https://aurorasilicon.org/aurora-distributions/stage1/channels/beta/manifest.signed.json) and its three companion files against the published commit. Recheck both signatures and expiry, confirm the sequence increased and run `aurora-stub upgrade-aura --list` with the beta package. Check that the default stayed on the intended release and record the next renewal date.

## Images and packages

Each distribution repository owns its native AArch64 package builds and `images.yml` workflow. Fedora publishes signed RPM snapshots and an authenticated repository for each supported Fedora release, listed on the [Fedora feed index](https://aurorasilicon.org/fedora-aurora/). ALARM publishes signed packages and databases, listed on the [ALARM feed index](https://aurorasilicon.org/alarm-aurora/). NixOS publishes signed NARs through its binary cache; the [NixOS page](https://aurorasilicon.org/nixos-aurora/) gives the address and key.

Dispatch the distribution's `publish-payload.yml` with its profile and successful image run ID. The reusable workflow verifies that the image came from a successful main-branch build, authenticates the native Recovery template, assembles the payload, signs its schema-5 profile catalog and uploads an immutable GitHub prerelease. No engine archive is built, pinned or uploaded. Large payloads retain a whole-file digest and use separately pinned download parts. Private device calibration and Neo policy inputs are excluded from public deliveries.

The payload's catalog enables the Macs its installer producer lists, and adoption admits it only when they are exactly `keys/supported-models.json` on main. `scripts/select-plain-producer.py` therefore builds each delivery without a `delivery-revision` with the pinned producer whose list is that file. It refuses a cohort that no pinned producer, or more than one, lists. When main adopts another cohort, the same lookup selects that cohort's producer.

Dispatch `adopt-set.yml` here with the selected repository/tag pairs. It verifies signatures, public model coverage, profile bindings, image provenance and increasing catalog sequences before committing the complete set. It then explicitly dispatches the Pages workflow. Testing carries development images. Edge stays signed-empty until an independently qualified Edge release is published; Stable stays an authenticated empty catalog until a qualified release is deliberately promoted. A tagged beta reaches Beta (`rc`) with `promote-rc.yml`, which publishes an adopted Testing set unchanged except for its signed channel (see [channel identity](channels.md#beta-rc)). `native-only-catalogs.yml` re-signs those empty catalogs as schema 5 with each release.

Before committing a single profile, a set or an Edge train, the adoption workflow runs `python3 scripts/check_stage1.py` on the staged signed catalogs. It downloads each distinct new payload once, verifies the part and ZIP digests and compares the enrolled Stage 1 object to the raw image. The common image and any secure variant must meet the latest published Aura release, including betas. Drafts and nightly tags do not set the minimum. Allow temporary space for the largest ZIP. If the check fails, rebuild the affected images with the current Aura source and publish new signed deliveries before retrying adoption.

For the Stage 2-only maintenance release v1.0.0b21.1, retain the original
`aura-1.0.0b21-stage1.zip` from [v1.0.0b21](https://github.com/aurora-silicon/aura/releases/tag/v1.0.0b21).
Adoption downloads that archive and checks its name, size and SHA-256.
The [b21.1 release](https://github.com/aurora-silicon/aura/releases/tag/v1.0.0b21.1)
contains the Stage 2 ZIP, its debug ZIP and SHA256SUMS. The check recognizes
that exact set by uploaded names, sizes and SHA-256 digests. If b21.1 carries
a Stage 1 ZIP, adoption also downloads it and requires an exact copy of the
b21 archive. The raw Stage 1 image and its boot object in each payload must
still match the published b21 members. A later release sets its own minimum.
Verify the Stage 2 build separately.

## Installer app

The installer app is built in aurora-installer by `native-installer-dmg.yml`, after `native-only-catalogs.yml` here has signed the release's catalogs and they are committed. [Release procedure](updates.md#release-procedure) step 6 has the order. The app bundles the nine profile catalogs, runs only its built-in native engine and accepts only schema-5 catalogs.

The 2.1.x developer builds and their `native-developer-build.yml` workflow are retired. That workflow verified and bundled the pinned engine runtime, which no longer exists, and could not run against schema-5 catalogs. Their [2.1.1 release](https://github.com/aurora-silicon/aurora-installer/releases/tag/native-dev-20261018.2) stays published for reference only.

`site/installer/native-downloads.json` pins the 2.1.1 app ZIP and developer package URLs, sizes and SHA-256 digests, so the app download URL in older immutable payload catalogs keeps working. Sign its exact bytes with the catalog key using Ed25519 and place the raw 64-byte signature beside it as `native-downloads.json.sig`. The pinned public key is independent of Apple's app-signing system.

The Pages job runs the focused tests, authenticates every raw catalog, and runs `scripts/fetch-native-downloads.py`. That script authenticates the download manifest before fetching, verifies both release files, and places the ZIP at the compatibility path recorded in the manifest. This path preserves the old app download URL in immutable payload catalogs. The binary is added only to the Pages artifact and is ignored by Git. Future payload catalogs use the actual immutable GitHub release URL. A missing signature, altered asset or unsafe URL/path fails deployment.

After publication, verify the live signed manifest, the current catalogs and the compatibility ZIP against their expected digests. When changing the reusable payload workflow, update the distribution repositories' pinned workflow revision after this repository's coherent release commit has passed deployment. This does not require rebuilding existing images.

Public catalogs admit every model in `keys/supported-models.json`: every M1 to M6 Mac with a device tree in Aurora's kernel, and the MacBook Neo. Boards listed under `stage1_caution` stay enabled and qualified; the installer warns their owners, with the recovery steps, before installing. The Neo and every M4 and later Mac need their own board Stage 2 in every payload, so the image's kernel must carry each one's device tree. Public deliveries carry no Neo firmware, calibration or radio policy; the native installer derives them on the Mac being installed. A payload assembled with private Neo policy inputs stays local, and adoption refuses it.

## Qualification and storage

Retain source revisions, package manifests, signatures, images, test logs and rollback artifacts. Check free space and estimate download plus extraction plus copy peaks before local artifact operations; retain at least 8 GiB reported free on the development host. Completed superseded data may move off-host only after a lossless byte verification and with exact restore commands. The emergency reserve is not build space.

Before promoting hardware support, complete the installation, owner setup, encryption/unlock, updates and reboot checks on that device. An owner-deferred Recovery step remains pending in the evidence, even when build and VM checks have passed.

### First-boot QA receipt

`adopt-set`, `adopt-delivery`, `adopt-edge-set`, `native-only-catalogs`, and both steps of `promote-rc` require `--qa-receipt` (`qa-receipt`). When `native-only-catalogs.yml` prepares a Stable baseline (`stable-source-revision`), it also requires `--stable-qa` (`stable-qa`), with both Neo halves passed if Stable enables the MacBook Neo. Supply a schema-1 JSON file with one entry per profile, bound to the delivery tag (adoption) or to the Testing catalog by tag or `testing_catalog_sha256` (promotion). Each entry has a record for every chip family (M1, M2, M3, M4, M5, A18 Pro, M6) from `ryan-lab` or `dj-lab`, with `board` and `evidence`. Two outcomes qualify.

- `status: "pass"`. For A18 Pro (MacBook Neo) the record must also show `display_driver: "appledrm"` and true `backlight_sysfs`, `external_dp`, `wifi`, `input` and `speakers_granted`.
- `status: "known-gap"` with a GitHub `issue` URL and a `release_note`. Known gaps are printed to the job summary and `promote-rc` signs them into `rc-promotion.json` as `qa_known_gaps`, next to `qa_receipt_sha256`. Copy them into the release notes.

**Both halves of the MacBook Neo.** Apple builds the Neo with one of two video encoders, and an image that starts on one can hang on the other. The receipt for `promote-rc` therefore needs a top-level `neo` map with `encoder-0` (macOS shows `ave` under arm-io) and `encoder-1` (`ave1`). Each half records a fresh installation of one of the set's own images with the shipping installer, on the system firmware new installations get:

- `status: "pass"`, `lab`, `system_firmware`, `stub_firmware`, `loader`, `kernel`, `time` and `evidence`;
- `payload_tag` and `payload_sha256` of the installed image. It must be the image the Neo's catalog row names;
- true `update`, `fresh_install`, `first_setup`, `second_start`, `sleep`, `wifi`, `sound` and `picture`.

Read both versions on each Neo before testing. Record the system from
`system-fw-version` and the stub from `os-fw-version`. For this installer
the stub is 27.2. Reviewed system versions are 27.2, 27.3 and 27.3.1.
If a label is unknown, retain the corresponding `iboot1-version` or
`iboot2-version`. Only readings listed in `NEO_INSTALL_FIRMWARE` in
`firstboot_qa_gate.py` qualify. Review this table with each firmware change.
Keep older pairs as regression evidence. Check coverage of a newer system
with the shipping stub separately across release rows.

A known gap is not accepted for either half. `adopt-set` doesn't ask for them. The other Macs don't have to wait, in this order:

1. With `apple,j700` in `keys/held-models.json`: `adopt-set`, `promote-rc`, then `withhold-models.yml` for every held Mac. Beta serves the images, but not to the Neo. `promote-rc` records `neo_tested: false`.
2. Take `apple,j700` off the list and run `withhold-models.yml` for it with `offer` and `testing_qa`. Only Testing offers the Neo now. Both Neos install from Testing.
3. Run it again with `offer`, `rc_qa` and `qa-receipt`. The first-start results in `rc_qa` cover each affected Beta image. The `qa-receipt` input separately proves that both Neo halves passed. A single file can satisfy both inputs.

The hold defers only the two physical Neo rows. The full emulation matrix and one recovered internal SSD trial per image remain mandatory at every step that offers images.

If the Neo isn't held, `promote-rc` itself needs both halves. For every Beta image offered to the Neo, publication requires `neo_tested: true` and the matching `neo_payload_digest` in `rc-promotion.json`. The digest identifies each image in the qualified set. The two physical Neo rows apply to the set. Each image still requires its own emulation and internal trial.

`fail`, a missing family, another lab, an unbound tag or catalog, and a Neo `simpledrm` fallback (even as a known gap) are refused.

### Image first-start evidence

Include the measured `first_start` object under each `profiles[profile]`, alongside `families`.
The family exception above never waives either first-start test. Older receipts without these
measurements remain useful as history. They cannot qualify a new delivery or promotion.
Use compact JSON or two-space indentation to keep a full set within the 2 MiB receipt limit.

Beta checks the selected Testing sequences when signing and again when applying.
If Testing advances between jobs, repeat with the current Testing set and its
matching QA receipt. Promoting an older selection requires an explicit
`allow-older` dispatch. The existing Beta promotion floor always applies.

* Set `schema` to integer 1. Record the SHA-256 of the complete payload ZIP in
  `payload_sha256` and repeat it in every row. Every signed catalog model must name that
  same payload and `installationProfile`. Use 64 lowercase hexadecimal characters without
  a prefix for receipt digests.
* If any signed model declares `metadataDigest` or `metadataArtifact`, include
  `first_start.metadata_sha256` from the trial with the signed installer metadata.
  This digest must match every model's `metadataDigest`, including disabled models.
  A changed installer can specify a different ESP size for an identical ZIP.
  Repeat the checks with the new metadata before adopting, promoting, offering
  or restoring the image. Only catalogs without either field can use ZIP evidence
  alone for image identity. Both first-start tests still apply.
* Match `repository` and `tag` to the signed ZIP and part URLs, including disabled models.
  For a metadata-only `-models65` delivery, the refreshed tag also qualifies when every
  metadata URL names that refresh and the ZIP URLs name its original build.
  During promotion, `testing_catalog_sha256` alone can bind a first-start result
  to the exact Testing catalog. Keep both `repository` and `tag` on every profile
  named by a physical Neo result so the separate Neo check can match the installed
  release. Re-offers and restores also need both release fields.
* `emulation` has 103 rows covering all 100 public CPU/GPU combinations across
  the 65 boards in `keys/supported-models.json`. Set `board` without the `apple,`
  prefix and `cpu_variant` to the total CPU and GPU core counts, such as
  `10c-8g`. Each combination needs one row with `variant` equal to `default`, except for
  `j700`. Run all four J700 combinations, `reader-ave`, `reader-ave1`, `noreader-ave`
  and `noreader-ave1`. The fingerprint reader and encoder selection vary independently.
  Record the modeled input `adt_sha256`, emitted `handoff_sha256` and embedded
  `uboot_sha256` for each case. Include the empty `regressions` array from a clean
  handoff check. GPU-only changes may share an ADT and handoff tree when the
  emulator models the difference through MMIO. Changes of board, CPU count,
  reader or encoder require distinct ADTs and distinct handoff trees.
  Each Stage 2 payload must yield the same embedded U-Boot across runs.
  Record `linux_cpu_count` as an integer from the enabled CPU nodes in the
  final Linux device tree. It must agree with the CPU count in `cpu_variant`.
  Check the CPU map against those nodes before exporting the record.
  Every run needs its own log digest. Profiles or channels can share a lab or
  emulator capture only when the ZIP, installer metadata and measurements
  match. Within a set or combined channel check, a repeated log digest must
  refer to the same trial or the same emulated board and full variant,
  including GPU count. Reordering rows does not change the comparison.
  A metadata refresh can change the installed ESP even with the same ZIP.
  Repeat both tests after a refresh.
* `lab` is one row from the locked lab machine. Include `lab` with the same provenance
  choices as above, the measured `stage1_sha256` and the four booleans `internal_ssd`,
  `one_shot`, `watchdog` and `returned`. Each must be true. Record the result only after
  confirming the normal system returned. The current raw Stage 1 trial boards are
  `j316s`, `j473` and `j615`. The configured trial Stage 1 digest must differ
  from the original template. If the lab row includes `regressions`, it must
  be an empty array.
  Record the mounted guest root from `findmnt` in the lab row. Require
  `root_type` equal to `btrfs` and `root_path` equal to `/root`. Another
  subvolume on the same filesystem would have the same UUID.
  Include `esp_clean_sha256` in the lab row only. Use the 64 lowercase hex
  digits of the SHA-256 digest of the private `lab/esp-clean` record. The
  guest writes this record to the disposable root after flushing and
  unmounting the trial ESP. The exporter checks its trial name, boot ID and
  guest log digest. A completed log alone cannot confirm cleanup. Repeat
  older trials that lack this record.
  Read both firmware versions on the Mac before the trial. Record `system_firmware`
  from `system-fw-version` and `stub_firmware` from `os-fw-version` as dotted numeric
  strings such as `27.2`. If either label is `unknown`, use the corresponding raw
  `iboot1-version` or `iboot2-version` string with its `mBoot-` or `iBoot-` prefix.
  Include the observed loader version in `stage2` and the observation time in
  `observed_at` as UTC with seconds, for example `2026-12-27T04:35:00+00:00`.
  Older firmware pairs count for regression testing. Release qualification separately
  requires current system and stub firmware coverage and fresh installs on both Neo variants.
* Start each emulation with the configured raw Stage 1 from the delivery.
  Record the digest of the original `esp/aurora/stage1.bin` before configuring
  its target as `stage1_template_sha256` on every model and the lab row. All
  rows must agree. The lab also records the configured trial file's digest
  in `stage1_sha256`. Starting at Stage 2 alone is useful for diagnosis only.
* Every row must record `board`, `status` equal to `pass`, `stages` exactly
  `["stage2","u-boot","menu","kernel"]`, `boot_sha256` of the board's complete
  Stage 2 payload, `menu` (`grub`, `limine` or `systemd-boot`), `menu_sha256` of
  `EFI/BOOT/BOOTAA64.EFI` and a distinct `log_sha256`. All rows must use the same
  menu, EFI file and measured `kernel_release`. All rows for a board must use the same Stage 2 payload.

Each row traces the image's own loader chain into the first kernel messages. Emulation
can resume from the measured U-Boot entry with that exact U-Boot and handoff tree.
A separate boot under generic EFI firmware cannot qualify as a continuation. Review the original private captures
against the receipt before approving it. The release scripts check coverage, consistency
and catalog identity. They cannot authenticate physical execution from a hash alone.
Keep captures, ADTs and machine-specific data out of the receipt and repository.

The release gate pins a digest derived from the
[public FWABI variants](https://github.com/aurora-silicon/linux/blob/4ee2d1cd8e394b0a0eb0d2241b2208a6299cf5c5/tools/aurora-fwabi/variants.json).
When updating that inventory, review the board and core counts, refresh the test
fixture in `tests/qa_fixtures.py` and update `FWABI_PAIRS_SHA256` in
`scripts/first_start.py` together. Run the following from a Linux checkout to
compute the digest. This uses the public core counts alone.

```python
import hashlib, json
from pathlib import Path

spec = json.loads(Path("tools/aurora-fwabi/variants.json").read_bytes())
pairs = sorted({(board, f"{sum(v['cpu'])}c-{v['gpu']}g")
                for soc in spec["socs"].values()
                for board, variants in soc["boards"].items()
                for v in variants})
print(hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode("ascii")).hexdigest())
```

Nightly collection filters candidates by receipt before dispatch. The adopters check the
payload identity against authenticated catalogs before writing, and Beta checks it again
at signing and application. Retain each image's reviewed receipts with the rollback
artifacts so the same evidence can qualify a return to those files.

### Offering held images again

To re-enable a Mac on an existing image, first review its entry in
`keys/held-models.json`. Run `withhold-models.yml` with `offer` enabled and give
the repository paths of the reviewed schema-1 receipts for the affected channels.
Use `testing_qa` for Testing and `rc_qa` for Beta. If both channels change, supply
each path. A shared receipt can cover identical images. Include the complete `first_start` record above
for every affected profile in that channel.

Both `scripts/withhold-models.py sign --offer` and `apply --offer` accept
`--testing-qa` and `--rc-qa`. Both check each authenticated catalog for a single
`installationProfile` and match every row's payload digest and release source to the receipt.
A catalog can change channel, sequence or hold state while retaining the same tested ZIP.
Holding back Macs or disabling an entire named image with `--whole-image` remains
available without QA receipts.

### Restoring an earlier delivery

Use `restore-images.yml` with `revision` and `profiles`. Supply `testing_qa` or
`rc_qa` for each channel where the earlier catalog changes an enabled row or
re-enables a Mac. Both signing and application check the earlier signed ZIP against
the reviewed receipts. A restored Beta offer to the Neo also needs both Neo halves
in `rc_qa`. A passing record for the image being withdrawn cannot qualify a
different ZIP. Pre-first-start public images recorded in
`keys/legacy-rollback-images.json` may be restored without a `first_start`
receipt for their exact recorded payload/metadata digests and originally offered
models; signature, sequence and `keys/held-models.json` checks remain enforced.
Images released after the gate always require their reviewed receipts.
Restoring or re-offering a verified Beta image to the Neo updates
`neo_tested` and `neo_payload_digest` for the affected profiles in
`rc-promotion.json`. The publication check compares that digest to the served
Neo image. The Testing sequence floor stays at the latest promotion.
A rehearsal on the current revision or a pure withdrawal needs
no receipt. See [channel recovery](channels.md#going-back-to-earlier-images).

See [validation evidence](VALIDATION.md) for the final NixOS minimal image's encrypted boot, installed-configuration rebuild and rebuilt-generation boot checks. These developer-run VM results do not promote hardware support or establish a source-version upgrade result.

## Expanding the published 58-model deliveries to 65 Macs

The target `keys/supported-models-65.json` manifest adds J714c/J714s, J716c/J716s, J775c/J775d and J873s. The current public manifest stays at 58 until one atomic adoption replaces it alongside the nine verified Testing profiles. The new entries are experimental and carry the owner warning. Their Restore admission uses the pinned 27.2 (26B123) customer identities, and the installed firmware must satisfy native inspection.

The existing nine Fedora, ALARM and NixOS payloads already carry each new Mac's own board Stage 2 and CTXR members. A `delivery-revision: models65` invocation of `build-payload.yml` therefore makes a metadata-only variant of the immutable original image delivery. The refresh authenticates the original catalog signature and hosted attestation, verifies every payload download part plus the complete ZIP, and reads the fourteen required boot members from that verified ZIP. Each member must contain only its matching T6050 board's DTBs. It neither extracts the OS filesystem images nor rewrites any ZIP member. Installer metadata is external to the ZIP; a ZIP that unexpectedly embeds it is refused. The new catalog retains the original payload URLs, part records, size and digest, while pinning the new metadata artifact at a new immutable `-models65` release URL.

Use the nine adopted image run IDs in `site/installer/profile-builds.json`. Each distribution pins the shared payload workflow and the workflow pins its 65-model metadata producer. `scripts/adopt-set.py --model-cohort models65` requires one signed `-models65` variant for each current profile and original image run. Adoption authenticates the original delivery, checks payload identity and permits the seven `['27.2']` Stage 1 admission additions in the metadata. A failed authentication restores the previous manifest. The Testing root and legacy alias follow the root profile already published before adoption.

Once all nine immutable variants are ready, adopt them in one reviewed change together with the 65-model manifest, publish Pages and verify the signed catalogs. The installer release workflow can then prepare the nine-profile cohort and build a sealed DMG pinned to the reviewed catalog revision. The `qualify-models65.yml` workflow provides a read-only qualification path for the same core ZIPs.

See [channel identity and migration](channels.md) before changing channel routing. Production signing, adoption and DMG publication remain with the distribution/catalog owner.
