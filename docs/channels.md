# Installer channel identity

The installer offers Stable, Beta (`rc`), Nightly (`testing`) and Edge, in that menu order. Edge carries qualified releases built from Linux and Mesa `aurora-edge` sources; Testing carries development/prerelease deliveries. Which channel an install uses (installer#176):

- **A new install defaults to Beta** when the selected profile's verified Beta (`rc`) catalog admits the Mac (installers built with aurora-installer#693 and later; Beta outranks Edge). Otherwise:
- **A new install defaults to Edge** when the selected profile's Edge catalog admits the Mac and `edgeQualification.devices` proves that model (a per-device evidence digest, see [Edge trains](edge-train.md)). Otherwise it defaults to Nightly (Testing).
- **An existing install keeps its recorded channel**, or Testing when none is recorded.
- **An explicit pick always wins**, in either direction.

The release descriptors' `default_channel` stays Testing (`channel_policy.descriptor` refuses Edge there): the installer chooses Edge per Mac and profile from the signed Edge catalog, never from the descriptor. Source-branch promotion alone does not make a payload eligible.

| ID | Catalog endpoint | Initial state |
| --- | --- | --- |
| `testing` | `channels/testing/catalog.signed.json` | Existing authenticated development deliveries |
| `edge` | `channels/edge-alpha/catalog.signed.json` | Signed empty catalog, or unavailable before migration |
| `stable` | `channels/stable/catalog.signed.json` | Existing authenticated state |
| `rc` | `channels/rc/catalog.signed.json` | Existing authenticated state |

## Beta (`rc`)

The installer shows `rc` as **Beta**. Beta carries tagged betas: an exact Testing delivery set that main has already adopted, published with `promote-rc.yml` (`label`, `qa-receipt`, optional `testing-revision`, `installer-release-tag`, `allow-older` and `profiles`). `profiles` publishes only the named ones; the rest of Beta stays as served and keeps its record. A Testing set older than main's current Testing needs `allow-older`, which the record keeps; one older than the set the served Beta came from is always refused. The `sign` job runs in `catalog-signing` with no write token; it authenticates every profile's signed schema 5 Testing catalog at the selected main revision, requires the complete public model cohort, and signs a copy whose only differences are `channel: rc`, a sequence above the served Beta floor, `issuedAt` and, when a tag is given, the installer link. The `adopt` job holds no key: it authenticates the signed Beta catalogs against `keys/catalog.ed25519.pub`, compares them with the same Testing set, is bound to the dispatch's own label, revision (default the dispatch commit), tag and `allow-older`, not to values read from the artifact, refuses a sequence at or below the served floor (the higher of the Fedora GNOME profile copy and the root fallback) and any change outside the `rc` paths, commits and publishes Pages. `site/installer/rc-promotion.json` records the label, source revision and per-profile digests. Beta is never fed into Edge: the script writes only `channels/rc`, and Edge keeps its own qualified train path. `native-only-catalogs.yml` carries a published Beta over byte for byte and refuses an inconsistent one (a raw catalog without or unlike its envelope, a promotion record naming a missing catalog, or a root fallback unlike Fedora GNOME's) instead of re-signing it empty.

The installer displays the friendly name **Edge**. The URL namespace is deliberately different from the old `channels/edge` endpoint. Already released installers defaulted to that old endpoint and ignore additive catalog fields; placing a new Edge payload there would silently opt them in. The old URL remains a development/Testing compatibility alias and must never carry the new Edge track.

## Taking a profile off Edge

`withdraw-edge.yml` (input `profile`) replaces that profile's Edge catalog with a signed empty one, and the root Edge fallback too when it serves the same profile. Installers then offer the profile's other channels. It refuses a profile that is already empty and any profile while an Edge train is adopted; trains use their `withdrawn` list. The withdrawn catalog and its evidence stay in the Git history, and the payload release is not deleted.

## Holding Macs back

`withhold-models.yml` (input `models`, for example `apple,j414s apple,j416s`) stops offering the served Beta and Testing images to those Macs, in every profile or only in those named in `profiles`. It re-signs every catalog that enables one of them with those rows `disabled`; nothing else changes but the sequence and date. The installer then says the Mac isn't supported yet, before it changes the disk. Stable and Edge are left alone. A hold that would leave no Mac in a catalog is refused, unless `whole_image` is set and `profiles` names the image: that takes a broken image off for everybody.

Adopting a delivery set signed after the hold enables the Macs again. For a hold that has to outlast new images, list the Mac in `keys/held-models.json`: the site is then not published while any Beta or Testing image is offered to it. Adopt, publish the Beta, then run `withhold-models.yml` again; the public site changes only after that last step. Once a profile's images fix the reason, add the profile to `fixed_profiles`; when all do, remove the entry. A set signed before the hold is refused as older, and Beta can't be published from a held Testing catalog; name the profiles that are free in `profiles`.

If the served image turns out to be fine on a Mac, take the Mac off `keys/held-models.json` first (or add the profile to `fixed_profiles`), then run the workflow with `offer` set and the [affected channel receipts](RELEASING.md#offering-held-images-again). It enables exactly those rows again and refuses any Mac the list still holds back.

## Going back to earlier images

`restore-images.yml` (inputs `revision` and `profiles`) offers the images again that main served at that commit, for new images that have to go. It re-signs the Beta and Testing catalogs of the named profiles exactly as they were, Macs held back then included, with a new sequence so that installers accept them. Take the last commit on main before the new images were adopted. Supply the [reviewed first-start receipts](RELEASING.md#restoring-an-earlier-delivery) for the earlier images in `testing_qa` and `rc_qa` for the affected channels. A changed Beta offer to the Neo needs both Neo halves in `rc_qa`. Pre-first-start public images listed in `keys/legacy-rollback-images.json` can be restored without a `first_start` receipt for their recorded digests and models, while signature, sequence and `keys/held-models.json` checks remain enforced. With main's current commit it only signs the served catalogs again, which makes a safe rehearsal without receipts. If a Mac has been added to `keys/held-models.json` since, the site isn't published until `withhold-models.yml` has run for it. To stop a broken image faster, or when there is nothing to go back to, hold it with `whole_image`. Neither changes systems that are already installed.

## Signed catalogs and qualification

New catalogs carry a signed top-level `channel` field. A signed empty Edge catalog needs no invented qualification. A nonempty Edge catalog must be native schema 5 and carry `channel: edge` plus `edgeQualification` with:

- `schemaVersion: 1`, `releaseKind: alpha`, `status: passed`, and a positive `imageRunID`.
- `payloadDigest`, binding every model's actual payload digest.
- `evidenceDigest`, the SHA-256 digest of the **exact detached bytes** of `edge-qualification.json`.
- `linux` and `mesa` source records containing `repository`, `branch`, `revision` and `tree`. Repositories are `aurora-silicon/linux` and `aurora-silicon/mesa`, branches are both `aurora-edge`, and revisions/trees are full lowercase Git object IDs. `tree` means the actual Git tree object, not an informal name for a tested commit.

The detached report contains those qualification fields **without** `evidenceDigest`, avoiding self-reference. The payload receipt must independently name `release_channel: edge`, `release_kind: alpha`, the matching `packaged_sources` records and the actual payload size/hash. These records describe the packaged sources, not merely the current branch heads. The existing hosted provenance verification must authenticate the report, receipt and catalog before adoption. The adopter also independently resolves each source revision's Git tree and checks its `aurora-edge` ancestry.

Edge uses a new immutable `payload-<profile>-<image-run>-edge-alpha.<number>` release. Its payload, metadata and parts must belong to that new release. Existing Testing tags, existing Testing payload digests, metadata-only model refreshes, missing/pending qualification, mismatched packaged sources and wrong branches/trees are rejected. Ordinary `publish-channels os-promote --to edge` and `app-publish --to edge` are forbidden. A typed catalog for another channel cannot be copied into a different channel by the ordinary publisher.

The explicit future `adopt-delivery.py --channel edge` path accepts only an already signed, qualified Edge delivery; it cannot construct qualification or promote a Testing set. No workflow is dispatched as part of this support change.

## Edge trains: every profile at once

Edge is offered to the Macs whose chip family the adopted train's rows qualify, one named machine per family (the target is every M1, M2 and M3 Mac and the MacBook Neo). It ships as one **Edge train**: one aurora-edge pair, all ten profiles, one atomic adoption (`adopt-edge-set.py`). `edge/cohort.json` names the Macs, their chip families and hardware gates; `edge/train.json` pins one release. Staging (`stage-edge-train.yml`), signing (`build-payload.yml` with `edge-train-revision`) and adoption refuse a partial set, another train's deliveries, a sequence at or below the profile's served Edge sequence, and a train that would remove a Mac Edge serves. Once a train is adopted, `site/installer/edge-train.json` records it, every served Edge catalog must match it, and the single-profile `adopt-delivery.py --channel edge` path is closed. Each distribution's Edge package feed deploys only what the adopted train names. See [Edge trains](edge-train.md) for the cohort, the per-distribution update models, the qualification row spec and the release plan.

## Development migration and rollback

Legacy unchannelled catalogs are not general-purpose channel catalogs. Testing accepts authenticated legacy development lineage: signed image-build evidence and the immutable approved distribution/profile delivery. The adopter verifies hosted provenance and the original main-branch image workflow. The installer checks the signed profile, image-build evidence ID and canonical development payload URL. Arbitrary unchannelled signed catalogs do not gain Testing eligibility.

Four-channel schema-3 release descriptors default to Testing. Legacy three-channel descriptors are interpreted as development descriptors: their old default Edge becomes Testing, while new Edge remains unavailable. New bundles contain explicit four-channel descriptors. Old clients keep their own bundled legacy descriptor and continue to read the development compatibility URL; the new Edge namespace stays separate.

Testing preserves the highest accepted sequence from both its own state and the old native development-edge state. Equal-sequence/different-digest reuse still fails. Edge uses a separate `edge-alpha-v1` rollback-state namespace and never inherits the old development floor. Adding signed channel identity changes the catalog digest, so migration advances the sequence before signing. No floor is deleted or reset.

`prepare-native-only-profiles.py` (`native-only-catalogs.yml`) keeps the existing payload URLs/digests, validates every prepared Testing profile against the required tracked `qa-receipt` (seven chip families plus complete `first_start` evidence), emits signed Testing catalogs and a separately signed empty Edge catalog until qualified Edge input exists. When preparing a Stable baseline it also requires `stable-qa` (including both MacBook Neo halves whenever Stable enables `apple,j700`). Once a qualified Edge catalog exists, a Testing release preparation preserves its exact catalog/signature/report, sequence and installer compatibility; it cannot rewrite that channel. Legacy development aliases continue to reference Testing. Pruning retains objects reachable through those old-client aliases.

The 65-model **Testing** cohort uses one atomic adoption of the nine currently published core profile variants. The Testing root and legacy alias retain the previously published root profile. The distribution and catalog owners coordinate production signing, adoption and installer publication.
