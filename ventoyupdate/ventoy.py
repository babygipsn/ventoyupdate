"""Fetch the latest Ventoy release and update a stick with Ventoy2Disk's CLI mode."""

from __future__ import annotations

import ctypes
import json
import shutil
import sys
import time
import zipfile
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from .download import download_verified
from .drives import VentoyDrive, find_ventoy_drives
from .util import download_dir, http_text, parse_sums, version_key

REPO = "ventoy/Ventoy"


@dataclass
class VentoyRelease:
    version: str
    zip_name: str
    zip_url: str
    sha256: str | None
    page: str

    def newer_than(self, installed: str | None) -> bool:
        return installed is None or version_key(self.version) > version_key(installed)


def latest_ventoy() -> VentoyRelease:
    rel = json.loads(http_text(f"https://api.github.com/repos/{REPO}/releases/latest"))
    version = rel["tag_name"].lstrip("v")
    assets = {a["name"]: a for a in rel.get("assets", [])}
    zip_name = next((n for n in assets if n.endswith("-windows.zip")), None)
    if not zip_name:
        raise RuntimeError(f"Ventoy {version}: no Windows package in the release")
    a = assets[zip_name]
    sha = None
    digest = a.get("digest") or ""
    if digest.startswith("sha256:"):
        sha = digest.split(":", 1)[1]
    elif "sha256.txt" in assets:
        sha = parse_sums(http_text(assets["sha256.txt"]["browser_download_url"])).get(zip_name, (None, None))[1]
    return VentoyRelease(version, zip_name, a["browser_download_url"], sha, rel.get("html_url", ""))


def prepare_ventoy(rel: VentoyRelease, log=print, progress=None, cancel=None) -> Path:
    """Download + verify + extract the Windows package. Returns the path of Ventoy2Disk.exe."""
    target = download_dir() / f"ventoy-{rel.version}"
    exe = next(target.glob("**/Ventoy2Disk.exe"), None) if target.exists() else None
    if exe:
        log(f"Using cached Ventoy {rel.version} package")
        return exe
    if not rel.sha256:
        raise RuntimeError("No SHA-256 published for the Ventoy package; refusing to run an unverified installer.")
    zpath = download_verified(rel.zip_url, download_dir() / rel.zip_name, ("sha256", rel.sha256),
                              log=log, progress=progress, cancel=cancel)
    log(f"Extracting {rel.zip_name}")
    tmp = target.with_name(target.name + ".tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    with zipfile.ZipFile(zpath) as z:
        z.extractall(tmp)
    shutil.rmtree(target, ignore_errors=True)
    tmp.rename(target)
    zpath.unlink(missing_ok=True)
    exe = next(target.glob("**/Ventoy2Disk.exe"), None)
    if not exe:
        raise RuntimeError("Ventoy2Disk.exe not found in the package")
    return exe


# ---------------------------------------------------------------- elevated launch (Windows)

class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE),
    ]


SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
ERROR_CANCELLED = 1223


def run_elevated(exe: Path, params: str, cwd: Path, on_tick=None) -> int:
    """Run exe as administrator (UAC prompt if needed), wait, return the exit code."""
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    sei.lpVerb = "runas"
    sei.lpFile = str(exe)
    sei.lpParameters = params
    sei.lpDirectory = str(cwd)
    sei.nShow = 0  # SW_HIDE
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    if not shell32.ShellExecuteExW(ctypes.byref(sei)):
        err = ctypes.GetLastError()
        if err == ERROR_CANCELLED:
            raise RuntimeError("Administrator permission was declined.")
        raise ctypes.WinError(err)
    try:
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        while kernel32.WaitForSingleObject(sei.hProcess, 500) != 0:
            if on_tick:
                on_tick()
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return code.value
    finally:
        kernel32.CloseHandle(sei.hProcess)


def update_ventoy(drive: VentoyDrive, rel: VentoyRelease, log=print, progress=None, cancel=None) -> None:
    """Upgrade Ventoy on `drive` to `rel`. The data partition (your images) is not touched by an update."""
    if sys.platform != "win32":
        raise RuntimeError("Ventoy updates are implemented for Windows only.")
    exe = prepare_ventoy(rel, log=log, progress=progress, cancel=cancel)

    # Re-detect right before writing: the disk number must still be the same Ventoy stick.
    current = {d.identity: d for d in find_ventoy_drives(read_version=False)}
    if drive.identity not in current:
        raise RuntimeError("The stick is no longer present (or its disk number changed). Rescan and try again.")

    workdir = exe.parent
    for name in ("cli_done.txt", "cli_percent.txt", "cli_log.txt"):
        (workdir / name).unlink(missing_ok=True)
    params = f"VTOYCLI /U /PhyDrive:{drive.disk_number}"
    if drive.secure_boot is False:
        params += " /NOSB"
    log(f"Running Ventoy2Disk.exe {params}  (confirm the Windows administrator prompt)")

    def tick():
        try:
            pct = (workdir / "cli_percent.txt").read_text().strip()
            if pct.isdigit() and progress:
                progress(int(pct), 100)
        except OSError:
            pass

    started = time.time()
    code = run_elevated(exe, params, workdir, on_tick=tick)
    done = (workdir / "cli_done.txt")
    result = done.read_text().strip() if done.exists() else None
    if result == "0":
        if progress:
            progress(100, 100)
        log(f"Ventoy updated to {rel.version} in {time.time() - started:.0f}s")
        return
    detail = ""
    for name in ("cli_log.txt", "log.txt"):
        f = workdir / name
        if f.exists():
            detail = "\n".join(f.read_text(errors="replace").splitlines()[-15:])
            break
    raise RuntimeError(f"Ventoy2Disk failed (exit code {code}, result {result!r}).\n{detail}".rstrip())
