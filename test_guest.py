import contextlib
import io
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

import guest as g

DATA = dict(
    id="123",
    name="macOS-Sequoia",
    release="8",
    pool="tank",
    disk="64",
    target="sata1",
    mac="02:11:22:33:44:55",
    bridge="vmbr0",
    cores="4",
    ram="8",
    start="n",
)


class GuestTests(unittest.TestCase):
    def setUp(self):
        self.commands = []
        self.listing = "Volid Format Type Size VMID"
        self.config = (
            "sata0: tank:boot,size=96M\nsata1: tank:target,size=64G\nsata2: tank:recovery,size=3G"
        )
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def mock_pve(self, *cmd, **kwargs):
        self.commands.append(cmd)
        match cmd[:2]:
            case ("pvesm", "status"):
                return "tank zfspool active 800000000 1000000 799000000 1%"
            case ("pvesm", "list"):
                return self.listing
            case ("pvesh", "get"):
                return "123"
            case ("qm", "create"):
                return ""
            case ("qm", "config"):
                return self.config
        self.fail(cmd)

    def wizard(self, answers):
        with (
            patch.object(g, "run", self.mock_pve),
            patch.object(g, "bridges_on_host", return_value=["vmbr0"]),
            patch("builtins.input", side_effect=answers),
        ):
            return g.wizard("Intel")

    def test_navigation(self):
        data = self.wizard(
            [
                "10",
                "",
                "99",
                "",
                "custom",
                "b",
                "updated",
                "",
                "3",
                "4",
                "",
                "64",
                "",
                "",
                "01:00:00:00:00:00",
                DATA["mac"],
                "",
                "CREATE",
            ]
        )
        self.assertEqual(data, dict(DATA, name="updated"))

    def test_cancel(self):
        self.assertIsNone(self.wizard([""] * 12))
        self.assertIsNone(self.wizard(["q"]))
        self.assertFalse(any(c[0] == "qm" for c in self.commands))

    def create(self, data=DATA):
        with patch.object(g, "run", self.mock_pve):
            g.create(data, "Intel", Path("/private"))

    def test_sata(self):
        self.create()
        cmd = self.commands[-2]
        self.assertEqual(self.commands[-3], ("pvesh", "get", "/cluster/nextid", "--vmid", "123"))
        self.assertEqual(cmd[:3], ("qm", "create", "123"))
        opts = dict(zip(cmd[3::2], cmd[4::2]))
        self.assertEqual(opts["--sata1"], "tank:64,discard=on")
        self.assertEqual(opts["--boot"], "order=sata0;sata1")
        self.assertEqual(opts["--start"], "0")
        self.assertNotIn("--virtio0", opts)
        for bus, file in [("sata0", "boot"), ("sata2", "recovery")]:
            self.assertEqual(opts["--" + bus], f"tank:0,import-from=/private/{file}.raw")

    def test_virtio_and_start(self):
        self.config = self.config.replace("sata1", "virtio0")
        self.create(dict(DATA, target="virtio0", start="y"))
        cmd = self.commands[-2]
        self.assertIn("--virtio0", cmd)
        self.assertEqual(cmd[cmd.index("--start") + 1], "1")

    def test_orphan_volumes(self):
        self.listing += "\ntank:vm-123-disk-0 raw images 1024 123"
        with self.assertRaises(RuntimeError):
            self.create()
        self.assertFalse(any(c[0] == "qm" for c in self.commands))

    def test_race(self):
        with (
            patch.object(g, "available", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            self.create()
        self.assertFalse(any(c[0] == "qm" for c in self.commands))

    def test_missing_or_wrong_disk(self):
        for replacement in ("unused0: tank:x,size=64G", "sata1: tank:x,size=4G"):
            self.config = "sata0: tank:a\nsata2: tank:b\n" + replacement
            with self.assertRaises(RuntimeError):
                self.create()
            self.assertEqual(self.commands[-1][:2], ("qm", "config"))

    def test_failure_no_destroy(self):
        def fail(*cmd, **kw):
            result = self.mock_pve(*cmd, **kw)
            if cmd[0] == "qm":
                raise RuntimeError()
            return result

        with patch.object(g, "run", fail), self.assertRaises(RuntimeError):
            g.create(DATA, "AMD", Path("/private"))
        self.assertEqual([c[1] for c in self.commands if c[0] == "qm"], ["create"])

    def test_profiles(self):
        for release in range(1, 10):
            for vendor in ("AMD", "Intel"):
                args = g.hardware(vendor, release)
                self.assertEqual("virtio-tablet-pci" in args, release == 9)
                self.assertEqual("Penryn" in args, vendor == "AMD" and release <= 5)

    def test_helper_rejects_invalid_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            for ext in ["dmg", "chunklist"]:
                (Path(tmp) / ("BaseSystem." + ext)).write_bytes(bytes(100))
            import subprocess

            result = subprocess.run(
                [g.sys.executable, "-I", "-c", g.HELPER, Path(g.RECOVERY).resolve()],
                cwd=tmp,
                capture_output=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"AssertionError", result.stderr)

    def test_media(self):
        for key, digest in g.HASHES.items():
            self.assertTrue(g.matches(Path(key), digest))
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            source = work / "fixture"
            source.mkdir()
            for ext in ["dmg", "chunklist"]:
                (source / ("BaseSystem." + ext)).write_bytes(b"fixture")
            with (
                patch.object(g, "recovery", return_value=source),
                patch.object(g, "CACHE", work / "cache"),
            ):
                g.prepare(DATA, work)
            drive = str(work / "boot.raw") + "@@512"
            g.run("mcopy", "-i", drive, "::/EFI/OC/config.plist", work / "readback")
            p = plistlib.loads((work / "readback").read_bytes())
            identity = p["PlatformInfo"]["Generic"]
            self.assertEqual(identity["ROM"].hex(":"), DATA["mac"])
            self.assertEqual(p["Misc"]["Security"]["DmgLoading"], "Signed")
            self.assertEqual(p["Misc"]["Security"]["ScanPolicy"], 0)
            g.run(
                "mcopy",
                "-i",
                work / "recovery.raw",
                "::/com.apple.recovery.boot/BaseSystem.dmg",
                work / "dmg",
            )
            self.assertEqual((work / "dmg").read_bytes(), b"fixture")
            self.assertTrue(g.matches(Path(g.EFI), g.HASHES[g.EFI]))

    def test_recovery_retry_then_cache(self):
        calls = []

        def simulate(*args, cwd, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                raise RuntimeError("connection interrupted")
            if "download" in args:
                for ext in ["dmg", "chunklist"]:
                    (cwd / ("BaseSystem." + ext)).write_bytes(b"fixture")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(g, "CACHE", Path(tmp)),
            patch.object(g, "run", simulate),
            patch.object(g.time, "sleep"),
        ):
            path = g.recovery(9, Path(tmp))
            self.assertEqual((path / "BaseSystem.dmg").read_bytes(), b"fixture")
            self.assertEqual(g.recovery(9, Path(tmp)), path)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[1][-2:], ("-os", "latest"))
        self.assertNotIn("download", calls[2])

    def test_bad_download_rejected(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(g, "CACHE", Path(tmp)),
            patch.object(g, "__file__", "/standalone"),
            patch.object(g, "run"),
        ):
            with self.assertRaisesRegex(RuntimeError, "SHA-256"):
                g.resource(g.EFI, Path(tmp))

    def test_pve_versions_and_cpu(self):
        for version, vendor, expected in [
            ("8", "GenuineIntel", "Intel"),
            ("9", "AuthenticAMD", "AMD"),
            ("7", "GenuineIntel", None),
        ]:
            with (
                patch.object(g.os, "geteuid", return_value=0),
                patch.object(g.sys.stdin, "isatty", return_value=True),
                patch.object(g.shutil, "which", return_value=True),
                patch.object(g, "run", return_value="pve-manager/" + version + ".1"),
                patch.object(Path, "read_text", return_value=vendor + " avx2 constant_tsc sse4_2"),
                patch.object(Path, "is_char_device", return_value=True),
            ):
                if expected:
                    self.assertEqual(g.preflight(), expected)
                else:
                    with self.assertRaises(RuntimeError):
                        g.preflight()

    def test_full_opt_in(self):
        data = self.wizard(["6"] + [""] * 10 + ["FULL"])
        self.assertTrue(data["full"])
        self.assertEqual(data["release"], "6")
        self.assertEqual(self.wizard(["2"] + [""] * 10 + ["FULL"])["mode"], "FULL")
