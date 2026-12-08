"""Update sources for ISO images.

Every provider knows how to
  * recognise a local file name (``claim`` regex),
  * extract its version (``pattern`` regex with a ``version`` group and an optional ``rev`` group),
  * list candidate releases upstream (``candidates``).

Editions are matched by "signature": the file name with the version removed,
split into lower-case tokens, ignoring pure numbers and order. That way
``Fedora-Workstation-Live-x86_64-40-1.14.iso`` and
``Fedora-Workstation-Live-44-1.7.x86_64.iso`` are the same edition, while a
``-live-server-`` ISO never gets replaced by a ``-desktop-`` one.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .util import app_dir, http_text, list_dir, parse_sums, version_key


@dataclass
class Release:
    filename: str
    url: str
    version: str
    rev: str | None = None
    sha256: str | None = None
    md5: str | None = None
    sums_url: str | None = None      # SHA256SUMS-style file listing this filename
    size: int | None = None
    signature: frozenset = frozenset()

    @property
    def key(self):
        return version_key(self.version, self.rev)

    def expected_hash(self) -> tuple[str, str] | None:
        """(algorithm, hex digest) to verify the download against, or None if upstream publishes none."""
        if self.sha256:
            return "sha256", self.sha256.lower()
        if self.sums_url:
            sums = parse_sums(http_text(self.sums_url))
            if self.filename in sums:
                return sums[self.filename]
        if self.md5:
            return "md5", self.md5.lower()
        return None


@dataclass
class LocalImage:
    path: str                    # absolute path on the stick
    relpath: str                 # path relative to the stick root, forward slashes
    size: int
    filename: str = ""
    provider: "Provider | None" = None
    version: str | None = None
    rev: str | None = None
    signature: frozenset = frozenset()
    groups: dict = field(default_factory=dict)

    @property
    def key(self):
        return version_key(self.version or "", self.rev)


def signature(filename: str, m: re.Match, aliases: dict[str, str] | None = None) -> frozenset:
    s = filename
    spans = sorted((m.span(g) for g in ("version", "rev") if g in m.re.groupindex and m.group(g)), reverse=True)
    for a, b in spans:
        s = s[:a] + " " + s[b:]
    tokens = []
    for t in re.split(r"[-_.\s]+", s.lower()):
        if not t or t.isdigit():
            continue
        if aliases and t in aliases:
            tokens.extend(x for x in re.split(r"[-_.\s]+", aliases[t]) if x)
        else:
            tokens.append(t)
    return frozenset(tokens)


class Provider:
    id = "base"
    name = "Unknown"
    homepage = ""
    claim: re.Pattern | None = None       # identifies the product (defaults to pattern)
    pattern: re.Pattern | None = None     # version extraction
    aliases: dict[str, str] | None = None
    manual = False                        # True: we can only point the user at a download page
    series_parts = 1                      # leading version numbers that form a "major release"
    rolling = False                       # rolling releases have no major releases

    def __init__(self, id, name, pattern, *, claim=None, homepage="", aliases=None, rolling=None):
        self.id, self.name, self.homepage = id, name, homepage
        if rolling is not None:
            self.rolling = rolling
        self.pattern = re.compile(pattern, re.I) if isinstance(pattern, str) else pattern
        self.claim = re.compile(claim, re.I) if isinstance(claim, str) else claim
        self.aliases = aliases

    # -- matching

    def claims(self, filename: str) -> bool:
        if self.claim is not None:
            return bool(self.claim.search(filename))
        return bool(self.pattern and self.pattern.fullmatch(filename))

    def parse(self, filename: str):
        """-> (version, rev, signature, groupdict) or None."""
        m = self.pattern.fullmatch(filename) if self.pattern else None
        if not m or not m.group("version"):
            return None
        rev = m.group("rev") if "rev" in self.pattern.groupindex else None
        return m.group("version"), rev, signature(filename, m, self.aliases), m.groupdict()

    def releases(self, raw: Iterable[Release]) -> list[Release]:
        """Keep only candidates whose file name parses; fill in version and signature."""
        out = []
        for r in raw:
            p = self.parse(r.filename)
            if p:
                r.version, r.rev, r.signature = p[0], p[1], p[2]
                out.append(r)
        return out

    def same_series(self, a: str, b: str) -> bool:
        """True if both versions belong to the same major release (always true for rolling releases)."""
        return self.rolling or version_key(a)[: self.series_parts] == version_key(b)[: self.series_parts]

    def accept(self, local: LocalImage, rel: Release) -> bool:
        """Policy hook, e.g. keep Ubuntu LTS users on LTS."""
        return True

    def candidates(self, local: LocalImage) -> list[Release]:
        raise NotImplementedError


# ---------------------------------------------------------------- generic sources

class DirListing(Provider):
    """Files in one or more HTML directory indexes.

    url        base directory
    subdirs    optional regex of version sub-directories below url (newest few are scanned)
    path       optional path below each sub-directory; may use {groups} from the local file name
    sums       checksum file name in the same directory, or "{file}.sha256" for per-file sums
    """

    def __init__(self, id, name, pattern, url, *, subdirs=None, path="", sums=None, max_subdirs=2,
                 subdir_filter: Callable[[LocalImage, str], bool] | None = None, **kw):
        super().__init__(id, name, pattern, **kw)
        self.url = url
        self.subdirs = re.compile(subdirs) if subdirs else None
        self.path = path
        self.sums = sums
        self.max_subdirs = max_subdirs
        self.subdir_filter = subdir_filter

    def directories(self, local: LocalImage) -> list[str]:
        path = self.path.format(**{k: v for k, v in local.groups.items() if v}) if self.path else ""
        if not self.subdirs:
            return [urllib.parse.urljoin(self.url, path)]
        subs = [(n, u) for n, u in list_dir(self.url) if n.endswith("/") and self.subdirs.fullmatch(n.rstrip("/"))]
        if self.subdir_filter:
            subs = [(n, u) for n, u in subs if self.subdir_filter(local, n.rstrip("/"))]
        subs.sort(key=lambda nu: version_key(nu[0]), reverse=True)
        return [urllib.parse.urljoin(u, path) for _, u in subs[: self.max_subdirs]]

    def candidates(self, local):
        out = []
        for d in self.directories(local):
            try:
                entries = list_dir(d)
            except Exception:  # noqa: BLE001 - a missing sub-directory is not fatal
                continue
            names = {n for n, _ in entries}
            for n, u in entries:
                if n.endswith("/"):
                    continue
                if self.sums == "{file}.sha256":
                    sums = u + ".sha256" if n + ".sha256" in names else None
                elif self.sums:
                    sums = urllib.parse.urljoin(d if d.endswith("/") else d + "/", self.sums) if self.sums in names else None
                else:
                    sums = None
                out.append(Release(n, u, "", sums_url=sums))
        return self.releases(out)


class GitHubReleases(Provider):
    def __init__(self, id, name, pattern, repo, **kw):
        kw.setdefault("homepage", f"https://github.com/{repo}/releases")
        super().__init__(id, name, pattern, **kw)
        self.repo = repo

    def candidates(self, local):
        rel = json.loads(http_text(f"https://api.github.com/repos/{self.repo}/releases/latest"))
        out = []
        for a in rel.get("assets", []):
            digest = a.get("digest") or ""
            out.append(Release(a["name"], a["browser_download_url"], "", size=a.get("size"),
                               sha256=digest.split(":", 1)[1] if digest.startswith("sha256:") else None))
        return self.releases(out)


class SourceForge(Provider):
    """Uses the project's file RSS feed, which lists recent files with their MD5."""

    def __init__(self, id, name, pattern, project, path="/", **kw):
        kw.setdefault("homepage", f"https://sourceforge.net/projects/{project}/files{path}")
        super().__init__(id, name, pattern, **kw)
        self.project, self.path = project, path

    def candidates(self, local):
        url = f"https://sourceforge.net/projects/{self.project}/rss?path={urllib.parse.quote(self.path)}"
        xml = http_text(url)
        out = []
        for item in re.findall(r"<item>(.*?)</item>", xml, re.S):
            title = re.search(r"<title><!\[CDATA\[(.*?)\]\]></title>", item)
            link = re.search(r"<link>(.*?)</link>", item)
            if not title or not link:
                continue
            md5 = re.search(r'<media:hash algo="md5">([0-9a-fA-F]{32})</media:hash>', item)
            size = re.search(r'filesize="(\d+)"', item)
            out.append(Release(title.group(1).rsplit("/", 1)[-1], link.group(1).strip(), "",
                               md5=md5.group(1) if md5 else None, size=int(size.group(1)) if size else None))
        return self.releases(out)


class Manual(Provider):
    """Recognised, but there is no stable direct-download source (e.g. Windows)."""
    manual = True

    def parse(self, filename):
        return None

    def candidates(self, local):
        return []


# ---------------------------------------------------------------- distro specific

class Fedora(Provider):
    def candidates(self, local):
        out = []
        for e in json.loads(http_text("https://fedoraproject.org/releases.json")):
            link = e.get("link", "")
            if not link.endswith(".iso") or "beta" in str(e.get("version", "")).lower():
                continue
            out.append(Release(link.rsplit("/", 1)[-1], link, "", sha256=e.get("sha256"), size=e.get("size") and int(e["size"])))
        return self.releases(out)


class Arch(Provider):
    MIRROR = "https://geo.mirror.pkgbuild.com"

    def candidates(self, local):
        j = json.loads(http_text("https://archlinux.org/releng/releases/json/"))
        out = []
        for r in j.get("releases", [])[:3]:
            if r.get("available") and r.get("iso_url"):
                out.append(Release(r["iso_url"].rsplit("/", 1)[-1], self.MIRROR + r["iso_url"], "",
                                   sha256=r.get("sha256_sum"), size=r.get("file_length")))
        return self.releases(out)


class Alpine(Provider):
    def candidates(self, local):
        arch = local.groups.get("arch") or "x86_64"
        base = f"https://dl-cdn.alpinelinux.org/alpine/latest-stable/releases/{arch}/"
        y = http_text(base + "latest-releases.yaml")
        out = []
        for block in y.split("\n-")[0:]:
            f = re.search(r"^\s*file:\s*(\S+)", block, re.M)
            h = re.search(r"^\s*sha256:\s*([0-9a-f]{64})", block, re.M)
            s = re.search(r"^\s*size:\s*(\d+)", block, re.M)
            if f and f.group(1).endswith(".iso"):
                out.append(Release(f.group(1), base + f.group(1), "", sha256=h and h.group(1), size=s and int(s.group(1))))
        return self.releases(out)


class Tails(Provider):
    def candidates(self, local):
        j = json.loads(http_text("https://tails.net/install/v2/Tails/amd64/stable/latest.json"))
        out = []
        for inst in j.get("installations", []):
            for ip in inst.get("installation-paths", []):
                for t in ip.get("target-files", []):
                    out.append(Release(t["url"].rsplit("/", 1)[-1], t["url"], "", sha256=t.get("sha256"), size=t.get("size")))
        return self.releases(out)


def _ubuntu_lts(series: str) -> bool:
    m = re.match(r"(\d+)\.(\d+)", series or "")
    return bool(m) and m.group(2) == "04" and int(m.group(1)) % 2 == 0


class Ubuntu(DirListing):
    """LTS releases are only offered newer LTS releases; interim releases get the newest of anything."""

    series_parts = 2   # 24.04.x is one series

    def __init__(self, id, name, flavour_re, url, path=""):
        super().__init__(
            id, name,
            rf"(?P<flavour>{flavour_re})-(?P<version>\d\d\.\d\d(?:\.\d+)*)-(?P<rest>[a-z0-9+-]+)\.iso",
            url, subdirs=r"\d\d\.\d\d", path=path, sums="SHA256SUMS", max_subdirs=2,
            subdir_filter=lambda local, s: (not _ubuntu_lts(local.version or "")) or _ubuntu_lts(s),
            homepage="https://ubuntu.com/download",
        )

    def accept(self, local, rel):
        return (not _ubuntu_lts(local.version or "")) or _ubuntu_lts(rel.version)


# ---------------------------------------------------------------- catalogue

UBUNTU_FLAVOURS = ["kubuntu", "xubuntu", "lubuntu", "ubuntu-budgie", "ubuntu-mate", "ubuntustudio",
                   "ubuntukylin", "ubuntu-unity", "edubuntu", "ubuntucinnamon"]


def _debian_dirs(local):
    arch = local.groups.get("arch") or "amd64"
    name = local.filename.lower()
    if name.startswith("debian-live-"):
        return [f"https://cdimage.debian.org/debian-cd/current-live/{arch}/iso-hybrid/"]
    if "-dvd-" in name:
        return [f"https://cdimage.debian.org/debian-cd/current/{arch}/iso-dvd/"]
    return [f"https://cdimage.debian.org/debian-cd/current/{arch}/iso-cd/"]


class Debian(DirListing):
    def directories(self, local):
        return _debian_dirs(local)


def builtin_providers() -> list[Provider]:
    P: list[Provider] = []
    for fl in UBUNTU_FLAVOURS:
        P.append(Ubuntu(fl, fl.replace("-", " ").title().replace("Ubuntustudio", "Ubuntu Studio")
                        .replace("Ubuntukylin", "Ubuntu Kylin").replace("Ubuntucinnamon", "Ubuntu Cinnamon"),
                        re.escape(fl), f"https://cdimage.ubuntu.com/{fl}/releases/", path="release/"))
    P.append(Ubuntu("ubuntu", "Ubuntu", "ubuntu", "https://releases.ubuntu.com/"))

    P.append(Debian("debian", "Debian",
                    r"debian-(?:live-|edu-|mac-)?(?P<version>\d+\.\d+\.\d+)-(?P<arch>amd64|arm64|i386|ppc64el|s390x|riscv64|armhf)-[A-Za-z0-9-]+\.iso",
                    "", sums="SHA256SUMS", homepage="https://www.debian.org/distrib/"))
    P.append(Fedora("fedora", "Fedora",
                    r"Fedora-.+?-(?P<version>\d{2,3}-\d+(?:\.\d+)*)(?:\.[a-z0-9_]+)?\.iso",
                    claim=r"^Fedora-", homepage="https://fedoraproject.org/"))
    P.append(Arch("arch", "Arch Linux", r"archlinux-(?P<version>\d{4}\.\d\d\.\d\d)-x86_64\.iso",
                  claim=r"^archlinux-", homepage="https://archlinux.org/download/", rolling=True))
    P.append(DirListing("mint", "Linux Mint", r"linuxmint-(?P<version>\d+(?:\.\d+)?)-[a-z]+-64bit(?:-edge)?\.iso",
                        "https://mirrors.edge.kernel.org/linuxmint/stable/", subdirs=r"\d+(?:\.\d+)?",
                        sums="sha256sum.txt", homepage="https://linuxmint.com/download.php"))
    P.append(DirListing("lmde", "LMDE", r"lmde-(?P<version>\d+(?:\.\d+)?)-[a-z]+-64bit\.iso",
                        "https://mirrors.edge.kernel.org/linuxmint/debian/", sums="sha256sum.txt",
                        homepage="https://linuxmint.com/download_lmde.php"))
    P.append(DirListing("kali", "Kali Linux", r"kali-linux-(?P<version>\d{4}\.\d+[a-z]?)-[a-z0-9-]+\.iso",
                        "https://cdimage.kali.org/current/", sums="SHA256SUMS", homepage="https://www.kali.org/get-kali/",
                        rolling=True))
    P.append(DirListing("proxmox", "Proxmox",
                        r"proxmox-(?:ve|backup-server|mail-?gateway|datacenter-manager)_(?P<version>\d+\.\d+-\d+)(?:-[a-z0-9]+)?\.iso",
                        "https://enterprise.proxmox.com/iso/", sums="{file}.sha256",
                        aliases={"mailgateway": "mail-gateway"}, homepage="https://www.proxmox.com/en/downloads"))
    P.append(DirListing("zorin", "Zorin OS",
                        r"Zorin-OS-(?P<version>\d+(?:\.\d+)?)-[A-Za-z-]+?-64-bit(?:-(?P<rev>r\d+))?\.iso",
                        "https://mirrors.edge.kernel.org/zorinos-isos/", subdirs=r"\d+", sums="SHA256SUMS.txt",
                        claim=r"^Zorin-OS-", homepage="https://zorin.com/os/download/"))
    P.append(Alpine("alpine", "Alpine Linux",
                    r"alpine-[a-z]+-(?P<version>\d+\.\d+\.\d+)-(?P<arch>x86_64|x86|aarch64|armv7|ppc64le|s390x|riscv64)\.iso",
                    homepage="https://alpinelinux.org/downloads/"))
    P.append(Tails("tails", "Tails", r"tails-amd64-(?P<version>\d+\.\d+(?:\.\d+)?)\.(?:img|iso)",
                   homepage="https://tails.net/install/"))
    P.append(DirListing("rocky", "Rocky Linux",
                        r"Rocky-(?P<version>\d+\.\d+)-(?P<arch>x86_64|aarch64|ppc64le|s390x)-(?:boot|dvd1?|minimal)\.iso",
                        "https://download.rockylinux.org/pub/rocky/", subdirs=r"\d+", path="isos/{arch}/",
                        sums="CHECKSUM", aliases={"dvd1": "dvd"}, claim=r"^Rocky-",
                        homepage="https://rockylinux.org/download"))
    P.append(DirListing("alma", "AlmaLinux",
                        r"AlmaLinux-(?P<version>\d+\.\d+)-(?P<arch>x86_64|aarch64|ppc64le|s390x)-(?:boot|dvd|minimal)\.iso",
                        "https://repo.almalinux.org/almalinux/", subdirs=r"\d+", path="isos/{arch}/",
                        sums="CHECKSUM", claim=r"^AlmaLinux-", homepage="https://almalinux.org/get-almalinux/"))
    P.append(DirListing("tumbleweed", "openSUSE Tumbleweed",
                        r"openSUSE-Tumbleweed-[A-Za-z-]+-(?:x86_64|aarch64|ppc64le|s390x)-(?P<version>Snapshot\d{8})-Media\.iso",
                        "https://download.opensuse.org/tumbleweed/iso/", sums="{file}.sha256",
                        claim=r"^openSUSE-Tumbleweed-", homepage="https://get.opensuse.org/tumbleweed/", rolling=True))
    P.append(SourceForge("systemrescue", "SystemRescue", r"systemrescue-(?P<version>\d+\.\d+(?:\.\d+)?)-(?:amd64|i686)\.iso",
                         "systemrescuecd", "/sysresccd-x86", homepage="https://www.system-rescue.org/Download/"))
    P.append(SourceForge("clonezilla", "Clonezilla Live",
                         r"clonezilla-live-(?P<version>\d+\.\d+\.\d+-\d+)-(?:amd64|i686|i686-pae)\.iso",
                         "clonezilla", "/clonezilla_live_stable"))
    P.append(SourceForge("gparted", "GParted Live",
                         r"gparted-live-(?P<version>\d+\.\d+\.\d+-\d+)-(?:amd64|i686|i686-pae)\.iso",
                         "gparted", "/gparted-live-stable"))
    P.append(SourceForge("mx", "MX Linux", r"MX-(?P<version>\d+(?:\.\d+)?)_[A-Za-z0-9_]+\.iso",
                         "mx-linux", "/Final", claim=r"^MX-\d"))
    P.append(GitHubReleases("minios", "MiniOS",
                            r"minios-(?:[a-z0-9]+-)*?(?P<version>\d+\.\d+(?:\.\d+)?)(?:-[a-z0-9]+)?\.iso",
                            "minios-linux/minios-live", claim=r"^minios-"))
    P.append(Manual("windows", "Microsoft Windows", None, claim=r"^win(?:dows)?[ _-]?(?:7|8|8\.1|10|11|server)",
                    homepage="https://www.microsoft.com/software-download/"))
    P.append(Manual("hirens", "Hiren's BootCD PE", None, claim=r"^HBCD_PE", homepage="https://www.hirensbootcd.org/download/"))
    P.append(Manual("macos", "macOS installer", None, claim=r"^(?:macos|bigsur|big ?sur|monterey|ventura|sonoma|sequoia|catalina|mojave|high ?sierra|lion|mountain ?lion|el ?capitan)(?![a-z])",
                    homepage="https://support.apple.com/en-us/102662"))
    return P


# ---------------------------------------------------------------- user-defined sources

def user_providers_path():
    return app_dir() / "providers.json"


def load_user_providers() -> tuple[list[Provider], list[str]]:
    """Load extra sources from %LOCALAPPDATA%/ventoyupdate/providers.json. Returns (providers, errors)."""
    path = user_providers_path()
    if not path.exists():
        return [], []
    errors: list[str] = []
    out: list[Provider] = []
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return [], [f"{path}: {e}"]
    for i, e in enumerate(entries if isinstance(entries, list) else []):
        try:
            kind = e.get("type", "dir")
            common = dict(claim=e.get("claim"), homepage=e.get("homepage", ""))
            pid = e.get("id") or f"user{i}"
            if kind == "dir":
                out.append(DirListing(pid, e["name"], e["pattern"], e["url"], subdirs=e.get("subdirs"),
                                      path=e.get("path", ""), sums=e.get("sums"), **common))
            elif kind == "github":
                out.append(GitHubReleases(pid, e["name"], e["pattern"], e["repo"], **common))
            elif kind == "sourceforge":
                out.append(SourceForge(pid, e["name"], e["pattern"], e["project"], e.get("path", "/"), **common))
            else:
                errors.append(f"{path} entry {i}: unknown type {kind!r}")
        except Exception as ex:  # noqa: BLE001
            errors.append(f"{path} entry {i}: {ex}")
    return out, errors


def all_providers() -> tuple[list[Provider], list[str]]:
    user, errors = load_user_providers()
    return user + builtin_providers(), errors  # user entries win


def identify(filename: str, providers: list[Provider]) -> Provider | None:
    for p in providers:
        if p.claims(os.path.basename(filename)):
            return p
    return None
