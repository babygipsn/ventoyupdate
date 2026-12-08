"""Scan a Ventoy stick for images and check each one for updates."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum

from .providers import LocalImage, Provider, Release, identify

IMAGE_EXTS = {".iso", ".img", ".wim", ".vhd", ".vhdx", ".vtoy"}
SKIP_DIRS = {"ventoy", "system volume information", "$recycle.bin", "efi"}


class Status(str, Enum):
    UPDATE = "Update available"
    CURRENT = "Up to date"
    EDITION = "Edition not found upstream"
    UNVERSIONED = "No version in file name"
    MANUAL = "Manual download only"
    UNKNOWN = "Not recognised"
    ERROR = "Check failed"


@dataclass
class CheckResult:
    image: LocalImage
    status: Status
    latest: Release | None = None            # newest release of the same edition
    latest_series: Release | None = None     # newest release of the same edition and major release
    alternatives: list[Release] = field(default_factory=list)   # newest release of every edition
    message: str = ""

    @property
    def product(self) -> str:
        return self.image.provider.name if self.image.provider else ""

    def target(self, allow_major: bool) -> Release | None:
        """The release this image would be updated to, or None if it is already current."""
        if self.status not in (Status.UPDATE, Status.CURRENT):
            return None
        rel = self.latest if allow_major else self.latest_series
        return rel if rel is not None and rel.key > self.image.key else None

    def describe(self, allow_major: bool) -> str:
        if self.status not in (Status.UPDATE, Status.CURRENT):
            return self.status.value
        if self.target(allow_major):
            return "Major upgrade" if allow_major and self.latest_series is not self.latest else "Update available"
        if self.latest is not None and self.latest.key > self.image.key:
            return f"Up to date (new major: {self.latest.version})"
        return Status.CURRENT.value


def scan_images(root: str, providers: list[Provider]) -> list[LocalImage]:
    images: list[LocalImage] = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        if ".ventoyignore" in filenames and rel_dir != ".":
            dirnames[:] = []
            continue
        dirnames[:] = sorted(d for d in dirnames
                             if not (rel_dir == "." and d.lower() in SKIP_DIRS) and not d.startswith("."))
        for fn in sorted(filenames, key=str.lower):
            if os.path.splitext(fn)[1].lower() not in IMAGE_EXTS:
                continue
            full = os.path.join(dirpath, fn)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            rel = os.path.relpath(full, root).replace("\\", "/")
            images.append(describe_image(full, rel, size, providers))
    return images


def describe_image(full: str, rel: str, size: int, providers: list[Provider]) -> LocalImage:
    fn = os.path.basename(full)
    img = LocalImage(path=full, relpath=rel, size=size, filename=fn)
    img.provider = identify(fn, providers)
    if img.provider:
        parsed = img.provider.parse(fn)
        if parsed:
            img.version, img.rev, img.signature, img.groups = parsed
    return img


def newest_per_edition(releases: list[Release]) -> list[Release]:
    best: dict[frozenset, Release] = {}
    for r in releases:
        cur = best.get(r.signature)
        if cur is None or r.key > cur.key:
            best[r.signature] = r
    return sorted(best.values(), key=lambda r: r.filename.lower())


def check_image(img: LocalImage) -> CheckResult:
    p = img.provider
    if p is None:
        return CheckResult(img, Status.UNKNOWN)
    if p.manual:
        return CheckResult(img, Status.MANUAL, message=p.homepage)
    try:
        cands = p.candidates(img)
    except Exception as e:  # noqa: BLE001
        return CheckResult(img, Status.ERROR, message=f"{type(e).__name__}: {e}")
    alts = newest_per_edition(cands)
    if not img.version:
        return CheckResult(img, Status.UNVERSIONED, alternatives=alts,
                           message="Pick a replacement edition to update it anyway.")
    same = [r for r in cands if r.signature == img.signature and p.accept(img, r)]
    if not same:
        return CheckResult(img, Status.EDITION, alternatives=alts,
                           message="This edition is not published upstream any more; you can pick another edition.")
    best = max(same, key=lambda r: r.key)
    in_series = [r for r in same if p.same_series(img.version, r.version)]
    best_series = max(in_series, key=lambda r: r.key) if in_series else None
    status = Status.UPDATE if best.key > img.key else Status.CURRENT
    return CheckResult(img, status, latest=best, latest_series=best_series, alternatives=alts)


def check_images(images: list[LocalImage], workers: int = 8, on_result=None) -> list[CheckResult]:
    results: list[CheckResult | None] = [None] * len(images)

    def run(i: int):
        r = check_image(images[i])
        results[i] = r
        if on_result:
            on_result(r)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(run, range(len(images))))
    return [r for r in results if r is not None]
