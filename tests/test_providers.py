"""Offline tests for file-name recognition, edition signatures and version ordering."""

import unittest

from ventoyupdate.isos import CheckResult, Status, check_image, describe_image
from ventoyupdate.providers import Provider, Release, builtin_providers, identify
from ventoyupdate.util import parse_sums, version_key

P = builtin_providers()


def parse(name):
    prov = identify(name, P)
    assert prov is not None, f"not recognised: {name}"
    return prov, prov.parse(name)


class RecognitionTest(unittest.TestCase):
    def test_identify(self):
        cases = {
            "ubuntu-24.04.2-desktop-amd64.iso": "ubuntu",
            "kubuntu-24.04.1-desktop-amd64.iso": "kubuntu",
            "ubuntu-budgie-24.04-desktop-amd64.iso": "ubuntu-budgie",
            "debian-13.1.0-amd64-netinst.iso": "debian",
            "debian-live-13.1.0-amd64-xfce.iso": "debian",
            "Fedora-Workstation-Live-44-1.7.x86_64.iso": "fedora",
            "Fedora-Workstation-Live-x86_64-40-1.14.iso": "fedora",
            "archlinux-2026.07.01-x86_64.iso": "arch",
            "proxmox-ve_9.0-1.iso": "proxmox",
            "proxmox-backup-server_4.0-1.iso": "proxmox",
            "Zorin-OS-18-Core-64-bit-r2.iso": "zorin",
            "minios-1.1-amd64.iso": "minios",
            "Win11_25H2_EnglishInternational_x64.iso": "windows",
            "Windows 10.iso": "windows",
            "HBCD_PE_x64.iso": "hirens",
            "BigSur_11.7.1.iso": "macos",
            "Lion 10.7.iso": "macos",
        }
        for name, pid in cases.items():
            prov = identify(name, P)
            self.assertIsNotNone(prov, name)
            self.assertEqual(prov.id, pid, name)
        self.assertIsNone(identify("PotatoOS-amd64.iso", P))

    def test_versions(self):
        self.assertEqual(parse("ubuntu-24.04.5.1-desktop-amd64.iso")[1][0], "24.04.5.1")
        self.assertEqual(parse("Fedora-Workstation-Live-44-1.7.x86_64.iso")[1][0], "44-1.7")
        self.assertEqual(parse("proxmox-ve_9.0-1.iso")[1][0], "9.0-1")
        _, (v, rev, _, _) = parse("Zorin-OS-18-Core-64-bit-r2.iso")
        self.assertEqual((v, rev), ("18", "r2"))
        self.assertIsNone(parse("Fedora-Workstation-Live-45_Beta-1.3.x86_64.iso")[1])

    def test_signatures(self):
        sig = lambda n: parse(n)[1][2]  # noqa: E731
        # Fedora moved the architecture between releases - still the same edition
        self.assertEqual(sig("Fedora-Workstation-Live-x86_64-40-1.14.iso"), sig("Fedora-Workstation-Live-44-1.7.x86_64.iso"))
        self.assertNotEqual(sig("Fedora-Workstation-Live-44-1.7.x86_64.iso"), sig("Fedora-KDE-Desktop-Live-44-1.7.x86_64.iso"))
        self.assertNotEqual(sig("ubuntu-24.04.2-desktop-amd64.iso"), sig("ubuntu-24.04.2-live-server-amd64.iso"))
        self.assertEqual(sig("Zorin-OS-18-Core-64-bit-r2.iso"), sig("Zorin-OS-18.1-Core-64-bit.iso"))
        self.assertNotEqual(sig("Zorin-OS-18-Core-64-bit.iso"), sig("Zorin-OS-18-Core-Beta-64-bit.iso"))
        self.assertEqual(sig("proxmox-mailgateway_7.3-1.iso"), sig("proxmox-mail-gateway_9.1-1.iso"))
        self.assertNotEqual(sig("proxmox-ve_9.2-1.iso"), sig("proxmox-ve_9.2-1-arm64.iso"))
        self.assertEqual(sig("Rocky-9.4-x86_64-dvd.iso"), sig("Rocky-10.2-x86_64-dvd1.iso"))

    def test_version_key(self):
        self.assertLess(version_key("24.04.5"), version_key("24.04.5.1"))
        self.assertEqual(version_key("24.04"), version_key("24.04.0"))
        self.assertLess(version_key("18", "r2"), version_key("18.1"))
        self.assertLess(version_key("18", "r1"), version_key("18", "r3"))
        self.assertLess(version_key("9.0-1"), version_key("9.2-1"))
        self.assertLess(version_key("2025.4"), version_key("2026.1"))

    def test_parse_sums(self):
        text = ("abc  ignored-too-short\n"
                + "a" * 64 + " *linuxmint-22.3-cinnamon-64bit.iso\n"
                + "SHA256 (AlmaLinux-10.2-x86_64-dvd.iso) = " + "b" * 64 + "\n"
                + "c" * 64 + "  ./sub/file.iso\n")
        s = parse_sums(text)
        self.assertEqual(s["linuxmint-22.3-cinnamon-64bit.iso"], ("sha256", "a" * 64))
        self.assertEqual(s["AlmaLinux-10.2-x86_64-dvd.iso"], ("sha256", "b" * 64))
        self.assertEqual(s["file.iso"], ("sha256", "c" * 64))


class FakeProvider(Provider):
    def __init__(self, names):
        super().__init__("fake", "Fake", r"fake-(?P<version>\d+\.\d+)-(?:desktop|server)\.iso")
        self.names = names

    def candidates(self, local):
        return self.releases(Release(n, "http://x/" + n, "") for n in self.names)


class CheckTest(unittest.TestCase):
    def _check(self, local, remote):
        prov = FakeProvider(remote)
        return check_image(describe_image("X:\\" + local, local, 1, [prov]))

    def test_update_same_edition_only(self):
        r = self._check("fake-1.0-desktop.iso", ["fake-1.0-desktop.iso", "fake-1.2-desktop.iso", "fake-3.0-server.iso"])
        self.assertEqual(r.status, Status.UPDATE)
        self.assertEqual(r.target(False).filename, "fake-1.2-desktop.iso")

    def test_major_gate(self):
        r = self._check("fake-1.0-desktop.iso", ["fake-2.0-desktop.iso"])
        self.assertEqual(r.status, Status.UPDATE)
        self.assertIsNone(r.target(allow_major=False))
        self.assertEqual(r.target(allow_major=True).filename, "fake-2.0-desktop.iso")
        self.assertIn("new major", r.describe(False))

    def test_current_and_missing_edition(self):
        self.assertEqual(self._check("fake-1.2-desktop.iso", ["fake-1.2-desktop.iso"]).status, Status.CURRENT)
        r = self._check("fake-1.2-desktop.iso", ["fake-2.0-server.iso"])
        self.assertEqual(r.status, Status.EDITION)
        self.assertEqual([a.filename for a in r.alternatives], ["fake-2.0-server.iso"])

    def test_ubuntu_lts_policy(self):
        ub = next(p for p in P if p.id == "ubuntu")
        local = describe_image("X:\\ubuntu-24.04.2-desktop-amd64.iso", "ubuntu-24.04.2-desktop-amd64.iso", 1, P)
        interim = Release("ubuntu-26.10-desktop-amd64.iso", "", "26.10")
        lts = Release("ubuntu-26.04.1-desktop-amd64.iso", "", "26.04.1")
        self.assertFalse(ub.accept(local, interim))
        self.assertTrue(ub.accept(local, lts))
        self.assertTrue(ub.same_series("24.04.2", "24.04.5.1"))
        self.assertFalse(ub.same_series("24.04.2", "26.04.1"))


if __name__ == "__main__":
    unittest.main()
