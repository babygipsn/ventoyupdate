"""Shared helpers: HTTP, version comparison, paths, formatting."""

from __future__ import annotations

import hashlib
import html
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__

USER_AGENT = f"ventoyupdate/{__version__} (+https://www.ventoy.net)"
HTTP_TIMEOUT = 30


class Cancelled(Exception):
    """Raised when the user cancels a running operation."""


def app_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.local/share")
    p = Path(base) / "ventoyupdate"
    p.mkdir(parents=True, exist_ok=True)
    return p


def download_dir() -> Path:
    p = app_dir() / "downloads"
    p.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------- HTTP

_cache: dict[str, str] = {}
_cache_lock = threading.Lock()


def open_url(url: str, headers: dict | None = None, timeout: int = HTTP_TIMEOUT):
    h = {"User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    return urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)


def http_text(url: str, retries: int = 2) -> str:
    """GET a URL as text. Results are cached for the lifetime of the process."""
    with _cache_lock:
        if url in _cache:
            return _cache[url]
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with open_url(url) as r:
                text = r.read().decode("utf-8", "replace")
            with _cache_lock:
                _cache[url] = text
            return text
        except urllib.error.HTTPError as e:
            if e.code < 500:      # 4xx will not get better by retrying
                raise
            last = e
        except Exception as e:  # noqa: BLE001 - retried, then re-raised
            last = e
            if attempt < retries:
                time.sleep(1 + attempt)
    assert last is not None
    raise last


def clear_http_cache() -> None:
    with _cache_lock:
        _cache.clear()


_HREF_RE = re.compile(r"""href\s*=\s*["']([^"'#]+)["']""", re.I)


def list_dir(url: str) -> list[tuple[str, str]]:
    """Parse an HTML directory index. Returns (name, absolute_url); dirs keep a trailing '/'."""
    if not url.endswith("/"):
        url += "/"
    out: dict[str, str] = {}
    for href in _HREF_RE.findall(http_text(url)):
        href = html.unescape(href).split("?", 1)[0]
        if not href or href.startswith(("../", "/", "mailto:")) or "://" in href:
            continue
        if href.startswith("./"):
            href = href[2:]
        name = urllib.parse.unquote(href)
        if "/" in name.rstrip("/"):
            continue
        out.setdefault(name, urllib.parse.urljoin(url, href))
    return list(out.items())


# ---------------------------------------------------------------- versions

def version_key(version: str, rev: str | None = None) -> tuple[int, ...]:
    """Turn '24.04.2' / '9.0-1' / 'Snapshot20261003' into a comparable tuple.

    Padded to 6 components so '24.04' == '24.04.0'; the optional rev
    (e.g. Zorin's '-r2') sorts after all version components.
    """
    nums = [int(n) for n in re.findall(r"\d+", version or "")][:6]
    nums += [0] * (6 - len(nums))
    r = int(re.sub(r"\D", "", rev) or 0) if rev else 0
    return tuple(nums) + (r,)


def display_version(version: str, rev: str | None = None) -> str:
    return f"{version} {rev}" if rev else version


# ---------------------------------------------------------------- checksums

HASH_BY_LEN = {32: "md5", 40: "sha1", 64: "sha256", 128: "sha512"}

_BSD_SUM = re.compile(r"^(MD5|SHA1|SHA256|SHA512)\s*\((.+)\)\s*=\s*([0-9a-fA-F]+)\s*$")
_GNU_SUM = re.compile(r"^([0-9a-fA-F]{32,128})\s+\*?(.+?)\s*$")


def parse_sums(text: str) -> dict[str, tuple[str, str]]:
    """Parse SHA256SUMS / CHECKSUM files (GNU and BSD style) -> {filename: (algo, hex)}."""
    out: dict[str, tuple[str, str]] = {}
    for line in text.splitlines():
        line = line.strip()
        m = _BSD_SUM.match(line)
        if m:
            out[os.path.basename(m.group(2).strip())] = (m.group(1).lower(), m.group(3).lower())
            continue
        m = _GNU_SUM.match(line)
        if m and len(m.group(1)) in HASH_BY_LEN:
            out[os.path.basename(m.group(2).lstrip("./"))] = (HASH_BY_LEN[len(m.group(1))], m.group(1).lower())
    return out


def file_hash(path: Path, algo: str, progress=None, cancel: threading.Event | None = None) -> str:
    h = hashlib.new(algo)
    total = path.stat().st_size
    done = 0
    with open(path, "rb") as f:
        while chunk := f.read(4 * 1024 * 1024):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return h.hexdigest()


# ---------------------------------------------------------------- formatting

def human_size(n: float | None) -> str:
    if n is None:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"
