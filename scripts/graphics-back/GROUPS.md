# Restoring game and audio packages

Run add-groups.py with the package inventory directory, an already generated back.sh and an empty output path that does not yet exist. The original driver script must be the reviewed version for this release. The resulting back.sh adds two arguments. Keep the original driver assets next to the generated assets on the same release. Publish only after checking each recovered archive against its existing distribution signature and testing both operations on the intended systems.

Each input directory (alarm, debian, ubuntu, fedora) contains a tab-separated packages.tsv with package, old, new, previous and oldSHA256 columns. The previous column points to a file in previous/. Arch also requires its detached signature there. Debian and Ubuntu include the signed InRelease and compressed arm64 and all indexes under public/. These are historical receipts for the fixed archives. They are never used as live package sources.

The commands take one group, games or speakers. The handler restores only installed packages at the listed update version. It leaves missing packages, earlier releases already at the known baseline and the graphics driver alone. Unexpected installed versions stop the request. A package manager may offer the update again. This adds no version lock. On NixOS the existing previous-generation procedure still applies.

Before use, close applications using the affected packages. Recovery requires Python 3.11 or later and the normal distribution signing keys. If the group is incomplete or the transaction is unsafe, review the error before trying again. Keep a copy of the current system state. Package managers cannot undo changes to user data or guarantee recovery from power loss during package configuration.

Run the unit checks with python3 tests/test_recover.py. For distribution checks, install the exact candidate group in a disposable root, record the package inventory, and run both modes separately. Compare all package versions, repeat each mode, and confirm that a changed archive or unrelated transaction fails before installation.
