"""Detect Ventoy USB sticks on Windows and read the installed Ventoy version."""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field

from .fat import FatReader

_PS_QUERY = r"""
$ErrorActionPreference = 'SilentlyContinue'
$d = @(Get-Disk | Select-Object Number, FriendlyName, SerialNumber, Size, PartitionStyle, BusType)
$p = @(Get-Partition | Select-Object DiskNumber, PartitionNumber, @{n='DriveLetter';e={[string]$_.DriveLetter}}, Offset, Size, AccessPaths)
$v = @(Get-Volume | Select-Object @{n='DriveLetter';e={[string]$_.DriveLetter}}, FileSystemLabel, FileSystem, Size, SizeRemaining, Path)
@{ disks = $d; parts = $p; vols = $v } | ConvertTo-Json -Depth 4 -Compress
"""

CREATE_NO_WINDOW = 0x08000000

_VER_RE = re.compile(rb'set\s+VENTOY_VERSION\s*=\s*"?([0-9][0-9.]*)"?')


@dataclass
class VentoyDrive:
    disk_number: int
    model: str
    serial: str
    disk_size: int
    partition_style: str
    bus: str
    data_letter: str | None          # e.g. "G" (None if no drive letter assigned)
    data_label: str
    data_fs: str
    data_size: int
    data_free: int
    efi_volume: str | None           # \\?\Volume{...}\ path of VTOYEFI, if any
    efi_offset: int
    version: str | None = None
    secure_boot: bool | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def root(self) -> str | None:
        return f"{self.data_letter}:\\" if self.data_letter else None

    @property
    def identity(self) -> tuple:
        """Used to make sure we still talk to the same physical stick before writing to it."""
        return (self.disk_number, self.serial, self.disk_size)

    def describe(self) -> str:
        letter = f"{self.data_letter}:" if self.data_letter else "(no letter)"
        ver = f"Ventoy {self.version}" if self.version else "Ventoy ?"
        return f"{letter}  {self.model}  [{self.disk_size / 1e9:.0f} GB, disk {self.disk_number}]  {ver}"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def _as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def _letter(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, int):
        v = chr(v) if v else ""
    v = str(v).strip().rstrip(":\\")
    return v.upper() if v and v != "\x00" else None


def _query_storage() -> dict:
    out = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", _PS_QUERY],
        capture_output=True, text=True, timeout=90,
        creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError(f"Storage query failed: {out.stderr.strip() or 'no output'}")
    return json.loads(out.stdout)


def find_ventoy_drives(read_version: bool = True) -> list[VentoyDrive]:
    if sys.platform != "win32":
        raise RuntimeError("Drive detection is currently implemented for Windows only.")
    data = _query_storage()
    disks = {d["Number"]: d for d in _as_list(data.get("disks"))}
    vols = _as_list(data.get("vols"))
    vol_by_path = {(v.get("Path") or "").lower(): v for v in vols}

    parts_by_disk: dict[int, dict[int, dict]] = {}
    for p in _as_list(data.get("parts")):
        parts_by_disk.setdefault(p["DiskNumber"], {})[p["PartitionNumber"]] = p

    def volume_of(part: dict) -> dict | None:
        for ap in _as_list(part.get("AccessPaths")):
            v = vol_by_path.get(str(ap).lower())
            if v:
                return v
        letter = _letter(part.get("DriveLetter"))
        if letter:
            for v in vols:
                if _letter(v.get("DriveLetter")) == letter:
                    return v
        return None

    found: list[VentoyDrive] = []
    for num, parts in sorted(parts_by_disk.items()):
        p1, p2 = parts.get(1), parts.get(2)
        if not p1 or not p2:
            continue
        v2 = volume_of(p2)
        label2 = (v2 or {}).get("FileSystemLabel") or ""
        # Ventoy's second partition is a 32 MB FAT volume labelled VTOYEFI.
        if label2.upper() != "VTOYEFI":
            continue
        disk = disks.get(num, {})
        v1 = volume_of(p1) or {}
        efi_vol = (v2 or {}).get("Path")
        letter1 = _letter(p1.get("DriveLetter")) or _letter(v1.get("DriveLetter"))
        drv = VentoyDrive(
            disk_number=num,
            model=(disk.get("FriendlyName") or "USB disk").strip(),
            serial=(disk.get("SerialNumber") or "").strip(),
            disk_size=int(disk.get("Size") or 0),
            partition_style=str(disk.get("PartitionStyle") or "?"),
            bus=str(disk.get("BusType") or "?"),
            data_letter=letter1,
            data_label=v1.get("FileSystemLabel") or "",
            data_fs=v1.get("FileSystem") or "",
            data_size=int(v1.get("Size") or p1.get("Size") or 0),
            data_free=int(v1.get("SizeRemaining") or 0),
            efi_volume=efi_vol,
            efi_offset=int(p2.get("Offset") or 0),
        )
        if not letter1:
            drv.notes.append("The Ventoy data partition has no drive letter; images cannot be scanned.")
        if read_version:
            read_ventoy_version(drv)
        found.append(drv)
    return found


def _parse_version(cfg: bytes) -> str | None:
    m = _VER_RE.search(cfg)
    return m.group(1).decode() if m else None


def read_ventoy_version(drv: VentoyDrive) -> None:
    """Fill drv.version / drv.secure_boot. Tries the mounted volume first, then the raw disk."""
    if drv.efi_volume:
        root = drv.efi_volume if drv.efi_volume.endswith("\\") else drv.efi_volume + "\\"
        try:
            with open(os.path.join(root, "grub", "grub.cfg"), "rb") as f:
                drv.version = _parse_version(f.read())
            drv.secure_boot = os.path.exists(os.path.join(root, "EFI", "BOOT", "grubx64_real.efi"))
            if drv.version:
                return
        except OSError:
            pass
    try:
        with open(rf"\\.\PhysicalDrive{drv.disk_number}", "rb", buffering=0) as f:
            fat = FatReader(f, drv.efi_offset)
            drv.version = _parse_version(fat.read_file("grub/grub.cfg"))
            drv.secure_boot = fat.exists("EFI/BOOT/grubx64_real.efi")
    except PermissionError:
        drv.notes.append("Could not read the Ventoy version (run as administrator to read it from the raw disk).")
    except Exception as e:  # noqa: BLE001
        drv.notes.append(f"Could not read the Ventoy version: {e}")
