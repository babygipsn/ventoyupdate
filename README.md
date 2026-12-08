# Ventoy Updater

Finds Ventoy USB sticks, checks whether Ventoy itself and the ISO images on the stick have newer
releases, lets you tick what to update, and updates it.

Windows only, Python 3.10+, no third-party packages.

## Run

Double-click `VentoyUpdater.pyw`, or:

```
python -m ventoyupdate                       # GUI
python -m ventoyupdate check                 # print what is outdated
python -m ventoyupdate update --all --ventoy # update everything (asks before starting)
python -m ventoyupdate update --iso debian-13.1.0-amd64-netinst.iso --keep-old
```

`check`/`update` accept `--drive G` (if several sticks are plugged in) and `--major`.

## How it works

**Finding sticks.** Any disk whose 2nd partition is the 32 MB `VTOYEFI` volume is a Ventoy stick.
The installed version is read from `VTOYEFI/grub/grub.cfg` (`set VENTOY_VERSION=...`), through the
volume path when Windows exposes it, otherwise from the raw disk with a small built-in FAT reader
(needs admin). Secure Boot support is detected from `EFI/BOOT/grubx64_real.efi`.

**Updating Ventoy.** Downloads the official `ventoy-X.Y.Z-windows.zip` from GitHub, verifies its
SHA-256, and runs `Ventoy2Disk.exe VTOYCLI /U /PhyDrive:N` (plus `/NOSB` if the stick has Secure
Boot off) with a UAC prompt. This is Ventoy's own non-destructive *update*: only the boot partition
is rewritten, your images stay. The disk number is re-checked (serial + size) right before running.

**Updating images.** Each file name is matched against a provider, which reads the vendor's
download index and picks the newest release *of the same edition* (desktop stays desktop, KDE stays
KDE, amd64 stays amd64). The new image is:

1. downloaded to `%LOCALAPPDATA%\ventoyupdate\downloads` (interrupted downloads resume when the server allows it),
2. verified against the vendor's published checksum (SHA-256; MD5 for SourceForge projects) - a mismatch aborts and the stick is untouched,
3. copied to the stick under a temporary name, then renamed,
4. only then is the old image deleted (option), and references in `ventoy/ventoy.json` are
   rewritten to the new file name (option; a `ventoy.json.bak` is kept).

If the stick is too full for old + new side by side, the old image is deleted after the new one is
verified on the PC but before copying.

**Major upgrades** (Debian 12 → 13, Ubuntu 24.04 → 26.04, Proxmox 8 → 9) are off by default: you
get the newest point release of your series and the status column shows when a new major exists.
Tick *Allow major upgrades* to get the newest. Ubuntu LTS images are only ever moved to newer LTS
releases. Arch, Kali and openSUSE Tumbleweed are rolling and always go to the latest.

**Picking another edition.** If the exact edition is not published any more (e.g. renamed), or the
file name has no version, double-click the row (or right-click) to pick a replacement.

## Supported

Ubuntu (+ Kubuntu, Xubuntu, Lubuntu, Budgie, MATE, Studio, Kylin, Unity, Edubuntu, Cinnamon),
Debian (netinst, DVD, live), Fedora (all editions/spins), Arch Linux, Linux Mint, LMDE, Kali,
Proxmox VE / Backup Server / Mail Gateway / Datacenter Manager, Zorin OS, Alpine, Tails,
Rocky Linux, AlmaLinux, openSUSE Tumbleweed, SystemRescue, Clonezilla, GParted Live, MX Linux, MiniOS.

Recognised but **manual only** (no stable direct download): Windows, macOS installers, Hiren's BootCD PE.
The right-click menu opens their download page.

## Adding your own sources

Create `%LOCALAPPDATA%\ventoyupdate\providers.json`. `pattern` must match the whole file name and
contain a `(?P<version>...)` group. Entries here take priority over the built-in ones.

```json
[
  {"type": "dir", "name": "Example OS", "pattern": "exampleos-(?P<version>\\d+\\.\\d+)-amd64\\.iso",
   "url": "https://mirror.example.org/exampleos/", "subdirs": "\\d+\\.\\d+", "sums": "SHA256SUMS"},
  {"type": "github", "name": "Some Tool", "pattern": "sometool-(?P<version>[\\d.]+)\\.iso", "repo": "owner/repo"},
  {"type": "sourceforge", "name": "Other", "pattern": "other-(?P<version>[\\d.]+)\\.iso", "project": "other", "path": "/stable"}
]
```

`sums` is the checksum file in the same directory, or `"{file}.sha256"` for one checksum file per image.

## Tests

```
python -m unittest discover -s tests -t .
```

The tests run offline: FAT reader against a synthetic VTOYEFI image, file-name recognition, and the
full download → verify → copy → ventoy.json flow against a local HTTP server and a temp folder.
