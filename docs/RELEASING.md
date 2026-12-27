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

`adopt-set` and `promote-rc` (both `sign` and `apply`) take a required `--qa-receipt`: a schema-1 JSON file with one entry per profile, bound to the delivery tag (adoption) or to the Testing catalog by tag or `testing_catalog_sha256` (promotion). Each entry has a record for every chip family (M1, M2, M3, M4, M5, A18 Pro, M6) from `ryan-lab` or `dj-lab`, with `board` and `evidence`. A family record is either:

- `status: "pass"`. For A18 Pro (MacBook Neo) the record must also show `display_driver: "appledrm"` and true `backlight_sysfs`, `external_dp`, `wifi`, `input` and `speakers_granted`.
- `status: "known-gap"` with a GitHub `issue` URL and a `release_note`. Known gaps are printed to the job summary and `promote-rc` signs them into `rc-promotion.json` as `qa_known_gaps`, next to `qa_receipt_sha256`; copy them into the release notes.

**Both halves of the MacBook Neo.** Apple builds the Neo with one of two video encoders, and an image that starts on one can hang on the other. The receipt for `promote-rc` therefore needs a top-level `neo` map with `encoder-0` (macOS shows `ave` under arm-io) and `encoder-1` (`ave1`). Each half records a fresh installation of one of the set's own images with the shipping installer, on the system firmware new installations get:

- `status: "pass"`, `lab`, `system_firmware`, `loader`, `kernel`, `time` and `evidence`;
- `payload_tag` and `payload_sha256` of the installed image. It must be the image the Neo's catalog row names;
- true `update`, `fresh_install`, `first_setup`, `second_start`, `sleep`, `wifi`, `sound` and `picture`.

A known gap is not accepted for either half. `adopt-set` doesn't ask for them. The other Macs don't have to wait, in this order:

1. With `apple,j700` in `keys/held-models.json`: `adopt-set`, `promote-rc`, then `withhold-models.yml` for every held Mac. Beta serves the images, but not to the Neo. `promote-rc` records `neo_tested: false`.
2. Take `apple,j700` off the list and run `withhold-models.yml` for it with `offer`. Only Testing offers the Neo now. Say there that it is being tested and not released; both Neos install from it.
3. Run it again with `offer` and `qa-receipt`. It needs both halves, then Beta offers the Neo too.

If the Neo isn't held, `promote-rc` itself needs both halves. The site is not published while Beta offers the Neo an image without `neo_tested: true` in `rc-promotion.json`.

`fail`, a missing family, another lab, an unbound tag or catalog, and a Neo `simpledrm` fallback (even as a known gap) are refused.

See [validation evidence](VALIDATION.md) for the final NixOS minimal image's encrypted boot, installed-configuration rebuild and rebuilt-generation boot checks. These developer-run VM results do not promote hardware support or establish a source-version upgrade result.

## Expanding the published 58-model deliveries to 65 Macs

The target `keys/supported-models-65.json` manifest adds J714c/J714s, J716c/J716s, J775c/J775d and J873s. The current public manifest stays at 58 until one atomic adoption replaces it alongside the nine verified Testing profiles. The new entries are experimental and carry the owner warning. Their Restore admission uses the pinned 27.2 (26B123) customer identities, and the installed firmware must satisfy native inspection.

The existing nine Fedora, ALARM and NixOS payloads already carry each new Mac's own board Stage 2 and CTXR members. A `delivery-revision: models65` invocation of `build-payload.yml` therefore makes a metadata-only variant of the immutable original image delivery. The refresh authenticates the original catalog signature and hosted attestation, verifies every payload download part plus the complete ZIP, and reads the fourteen required boot members from that verified ZIP. Each member must contain only its matching T6050 board's DTBs. It neither extracts the OS filesystem images nor rewrites any ZIP member. Installer metadata is external to the ZIP; a ZIP that unexpectedly embeds it is refused. The new catalog retains the original payload URLs, part records, size and digest, while pinning the new metadata artifact at a new immutable `-models65` release URL.

Use the nine adopted image run IDs in `site/installer/profile-builds.json`. Each distribution pins the shared payload workflow and the workflow pins its 65-model metadata producer. `scripts/adopt-set.py --model-cohort models65` requires one signed `-models65` variant for each current profile and original image run. Adoption authenticates the original delivery, checks payload identity and permits the seven `['27.2']` Stage 1 admission additions in the metadata. A failed authentication restores the previous manifest. The Testing root and legacy alias follow the root profile already published before adoption.

Once all nine immutable variants are ready, adopt them in one reviewed change together with the 65-model manifest, publish Pages and verify the signed catalogs. The installer release workflow can then prepare the nine-profile cohort and build a sealed DMG pinned to the reviewed catalog revision. The `qualify-models65.yml` workflow provides a read-only qualification path for the same core ZIPs.

See [channel identity and migration](channels.md) before changing channel routing. Production signing, adoption and DMG publication remain with the distribution/catalog owner.
