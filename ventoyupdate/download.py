"""Resumable HTTP downloads with checksum verification."""

from __future__ import annotations

import os
import threading
import urllib.error
from pathlib import Path

from .util import Cancelled, file_hash, human_size, open_url

CHUNK = 1024 * 1024


def download(url: str, dest: Path, progress=None, cancel: threading.Event | None = None) -> Path:
    """Download url to dest, resuming a previous dest.part if the server supports ranges."""
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={have}-"} if have else {}
    try:
        resp = open_url(url, headers=headers, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code == 416 and have:          # .part is already complete (or stale) - start over
            part.unlink()
            return download(url, dest, progress, cancel)
        raise
    with resp:
        if have and resp.status != 206:     # server ignored the range request
            have = 0
        length = resp.headers.get("Content-Length")
        total = (int(length) + have) if length and length.isdigit() else None
        ctype = resp.headers.get("Content-Type", "")
        if ctype.startswith("text/html"):
            raise RuntimeError(f"Server returned a web page instead of a file ({url})")
        done = have
        with open(part, "ab" if have else "wb") as f:
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    if total is not None and done != total:
        raise RuntimeError(f"Download incomplete: {human_size(done)} of {human_size(total)}")
    os.replace(part, dest)
    return dest


def verify(path: Path, expected: tuple[str, str] | None, progress=None, cancel=None) -> bool | None:
    """True/False for match/mismatch, None if there is nothing to verify against."""
    if not expected:
        return None
    algo, digest = expected
    return file_hash(path, algo, progress, cancel) == digest.lower()


def download_verified(url: str, dest: Path, expected: tuple[str, str] | None, *, log=print,
                      progress=None, cancel=None) -> Path:
    """Download (or reuse a cached copy) and verify. Deletes the file and raises on mismatch."""
    if dest.exists():
        log(f"Checking cached {dest.name}")
        if verify(dest, expected, progress, cancel):
            return dest
        dest.unlink()
    log(f"Downloading {url}")
    download(url, dest, progress, cancel)
    if expected:
        log(f"Verifying {expected[0].upper()} of {dest.name}")
        if not verify(dest, expected, progress, cancel):
            dest.unlink(missing_ok=True)
            raise RuntimeError(f"Checksum mismatch for {dest.name} - the download was deleted.")
    else:
        log(f"WARNING: upstream publishes no checksum for {dest.name}; it could not be verified.")
    return dest
