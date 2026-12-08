"""Minimal read-only FAT12/16/32 reader.

Used as a fallback to read grub/grub.cfg from Ventoy's VTOYEFI partition
straight off the physical disk (needs admin) when Windows does not expose
the partition as a readable volume. Reads are sector-aligned because raw
Windows disk handles reject unaligned I/O.
"""

from __future__ import annotations

import struct

SECTOR = 512


class FatError(Exception):
    pass


class FatReader:
    def __init__(self, fileobj, offset: int = 0):
        self.f = fileobj
        self.base = offset
        bs = self._read(0, SECTOR)
        if bs[510:512] != b"\x55\xaa":
            raise FatError("no FAT boot sector signature")
        (self.bps,) = struct.unpack_from("<H", bs, 11)
        self.spc = bs[13]
        (self.reserved,) = struct.unpack_from("<H", bs, 14)
        self.nfats = bs[16]
        (self.root_entries,) = struct.unpack_from("<H", bs, 17)
        (tot16,) = struct.unpack_from("<H", bs, 19)
        (fat16,) = struct.unpack_from("<H", bs, 22)
        (tot32,) = struct.unpack_from("<I", bs, 32)
        if self.bps not in (512, 1024, 2048, 4096) or self.spc == 0 or self.nfats == 0:
            raise FatError("invalid BPB")
        fatsz = fat16 or struct.unpack_from("<I", bs, 36)[0]
        total = tot16 or tot32
        self.fat_start = self.reserved * self.bps
        self.fat_size = fatsz * self.bps
        root_sectors = (self.root_entries * 32 + self.bps - 1) // self.bps
        self.root_start = self.fat_start + self.nfats * self.fat_size
        self.data_start = self.root_start + root_sectors * self.bps
        clusters = (total - (self.data_start // self.bps)) // self.spc
        self.cluster_size = self.spc * self.bps
        if clusters < 4085:
            self.kind = 12
        elif clusters < 65525:
            self.kind = 16
        else:
            self.kind = 32
            (self.root_cluster,) = struct.unpack_from("<I", bs, 44)
        self._fat: bytes | None = None

    # -- low level

    def _read(self, off: int, length: int) -> bytes:
        start = self.base + off
        a = start - start % SECTOR
        end = start + length
        b = end + (-end % SECTOR)
        self.f.seek(a)
        data = self.f.read(b - a)
        return data[start - a:start - a + length]

    def _fat_bytes(self) -> bytes:
        if self._fat is None:
            self._fat = self._read(self.fat_start, self.fat_size)
        return self._fat

    def _next(self, cl: int) -> int | None:
        fat = self._fat_bytes()
        if self.kind == 12:
            v = struct.unpack_from("<H", fat, cl + cl // 2)[0]
            v = v >> 4 if cl & 1 else v & 0xFFF
            return None if v >= 0xFF8 else v
        if self.kind == 16:
            v = struct.unpack_from("<H", fat, cl * 2)[0]
            return None if v >= 0xFFF8 else v
        v = struct.unpack_from("<I", fat, cl * 4)[0] & 0x0FFFFFFF
        return None if v >= 0x0FFFFFF8 else v

    def _chain(self, first: int, limit: int | None = None) -> bytes:
        out = bytearray()
        cl: int | None = first
        seen = 0
        while cl is not None and cl >= 2:
            out += self._read(self.data_start + (cl - 2) * self.cluster_size, self.cluster_size)
            seen += 1
            if (limit is not None and len(out) >= limit) or seen > 1_000_000:
                break
            cl = self._next(cl)
        return bytes(out if limit is None else out[:limit])

    # -- directories

    @staticmethod
    def _entries(raw: bytes):
        """Yield (name, attr, first_cluster, size) with long names resolved."""
        lfn: dict[int, str] = {}
        for i in range(0, len(raw) - 31, 32):
            e = raw[i:i + 32]
            if e[0] == 0x00:
                break
            if e[0] == 0xE5:
                lfn.clear()
                continue
            attr = e[11]
            if attr == 0x0F:
                seq = e[0] & 0x1F
                part = (e[1:11] + e[14:26] + e[28:32]).decode("utf-16-le", "replace")
                lfn[seq] = part.split("\x00", 1)[0].rstrip("￿")
                continue
            if attr & 0x08:  # volume label
                lfn.clear()
                continue
            if lfn:
                name = "".join(lfn[k] for k in sorted(lfn))
            else:
                base = e[0:8].decode("ascii", "replace").rstrip()
                ext = e[8:11].decode("ascii", "replace").rstrip()
                name = f"{base}.{ext}" if ext else base
            lfn.clear()
            hi, = struct.unpack_from("<H", e, 20)
            lo, = struct.unpack_from("<H", e, 26)
            size, = struct.unpack_from("<I", e, 28)
            yield name, attr, (hi << 16) | lo, size

    def _root_raw(self) -> bytes:
        if self.kind == 32:
            return self._chain(self.root_cluster)
        return self._read(self.root_start, self.root_entries * 32)

    def _lookup(self, path: str):
        raw = self._root_raw()
        parts = [p for p in path.replace("\\", "/").split("/") if p]
        for idx, part in enumerate(parts):
            for name, attr, cl, size in self._entries(raw):
                if name.lower() == part.lower():
                    if idx == len(parts) - 1:
                        return attr, cl, size
                    if not attr & 0x10:
                        return None
                    raw = self._chain(cl)
                    break
            else:
                return None
        return None

    def exists(self, path: str) -> bool:
        return self._lookup(path) is not None

    def read_file(self, path: str) -> bytes:
        hit = self._lookup(path)
        if hit is None or hit[0] & 0x10:
            raise FileNotFoundError(path)
        _, cl, size = hit
        return self._chain(cl, limit=size) if size else b""
