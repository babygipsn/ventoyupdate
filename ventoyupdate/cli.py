"""Command line interface: `check` and `update` without the GUI."""

from __future__ import annotations

import argparse
import sys

from .drives import VentoyDrive, find_ventoy_drives
from .isos import Status, check_images, scan_images
from .providers import all_providers
from .updater import UpdateOptions, update_image
from .util import display_version, human_size
from .ventoy import latest_ventoy, update_ventoy


def _pick_drive(letter: str | None) -> VentoyDrive:
    drives = find_ventoy_drives()
    if not drives:
        sys.exit("No Ventoy stick found.")
    if letter:
        letter = letter.rstrip(":\\").upper()
        for d in drives:
            if d.data_letter == letter:
                return d
        sys.exit(f"No Ventoy stick with drive letter {letter}:")
    if len(drives) > 1:
        sys.exit("Several Ventoy sticks found, pick one with --drive: " + ", ".join(f"{d.data_letter}:" for d in drives))
    return drives[0]


def _progress(label):
    state = {"last": -1}

    def cb(done, total):
        if not total:
            return
        pct = int(done * 100 / total)
        if pct != state["last"]:
            state["last"] = pct
            print(f"\r  {label}: {pct:3d}%  ({human_size(done)} / {human_size(total)})   ", end="", flush=True)
            if done >= total:
                print()
    return cb


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ventoyupdate", description="Check and update Ventoy sticks and their images.")
    sub = ap.add_subparsers(dest="cmd")
    for name in ("check", "update"):
        p = sub.add_parser(name)
        p.add_argument("--drive", help="drive letter of the Ventoy data partition, e.g. G")
        p.add_argument("--major", action="store_true", help="allow major-version upgrades")
    up = sub.choices["update"]
    up.add_argument("--all", action="store_true", help="update every image that has an update")
    up.add_argument("--iso", action="append", default=[], metavar="FILE", help="update this image (repeatable)")
    up.add_argument("--ventoy", action="store_true", help="also update the Ventoy bootloader")
    up.add_argument("--keep-old", action="store_true", help="keep the old image files")
    up.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 0

    drive = _pick_drive(args.drive)
    print(drive.describe())
    for n in drive.notes:
        print("  note:", n)
    try:
        vrel = latest_ventoy()
        mark = "UPDATE" if vrel.newer_than(drive.version) else "ok"
        print(f"Ventoy: installed {drive.version or '?'}, latest {vrel.version}  [{mark}]")
    except Exception as e:  # noqa: BLE001
        vrel = None
        print(f"Ventoy: could not check latest release ({e})")
    if not drive.root:
        sys.exit("Data partition has no drive letter.")

    providers, errors = all_providers()
    for e in errors:
        print("providers.json:", e)
    results = check_images(scan_images(drive.root, providers))
    print()
    for r in results:
        tgt = r.target(args.major)
        ver = display_version(r.image.version, r.image.rev) if r.image.version else "-"
        print(f"  {r.image.relpath:50} {ver:14} {r.describe(args.major):32} {tgt.filename if tgt else ''}")
        if r.status in (Status.ERROR, Status.MANUAL) and r.message:
            print(f"  {'':50} {r.message}")

    if args.cmd == "check":
        return 0

    wanted = {w.lower() for w in args.iso}
    jobs = [(r.image, r.target(args.major)) for r in results
            if r.target(args.major) and (args.all or r.image.filename.lower() in wanted or r.image.relpath.lower() in wanted)]
    do_ventoy = args.ventoy and vrel is not None and vrel.newer_than(drive.version)
    if not jobs and not do_ventoy:
        print("\nNothing to update.")
        return 0
    print("\nWill update:")
    for img, rel in jobs:
        print(f"  {img.relpath} -> {rel.filename}")
    if do_ventoy:
        print(f"  Ventoy {drive.version} -> {vrel.version} on disk {drive.disk_number}")
    if not args.yes and input("Continue? [y/N] ").strip().lower() != "y":
        return 1
    opts = UpdateOptions(delete_old=not args.keep_old)
    failed = 0
    for img, rel in jobs:
        try:
            update_image(drive.root, img, rel, opts, progress=_progress(rel.filename))
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAILED {img.relpath}: {e}")
    if do_ventoy:
        try:
            update_ventoy(drive, vrel, progress=_progress("Ventoy"))
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAILED Ventoy: {e}")
    return 1 if failed else 0
