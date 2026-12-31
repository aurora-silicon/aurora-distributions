# Go back to the previous graphics driver

One script for Fedora 45, Arch, Omarchy, Debian and Ubuntu, for somebody whose
desktop stays black after a graphics update and who sits at a text console:

    curl -fL https://aurorasilicon.org/back | sudo bash

- `back.sh.in`: the script, without package names and checksums.
- `gen.py`: collects the previous packages under plain names and fills them in,
  with the new driver's version for each system, which the script then blocks.
  The result is a folder with `back.sh` and the packages, for one release.
- `tests/all.sh STAGE NEWER LOGS`: runs the finished script in arm64 containers.
  `NEWER` holds newer builds from CI to go back from.

The old packages are the public ones, unchanged. For another graphics update,
change the constants and the version pattern in `gen.py`.
