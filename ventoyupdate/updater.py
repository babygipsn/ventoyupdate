"""Replace an image on the stick with a newer release."""

from __future__ import annotations

import os
import re
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path

from .download import download_verified
from .providers import LocalImage, Release
from .util import Cancelled, download_dir, human_size

SPACE_MARGIN = 32 * 1024 * 1024
COPY_CHUNK = 4 * 1024 * 1024


@dataclass
class UpdateOptions:
    delete_old: bool = True          # remove the old image once the new one is on the stick
    fix_ventoy_json: bool = True     # point ventoy.json entries at the new file name
    keep_downloads: bool = False     # keep the verified download in the local cache


def copy_file(src: Path, dst: Path, progress=None, cancel: threading.Event | None = None) -> None:
    """Copy via a temp name so an interrupted copy never leaves a truncated image behind."""
    tmp = dst.with_name(dst.name + ".vtupd.part")
    total = src.stat().st_size
    done = 0
    try:
        with open(src, "rb") as fi, open(tmp, "wb") as fo:
            while chunk := fi.read(COPY_CHUNK):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                fo.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
            fo.flush()
            os.fsync(fo.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def update_ventoy_json(root: str, old_rel: str, new_rel: str) -> int:
    """Rewrite references to /old_rel in ventoy/ventoy.json. Returns the number of replacements."""
    path = Path(root) / "ventoy" / "ventoy.json"
    if not path.exists():
        return 0
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    old = "/" + old_rel.lstrip("/")
    new = "/" + new_rel.lstrip("/")
    pattern = re.compile(r'"' + re.escape(old) + r'"', re.I)
    text2, n = pattern.subn(lambda _: '"' + new + '"', text)
    if n:
        shutil.copy2(path, path.with_name("ventoy.json.bak"))
        data = text2.encode("utf-8")
        path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + data)
    return n


def update_image(root: str, img: LocalImage, rel: Release, opts: UpdateOptions, *, log=print,
                 progress=None, cancel=None) -> str:
    """Download, verify and install `rel` next to `img`. Returns the new path on the stick."""
    log(f"--- {img.relpath} -> {rel.filename}")
    expected = rel.expected_hash()
    cached = download_verified(rel.url, download_dir() / rel.filename, expected,
                               log=log, progress=progress, cancel=cancel)
    new_size = cached.stat().st_size

    old_path = Path(img.path)
    target = old_path.with_name(rel.filename)
    same_name = os.path.normcase(str(target)) == os.path.normcase(str(old_path))

    # The copy goes to a temp file first, so the space must be free *before* copying.
    free = shutil.disk_usage(root).free
    need = new_size + SPACE_MARGIN
    if free < need:
        removable = []                                  # files that would be replaced anyway
        if target.exists():
            removable.append(target)                    # same name, or a stray file with the new name
        if opts.delete_old and not same_name and old_path.exists():
            removable.append(old_path)
        if free + sum(p.stat().st_size for p in removable) < need:
            raise RuntimeError(f"Not enough space on the stick: need {human_size(new_size)}, "
                               f"free {human_size(free)}")
        for p in removable:
            log(f"Not enough free space ({human_size(free)}); deleting {p.name} before copying "
                f"(the new image is already downloaded and verified)")
            p.unlink()

    log(f"Copying to stick: {target}")
    copy_file(cached, target, progress=progress, cancel=cancel)

    new_rel = os.path.relpath(target, root).replace("\\", "/")
    if opts.delete_old and not same_name and old_path.exists():
        old_path.unlink()
        log(f"Removed old image {img.relpath}")
    if opts.fix_ventoy_json and opts.delete_old and not same_name:
        n = update_ventoy_json(root, img.relpath, new_rel)
        if n:
            log(f"Updated {n} reference(s) in ventoy/ventoy.json (backup: ventoy.json.bak)")
    if not opts.keep_downloads:
        cached.unlink(missing_ok=True)
    log(f"Done: {new_rel}")
    return str(target)
