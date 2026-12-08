"""FatReader against a synthetic FAT16 image shaped like Ventoy's VTOYEFI partition."""

import io
import struct
import unittest

from ventoyupdate.drives import _parse_version
from ventoyupdate.fat import FatReader

BPS, SPC, RESERVED, NFATS, ROOT_ENTRIES, TOTAL = 512, 1, 1, 2, 512, 16384
FATSZ = (TOTAL * 2 + BPS - 1) // BPS
ROOT_START = (RESERVED + NFATS * FATSZ) * BPS
DATA_START = ROOT_START + ROOT_ENTRIES * 32


def short_name(name: str) -> bytes:
    base, _, ext = name.upper().partition(".")
    return base[:8].ljust(8).encode() + ext[:3].ljust(3).encode()


def lfn_checksum(sn: bytes) -> int:
    s = 0
    for c in sn:
        s = (((s & 1) << 7) + (s >> 1) + c) & 0xFF
    return s


def dir_entries(name: str, sn: bytes, attr: int, cluster: int, size: int) -> bytes:
    out = b""
    base, _, ext = name.partition(".")
    if len(base) > 8 or len(ext) > 3:   # needs a long file name
        chars = name.encode("utf-16-le") + b"\x00\x00"
        chunks = [chars[i:i + 26] for i in range(0, len(chars), 26)]
        chunks[-1] = chunks[-1].ljust(26, b"\xff")
        ck = lfn_checksum(sn)
        lfns = []
        for i, c in enumerate(chunks, 1):
            seq = i | (0x40 if i == len(chunks) else 0)
            e = bytes([seq]) + c[0:10] + bytes([0x0F, 0, ck]) + c[10:22] + b"\x00\x00" + c[22:26]
            lfns.append(e)
        out = b"".join(reversed(lfns))
    e = sn + bytes([attr]) + b"\x00" * 8 + struct.pack("<H", 0) + b"\x00" * 4 + struct.pack("<HI", cluster, size)
    return out + e


class Image:
    def __init__(self):
        self.data = bytearray(TOTAL * BPS)
        bs = bytearray(512)
        bs[0:3] = b"\xeb\x3c\x90"
        bs[3:11] = b"MSDOS5.0"
        struct.pack_into("<HBHBHHBHHHII", bs, 11, BPS, SPC, RESERVED, NFATS, ROOT_ENTRIES, TOTAL, 0xF8, FATSZ, 63, 255, 0, 0)
        bs[510:512] = b"\x55\xaa"
        self.data[0:512] = bs
        self.fat = [0xFFF8, 0xFFFF] + [0] * (TOTAL - 2)
        self.next_cluster = 2
        self.root = b""

    def alloc(self, payload: bytes) -> int:
        n = max(1, (len(payload) + BPS * SPC - 1) // (BPS * SPC))
        first = self.next_cluster
        for i in range(n):
            cl = first + i
            self.fat[cl] = cl + 1 if i < n - 1 else 0xFFFF
            off = DATA_START + (cl - 2) * BPS * SPC
            chunk = payload[i * BPS * SPC:(i + 1) * BPS * SPC]
            self.data[off:off + len(chunk)] = chunk
        self.next_cluster += n
        return first

    def finish(self) -> bytes:
        fat = b"".join(struct.pack("<H", v) for v in self.fat)
        for i in range(NFATS):
            off = (RESERVED + i * FATSZ) * BPS
            self.data[off:off + len(fat)] = fat
        self.data[ROOT_START:ROOT_START + len(self.root)] = self.root
        return bytes(self.data)


def build_vtoyefi(cfg: bytes, secure_boot=True) -> bytes:
    img = Image()
    cfg_cl = img.alloc(cfg)
    grub_dir = dir_entries("grub.cfg", short_name("grub.cfg"), 0x20, cfg_cl, len(cfg))
    grub_cl = img.alloc(grub_dir)
    efi_payload = b"MZ fake efi"
    boot_dir = dir_entries("BOOTX64.EFI", short_name("BOOTX64.EFI"), 0x20, img.alloc(efi_payload), len(efi_payload))
    if secure_boot:
        boot_dir += dir_entries("grubx64_real.efi", b"GRUBX6~1EFI", 0x20, img.alloc(efi_payload), len(efi_payload))
    boot_cl = img.alloc(boot_dir)
    efi_cl = img.alloc(dir_entries("BOOT", short_name("BOOT"), 0x10, boot_cl, 0))
    img.root = (b"VTOYEFI    \x08" + b"\x00" * 20) + dir_entries("grub", short_name("grub"), 0x10, grub_cl, 0) \
        + dir_entries("EFI", short_name("EFI"), 0x10, efi_cl, 0)
    return img.finish()


class AlignedOnly(io.BytesIO):
    """Mimics a raw Windows disk handle: unaligned reads fail."""

    def seek(self, pos, whence=0):
        assert whence == 0 and pos % 512 == 0, f"unaligned seek {pos}"
        return super().seek(pos, whence)

    def read(self, n=-1):
        assert n % 512 == 0, f"unaligned read {n}"
        return super().read(n)


class FatTest(unittest.TestCase):
    def test_reads_ventoy_version_at_offset(self):
        cfg = (b"# grub\n" * 300) + b'set VENTOY_VERSION="1.1.12"\n' + b"menuentry x {}\n" * 50
        part = build_vtoyefi(cfg)
        offset = 3 * 1024 * 1024
        disk = AlignedOnly(b"\x00" * offset + part)
        fat = FatReader(disk, offset)
        self.assertEqual(fat.kind, 16)
        data = fat.read_file("grub/grub.cfg")
        self.assertEqual(data, cfg)
        self.assertEqual(_parse_version(data), "1.1.12")
        self.assertTrue(fat.exists("EFI/BOOT/grubx64_real.efi"))   # long file name
        self.assertTrue(fat.exists("efi/boot/BOOTX64.EFI"))        # case-insensitive
        self.assertFalse(fat.exists("EFI/BOOT/missing.efi"))

    def test_secure_boot_off(self):
        fat = FatReader(io.BytesIO(build_vtoyefi(b'set VENTOY_VERSION="1.0.99"', secure_boot=False)))
        self.assertFalse(fat.exists("EFI/BOOT/grubx64_real.efi"))
        self.assertEqual(_parse_version(fat.read_file("grub/grub.cfg")), "1.0.99")

    def test_rejects_non_fat(self):
        with self.assertRaises(Exception):
            FatReader(io.BytesIO(b"\x00" * 4096))


if __name__ == "__main__":
    unittest.main()
