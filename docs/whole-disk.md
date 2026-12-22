# Using the whole disk (removing macOS)

**Keep macOS installed.** Aurora has disabled Remove macOS and Single Boot while [installer issue #423](https://github.com/aurora-silicon/aurora-installer/issues/423) is open. This applies to existing installations and to new installs. Install Aurora alongside macOS. Do not use an older installer or delete the macOS container manually to reclaim space.

## Why removal is disabled

On affected Macs, choosing Options after deleting macOS can lead to “Your Mac has no volumes to recover.” The only choice may be Erase Mac. Without access to Utilities and Terminal in the Recovery paired with Aurora, you may be unable to authorize future startup security changes. Linux can still start on a machine in this state.

[Hardware tests and the maintainer’s update](https://github.com/aurora-silicon/aurora-installer/issues/423#issuecomment-7940678586) describe the failure even with the Aurora startup container left in place. Having a finalized recovery account, an APFS volume owner and the expected Preboot files did not prevent the lockout. Keeping the Recovery partitions alone cannot guarantee access.

The installer looks for a FileVault recovery record on the **Data volume of Aurora’s startup container**. A recovery key for your original macOS installation or an unlock method for your Linux disk cannot confirm that record. Aurora has no supported way to enroll and verify it there yet. The [installer design](https://github.com/aurora-silicon/aurora-installer/blob/main/macOS/docs/whole-disk.md) describes the checks and remaining hardware tests.

## If you already removed macOS

If Aurora still starts, preserve any accessible data on independent storage before attempting repairs. If you see only Erase Mac, stop. Ask for help on [the recovery issue](https://github.com/aurora-silicon/aurora-installer/issues/423) with the Mac model, installer version and exact message. Keep passwords, recovery keys, device identifiers and unreviewed logs private.

## Getting macOS back

A firmware restore in DFU mode erases the Mac, including Aurora. It requires another computer. Apple explains the difference between a revive and a restore in [How to revive or restore Mac firmware](https://support.apple.com/en-us/108900). A revive does not reinstall a deleted macOS volume. [Activation Lock](https://support.apple.com/en-us/102541) can still require your Apple Account after an erase.
