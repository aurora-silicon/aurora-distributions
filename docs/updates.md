# How Aurora updates reach installed Macs

This is the overview for the four distributions. Each distribution repository has its own runbook
([ALARM](https://github.com/aurora-silicon/alarm-aurora/blob/main/docs/updates.md),
[Fedora](https://github.com/aurora-silicon/fedora-aurora/blob/main/docs/updates.md),
[NixOS](https://github.com/aurora-silicon/nixos-aurora/blob/main/docs/updates.md),
[Debian](https://github.com/aurora-silicon/debian-aurora#the-apt-repository)).

## The pipeline

```
aura main ─┐                       ┌─ PR "Track upstream: …" (bot branch auto/track-sources)
linux      ├─ track-sources.yml ───┤    CI dispatched on the exact head; merged when green
mesa       ┘  (every 30 min)       └─ merge commit on main
                                          │
                          build workflow on main (or the PR's dispatched build, reused)
                                          │
              publish workflow: resolve newest build per package ─ collect (no secrets)
                                          │                         verify artifact digest,
                                          │                         attestation, version order
                                          ▼
                     sign (testing-signing environment, key on stdin, no network)
                                          │
                     immutable signed snapshot release + build provenance attestation
                                          │
              deploy (channel = testing) ──► Pages: aurorasilicon.org/<repo>/…  ──► installed systems
                                          │
              promote.yml (stable-promotion environment: required reviewer) ──► stable channel
                                          │
              optional: images.yml ─► publish-payload.yml (by hand) ─► signed payload release
                                          │
              adoption into the installer catalogs: adopt-set.yml here, by hand, as today
```

Every step is a GitHub Actions workflow, every artifact a GitHub Release asset, every feed a GitHub Pages
site. Nothing runs outside GitHub.

| Distribution | Testing feed | Stable feed | What a channel is |
|---|---|---|---|
| Arch Linux ARM | `aurorasilicon.org/alarm-aurora/testing/aarch64` | `…/stable/aarch64` | a copy of one signed snapshot release (`testing-YYYYMMDD.N`) |
| Fedora | `aurorasilicon.org/fedora-aurora/44/testing/aarch64` | `…/44/stable/aarch64` | the signed metadata of one snapshot; RPMs stay at that release's URLs |
| NixOS | Git ref `channel-testing` | Git ref `channel-stable` | a nixos-aurora commit whose outputs are in the one signed cache, `pkgs.aurorasilicon.org/nixos-aurora/cache` |
| Debian | `aurorasilicon.org/debian-aurora/testing`, suite `aurora` | `…/stable`, suite `aurora-stable` | the signed apt repository of one snapshot release (`testing-YYYYMMDD.N`) |

Today every distribution serves only its Testing channel; Stable (and Edge) appear when their first snapshot
is promoted or adopted.

Promotion copies already-signed bytes to the stable path (ALARM, Fedora) or moves the stable ref (NixOS).
Nothing is rebuilt or re-signed, so stable receives exactly what testing users ran. A snapshot can be
promoted only if testing has served it, and only after `STABLE_MIN_SOAK_HOURS`.

## What installed systems do today

| | ALARM | Fedora | NixOS | Debian |
|---|---|---|---|---|
| Feed | `[aurora]` in `/etc/pacman.conf`, `Server = …/testing/aarch64`, `SigLevel = Required DatabaseRequired` | `/etc/yum.repos.d/aurora.repo`, `baseurl=…/44/testing/aarch64`, `gpgcheck=1`, `repo_gpgcheck=1` | `extra-substituters` = the Aurora cache, `extra-trusted-public-keys` = `aurora-nixos-1:…` | `/etc/apt/sources.list.d/aurora.sources`, `URIs: …/debian-aurora/testing`, `Suites: aurora`; Debian's own packages from live Debian testing |
| Trust | Aurora key locally signed at build; `aurora-keyring` package | `/etc/pki/rpm-gpg/RPM-GPG-KEY-aurora`, owned by `aurora-repos` | key compiled into the system from `keys/cache.pub` | `aurora-archive-keyring` package; its `aurora.pref` pins `o=Aurora Silicon` at 995 |
| Follows | testing | testing | the Git ref `channel-testing`; `flake.lock` pins the installed commit until `sudo aurora-update` (images before Alpha 10 pin one commit until the one-time edit in nixos-aurora `docs/updates.md`) | testing |
| Kernel or aura update | pacman hook runs `update-aura` (`update-m1n1` on older installs): aura + every DTB of the newest kernel + U-Boot into the ESP Stage 2; mkinitcpio rebuilds the initramfs | `kernel-install` runs dracut and `update-aura` (RPM triggers on the aura and U-Boot paths) | every rebuild runs `aurora-install-stage2`: the same aura + every DTB + U-Boot file, checked at build and install time, written only when it changes, previous kept as `m1n1/boot.bin.old` | `/etc/kernel/postinst.d/zz-aurora-update-aura` and dpkg triggers on `/usr/lib/aurora-boot` run `update-aura`; dracut rebuilds the initramfs |
| Device firmware | read from the ESP at boot by the initramfs hook; never redistributed | same (dracut module) | same (initrd service) | same (dracut module) |

Every image follows testing; stable is chosen at image build time (below). Nothing upgrades unattended on
any distribution. The installer's own channels (`stable`, `rc`, `testing`, `edge` in `aurora-installer/macOS/Release/release.json`,
shown as Stable, Beta, Nightly and Edge) choose installer catalogs, not package feeds: a Beta install and a Nightly install
follow the same Testing feed. Which channel a new install uses is in [channels.md](channels.md).

## Images and the installer

`images.yml` in each repository takes a `channel` input, default `testing` (NixOS also offers `pinned`,
the old exact-commit input). Building stable images is the moment installed systems start following
stable; it is a deliberate decision. For NixOS the image writes
`github:aurora-silicon/nixos-aurora/channel-<channel>` into `/etc/nixos/flake.nix` and locks it to the
image commit, so the first rebuild reproduces the installed system and `sudo aurora-update` takes the
newest signed update.

The installer keeps choosing payloads through its signed catalogs. Payload releases are published
with `publish-payload.yml`, and adopting them into the catalogs stays `adopt-set.yml` here, run by a
person.

## Switches

Everything automatic is controlled by a repository variable in each distribution repository; a variable
that is not `true` is off. The settings in force since 2026-10-23:

| Variable | Effect | Set to |
|---|---|---|
| `TRACK_SOURCES` | Open or refresh the pin PR every 30 minutes | off until workflows may open PRs (see Settings), then `true` |
| `AUTO_MERGE_SOURCES` | Merge that PR once every CI run on its exact head has passed and its policy allows it | off; turn on after about a week of clean tracker PRs |
| `AUTO_PUBLISH_TESTING` | Publish a signed snapshot after each successful main build (and every 6 h) | `true` |
| `AUTO_DEPLOY_TESTING` | Make that snapshot the live testing feed | off: every installed system follows testing, so deploying stays a deliberate step |
| `AUTO_IMAGES` | Rebuild the three images after a testing deploy | off |
| `STABLE_MIN_SOAK_HOURS` | Minimum time on testing before promotion (default 0) | unset |
| `TRACKER_APP_CLIENT_ID` | Use this GitHub App (key in the `source-tracking` environment) instead of the workflow token | unset |

Merge policy per source lives in each repository's `tracking.json`. A proposal is never merged
automatically when upstream history was rewritten, when the kernel's version changes
(`auto-same-version`), when the archive cannot be proven to equal the commit's Git tree, when a recipe
needs a hand edit (for example a changed Cargo git dependency), or when the kernel and Mesa disagree on the
GPU UAPI (`updatelib.uapi_report`: any constant, record size or field offset both define differently).

## Security

### Signing keys

| Key | Signs | Lives in | Used by |
|---|---|---|---|
| ALARM package key `A33623FB…` | packages, pacman databases | `alarm-aurora` environment `testing-signing` | `publish.yml` job `sign` |
| Fedora RPM key (`fedora-aurora/keys/fingerprint.txt`) | RPMs, `repomd.xml`, metadata archive | `fedora-aurora` environment `testing-signing` | `publish.yml` job `sign` |
| APT archive key `EC1D8379…` | `Release` files of Debian and Ubuntu | `debian-aurora` and `ubuntu-aurora`, environment `testing-signing` in each | `packages.yml` and `deploy-pages.yml` |
| Nix cache key `aurora-nixos-1` | narinfo files | `nixos-aurora` environment `testing-signing` | `publish-cache.yml` job `sign` |
| Installer catalog key (`keys/catalog.ed25519.pub`) | catalogs, download manifests | `catalog-signing` environment in all four repositories | `build-payload.yml` job `sign`, `native-only-catalogs.yml` |

Rules the workflows follow:

- A signing job holds no write token, runs only on `main` (the environment's branch policy), receives a
  candidate whose SHA-256 the preceding unprivileged job recorded, and checks it before signing.
- The key reaches the signer on stdin of a container started with `--network none`; package-manager
  installs happen in an earlier step without the secret. Nothing echoes it; GitHub masks it in logs.
- Build jobs never see a key. The NixOS build job used to sign its own export with the cache key on every
  push or manual run, from any branch; it now exports unsigned, and only the publisher signs metadata it
  verified.
- Pull-request and fork workflows never reference a signing environment. The tracker's write-scoped jobs
  apply a patch the read-only planner produced, refuse a patch that touches anything but `sources.json` and
  the tracked recipes, and never execute fetched code.
- Every third-party action is pinned by commit SHA. Every workflow starts from `permissions: {}` and
  grants each job only what it uses.

Every signing key exists only as a secret of its environment; repository-level copies were removed on
2026-10-23 after the keys were copied with libsodium sealed boxes (the plaintext never left GitHub).

### Provenance

- Build jobs attest what they produce (`actions/attest-build-provenance`): ALARM packages, Fedora RPMs,
  NixOS cache artifacts, filesystem images.
- Publication verifies those attestations (`gh attestation verify --signer-workflow … --source-digest
  <commit>`) before signing, for every build whose workflow attests.
- Snapshot, cache and payload releases carry a `SHA256SUMS` and an attestation covering every asset it
  lists (`subject-checksums: SHA256SUMS`; the `SHA256SUMS` file itself is not a subject, so it has no
  attestation of its own). Deployment, promotion and catalog adoption (`adopt-delivery.py`) verify it;
  releases published before this change are accepted and reported as unattested.
- Payload releases (`payload-<profile>-<run>` in each distribution repository) are attested by the
  reusable `build-payload.yml` of this repository, not by a workflow of the repository that holds the
  release. `gh attestation verify <asset> --repo aurora-silicon/<repo>` alone therefore fails with
  `Error: verifying with issuer "sigstore.dev"`; name the signer as `adopt-delivery.py` does:

  ```sh
  gh attestation verify catalog.json --repo aurora-silicon/debian-aurora \
    --signer-workflow aurora-silicon/aurora-distributions/.github/workflows/build-payload.yml \
    --deny-self-hosted-runners
  ```
- Source archives: every pin carries a SHA-256 (and, for NixOS, the same hash in SRI form). The tracker
  additionally recomputes the archive's Git tree hash and compares it with the commit's tree, so the hash
  pinned is the hash of exactly that commit. Fedora and NixOS builds verify every archive against
  `sources.json`; ALARM's git-sourced recipes are pinned by commit ID (see Gaps).

### Threat model

| Threat | Mitigation | Residual risk |
|---|---|---|
| A compromised or careless PR branch exfiltrates a signing key | Keys only in environments restricted to `main`; signing jobs consume verified artifacts only | Until secrets move to environments, any branch workflow can read them |
| The bot proposes a malicious pin | Pins move only forward along the tracked branch; Git tree proof; CI on the exact head; merge withheld on rewritten history, version change or UAPI conflict | A malicious commit merged upstream is faithfully tracked: upstream review is the control |
| A tampered CI artifact is published | Artifact digest from the API, attestation tied to workflow and commit, re-verification of package signatures before upload | A compromised GitHub-hosted runner during the build |
| Rollback or freeze attack (old signed snapshot served) | Deploys refuse a lower package version (pacman/RPM rules) or a pin that moves backwards, unless `allow-downgrade` is approved in `stable-promotion` | A client that never checks feed freshness keeps whatever it last saw |
| Promotion of something untested | Stable only accepts what testing served, after the soak time, with a required reviewer | Reviewer approves without looking |
| Pages hijack or domain loss | Clients verify signatures with keys installed in the image, never fetched from the feed; `feeds-health.yml` verifies live signatures with keys read from the repositories | **Every feed, cache and catalog depends on `aurora-silicon/aurora-silicon.github.io` staying public with Pages and the `aurorasilicon.org` custom domain.** On the Free plan, making it private turns Pages off and takes all of them offline (as on 2026-10-23, 01:46 UTC) |
| Key compromise | Rotation through the keyring package / repo package / trusted-key list (below); separate environments per repository | Installed systems trust the old key until they update |
| Supply chain of actions and images | Actions pinned by SHA; the signer container is pinned by digest | Build containers still use `fedora:44` by tag |

### Verification checklist

Before turning on automation, and after any change to these workflows:

1. Environments exist with branch policy `main`; `stable-promotion` has required reviewers; each signing
   secret exists only in its environment (`gh secret list -R <repo>` shows none of them).
2. `gh api repos/aurora-silicon/<repo>/actions/permissions/workflow` shows `default_workflow_permissions:
   read` and `can_approve_pull_request_reviews: false`.
3. A `dry-run` of each publish workflow succeeds: it resolves builds without a run list, verifies
   attestations, signs with a throwaway key, and (NixOS) has Nix verify every signature.
4. The newest snapshot release has `SHA256SUMS`, and `gh attestation verify <asset> --repo
   aurora-silicon/<repo>` passes for a package and for the database or metadata archive. For a payload
   release, add `--signer-workflow aurora-silicon/aurora-distributions/.github/workflows/build-payload.yml`
   (see Provenance).
5. On an installed system: `pacman -Syu` reports `aurora.db` signature OK; `dnf makecache` succeeds with
   `repo_gpgcheck=1`; `nix store verify --store https://pkgs.aurorasilicon.org/nixos-aurora/cache
   --trusted-public-keys "$(cat keys/cache.pub)" <a kernel path>` passes.
6. `feeds-health.yml` is green; its issue is closed.
7. `channels.json` on each repository's `channels` branch names the snapshot the site serves.

## Key rotation and revocation

An installed system accepts a new key only from an update it can still verify with the old one. One that
does not have the new key when the old one stops signing can no longer update by itself. So the order is
the same for every distribution, and each step is published before the next one starts:

1. **Ship the new public key.** The old key keeps signing everything, this update included.
2. **Wait.** Publish images that carry both keys and adopt them in every installer channel: a system installed
   from an older image trusts only the old key until its first update. Then give installed systems months to
   update, and announce the date of the switch.
3. **Switch.** The new key signs; the old one stays trusted, because packages and snapshots it signed are
   still served.
4. **Remove the old key** from installed systems, once nothing that only it signed is served any more. Then
   delete its private half.

A system that missed the switch needs its owner: install the current keyring package by hand, after comparing
its fingerprint with the one in the distribution's repository.

- **ALARM.** Step 1: add the new public key to `packages/aurora-keyring/aurora.key` and its fingerprint as a
  new line in `aurora-fingerprint`, update the checksums, bump `pkgrel` and publish; the package's install
  script runs `pacman-key --populate aurora`. Step 3: change `keys/aurora-alarm.asc` and
  `keys/fingerprint.txt`, here and in omarchy-aurora, whose repository the same key signs, and the secret in
  both `testing-signing` environments. Step 4: list the old fingerprint in `aurora-revoked` and drop it from
  `aurora-fingerprint`.
- **Debian and Ubuntu.** They share one archive key, so every step happens in both repositories. The files and
  the exact order are in `packages/aurora-archive-keyring/keys/README.md` of
  [debian-aurora](https://github.com/aurora-silicon/debian-aurora/blob/main/packages/aurora-archive-keyring/keys/README.md)
  and [ubuntu-aurora](https://github.com/aurora-silicon/ubuntu-aurora/blob/main/packages/aurora-archive-keyring/keys/README.md).
- **Fedora.** `aurora-repos` owns the repository file, the key file and the list of retired keys. The files and
  the exact order are in fedora-aurora's
  [docs/updates.md](https://github.com/aurora-silicon/fedora-aurora/blob/main/docs/updates.md#replacing-the-signing-key).
- **NixOS.** Systems trust `extra-trusted-public-keys` from the flake. Step 1: add the new key next to the old
  one. Step 3: sign with both keys, not only the new one: a narinfo carries several `Sig:` lines, and
  `sign-cache-metadata.py` keeps signatures it does not replace, so systems that have not rebuilt keep working.
  Step 4: drop the old key and its signatures.
- **Installer catalogs.** The trust root is compiled into the installer (`trust-root.ed25519.pub`) and a catalog
  has one signature, so an installer that is already downloaded stops working at the switch. Release the
  installer with the new key first, and switch the catalogs when it is the one offered for download.

If a key leaks, waiting is worse than cutting systems off: delete the secret, publish the new key and a
snapshot signed with it at once, retire the old key in the same update (ALARM `aurora-revoked`, Fedora
`retired-keys`, Debian, Ubuntu and NixOS by dropping it), and announce the manual step above. Whoever holds the
leaked key can sign that update too, so owners must compare the fingerprint. Rotate the installer only if the
catalog key leaked.

## Robustness

- Every archive download retries rate limits and server errors with backoff that honours `Retry-After`,
  and moves to the next source on a checksum mismatch. Builds read archives first from each repository's
  `source-cache` release, which the tracker fills with verified copies; codeload is the fallback.
- NixOS CI places pinned archives in the store before building, so fetchurl's three quick retries no
  longer decide whether a kernel build starts (`scripts/prefetch-sources.py`).
- The empty NixOS artifact: run 39747554132's first kernel attempt failed on a codeload 429 and, because
  the upload ran `if: always()`, left a 136-byte `nix-kernel-closure` beside the real 1.2 GB one from the
  re-run. Failed attempts now upload under `failed-…-attempt-N`, and every collector uses only the newest
  artifact of each name.
- Publishing derives its inputs: the newest qualifying build per package, carrying unchanged packages from
  the newest snapshot. When a package has no publishable build (for example after a builder change or an
  expired artifact), the publish run requests a main build of exactly those packages and finishes; the
  build's completion triggers publication again.

## Release procedure

A release (an Alpha, for example) uses the same chain as everyday updates; only the deploys, image builds,
adoption and DMG are dispatched by hand.

1. **Pins.** Source updates land on `main` as merge commits: the tracker's PR (`auto/track-sources`) or a
   hand-made PR. `main` builds the changed packages on push.
2. **Snapshots (automatic).** When the builds finish, `publish.yml` (ALARM, Fedora) and
   `publish-cache.yml` (NixOS) publish `testing-YYYYMMDD.N` and `cache-testing-YYYYMMDD.N`. A package
   without a current build is rebuilt on `main` first, and publication runs again by itself. To publish at
   once: `gh workflow run publish.yml -R aurora-silicon/<repo> --ref main` (NixOS: `publish-cache.yml`).
   Check that the release has `SHA256SUMS` and that its run summary lists the expected versions.
3. **Testing feeds (by hand).**
   ```sh
   gh workflow run deploy-snapshot.yml -R aurora-silicon/alarm-aurora  --ref main -f channel=testing -f release-tag=<alarm tag>
   gh workflow run deploy-snapshot.yml -R aurora-silicon/fedora-aurora --ref main -f channel=testing -f release-tag=<fedora tag>
   gh workflow run deploy-cache.yml    -R aurora-silicon/nixos-aurora  --ref main -f release-tag=<cache tag>
   ```
   No approval is needed for a newer snapshot on testing. `deploy-cache.yml` also moves `channel-testing`,
   which new NixOS installs follow.
4. **Images.** ALARM: `images.yml -f profile=arch-<p> -f release-tag=<alarm tag>`. Fedora:
   `images.yml -f profile=fedora-<p>` (builds from the testing feed just deployed). NixOS:
   `images.yml -f desktop=<p>` on `main`, which must be the commit `channel-testing` now names, so every
   hardware output comes from the signed cache, and its image job also builds the checked Stage 2 that
   installed systems refresh. With `AUTO_IMAGES=true` the deploy dispatches all three. Release notes for
   the first channel-following NixOS release (Alpha 10) carry the one-time `flake.nix` edit for existing
   installs (nixos-aurora `docs/updates.md`).
5. **Payloads.** `publish-payload.yml -f profile=<profile> -f image-run=<image run>` for each of the nine
   images. The catalog is signed in `catalog-signing`; the release carries
   `SHA256SUMS` and an attestation.
6. **Adoption, catalogs, installer** (here and in aurora-installer, unchanged): `adopt-set.yml` with the
   nine deliveries (it verifies signatures and attestations), `native-only-catalogs.yml` for the release
   tag (it also re-signs the empty stable and rc catalogs as schema 5), commit the signed catalogs, then
   `native-installer-dmg.yml`. Deliveries are schema 5 and carry no engine archive.
7. **Stable** (when the team decides): `gh workflow run promote.yml -R aurora-silicon/<repo> --ref main`,
   approved by a `stable-promotion` reviewer (`gh api` can approve the pending deployment).

## Settings and decisions

In force since 2026-10-23:

- **Environments** (`scripts/setup-update-environments.sh`): `testing-signing`, `catalog-signing` and
  `source-tracking` are limited to `main`; `stable-promotion` is limited to `main` and requires a review by
  DjDeveloperr, with self-review allowed so the same account can dispatch and approve. Every signing key
  lives only in its environment; the repository-level copies were removed.
- **Tracker PRs** are opened by the workflow token, which needs "Allow GitHub Actions to create and
  approve pull requests" in alarm-aurora, fedora-aurora and nixos-aurora only. The organization setting
  currently forbids it, so `TRACK_SOURCES` stays off. To turn the tracker on, an organization owner enables
  the setting under Organization settings, Actions, General, Workflow permissions (repositories stay off
  unless enabled individually), then:
  ```sh
  for r in alarm-aurora fedora-aurora nixos-aurora; do
    gh api --method PUT repos/aurora-silicon/$r/actions/permissions/workflow \
      -f default_workflow_permissions=read -F can_approve_pull_request_reviews=true
    gh variable set TRACK_SOURCES -R aurora-silicon/$r --body true
  done
  ```
  The workflow token is acceptable only while no branch requires reviews, because any workflow could then
  approve its own PR. **Before any branch rule requires reviews, move the tracker to a GitHub App**
  (`TRACKER_APP_CLIENT_ID`, key in `source-tracking`) and turn the setting off again. A GitHub App also
  works without the organization setting.
- **Branch rules:** `main` in alarm-aurora, fedora-aurora, nixos-aurora, aurora-distributions,
  aurora-installer and aura blocks force pushes and deletion. No required reviews or checks.
- **Automatic merging:** aura and Mesa `auto`, kernel `auto-same-version` in `tracking.json`;
  `AUTO_MERGE_SOURCES` stays off for about a week of clean tracker PRs, then is turned on.
- **NixOS:** new images follow `channel-testing` with a lock pinned to the image commit, `aurora-update`
  takes the newest signed update in one command, and every rebuild refreshes the ESP Stage 2 exactly as
  `update-aura` (`update-m1n1` on older installs) does on ALARM and Fedora. There are no unattended upgrades on any distribution.

Still open:

1. **Stable channel for users.** Images keep following testing until one snapshot has been promoted and
   images are built with `channel=stable`.
2. **More promotion reviewers.** Add a second reviewer to `stable-promotion` when the team grows.
3. **Separate stable keys.** Optional. dnf and Nix can trust a stable-only key per channel; pacman cannot
   scope trust by repository.

## Gaps not closed here

- ALARM recipes for aura, the kernel, Mesa, U-Boot and others use `git+…#commit=` sources with
  `sha256sums=('SKIP')`, pinned by commit ID (SHA-1) rather than by the archive SHA-256 in
  `sources.json`. Moving them to verified archives touches the kernel and Mesa recipes and is left to the
  kernel and Mesa owners.
- Fedora images build from the live testing feed, not from an immutable snapshot.
- The Fedora repository key and `.repo` file are owned by no package (see rotation).
