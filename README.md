# Aurora distributions

Distribution catalogs and download metadata for the native Aurora installer. Aurora Fedora Remix, Aurora Alarm, Aurora based on Debian testing and Aurora NixOS each have KDE Plasma, GNOME and minimal profiles, and Omarchy has a Hyprland profile. Hardware revisions and package sources live in their individual repositories; this repository authenticates and publishes their delivery metadata.

Catalogs use an independent Ed25519 key. Only its raw public key is committed under `keys/`; signing uses a protected secret outside the source tree. Catalogs are schema 5: every enabled model is bound to an explicit installation profile, payload and metadata digest, and names no engine, because the installer runs only its built-in native engine. Large payloads use independently pinned parts and retain a whole-file digest.

Development builds and device qualification are separate. `site/installer/profile-builds.json` records assembly evidence, including incomplete profiles. Private device calibration and Neo policy inputs are never uploaded here.

The installer is published as prereleases on [aurora-installer releases](https://github.com/aurora-silicon/aurora-installer/releases) (0.2.0 Beta 1 is the current one); it offers Omarchy and the twelve distribution profiles. Which Macs are covered is on the [Hardware Validation Board](https://github.com/aurora-silicon/hardware-validation). [Release procedures](docs/RELEASING.md) cover signed delivery and publication; [validation evidence](docs/VALIDATION.md) records tested behavior and remaining hardware qualification.

[How updates reach installed Macs](docs/updates.md) describes the update channels, the automated pipeline from source branches to signed feeds, its threat model and the key procedures. `feeds-health.yml` checks every live feed and catalog every 30 minutes.

[Flicker-free boot](docs/flicker-free-boot.md) describes how the boot keeps one picture on screen from power-on to the desktop, stage by stage, the branding each distribution configures, and how to verify a machine.

[Using the whole disk](docs/whole-disk.md) explains how to remove macOS so Aurora gets its space: what is kept, what changes, the owner it needs and how to get macOS back.

## Installer channels

The installer's Release channel menu offers Stable, Beta, Nightly and Edge. Nightly (`testing`) carries development and prerelease deliveries. Beta (`rc`) carries tagged betas: an exact Testing delivery set published unchanged with `promote-rc.yml`. Edge carries only signed, qualified releases from both Linux and Mesa `aurora-edge` branches. A new install defaults to Beta when the profile's Beta catalog covers the Mac, otherwise to Edge when the profile's Edge catalog admits and proves the Mac (`edgeQualification.devices`), and to Nightly otherwise; an existing installation keeps its recorded channel, and an explicit pick always wins. Existing Testing packages are never promoted or relabelled as Edge. [Channel identity and migration](docs/channels.md) describes the separate endpoints, rollback floors and qualification contract.

These are installer channels: they choose the image a Mac is installed from. Beta and Nightly installs both take package updates from their distribution's Testing feed; an Edge install follows that distribution's Edge feed ([How updates reach installed Macs](docs/updates.md)).
