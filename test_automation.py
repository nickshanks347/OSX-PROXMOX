import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import guest as g
from test_guest import DATA


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = dict(DATA, mode="FULL", full=True, start="y")
        self.media = self.work / "RECOVERY"
        self.media.mkdir()
        with patch.object(g, "run"):
            g.provision_media(self.data, self.work, self.work / "recovery.raw", 8)
        with (self.work / "target.raw").open("rb") as disk:
            self.claim = disk.read(512).decode()
        self.assertEqual(len(self.claim), 512)
        self.assertEqual((self.work / "target.raw").stat().st_size, 64 * g.GIB)

    def execute(self, scenario):
        # Replace device access entirely. No actual diskutil or device reads.
        script = (self.work / "auto.sh").read_text().replace("/Volumes/", str(self.work) + "/")
        (self.media / "install.sh").write_text('echo "installer $1" >> log\n')
        mocks = r"""
diskutil() {
    case "$1" in
    list)
        if [[ "$2" == physical ]]; then
            printf '/dev/disk%s (internal, physical):\n' 2 0 7
            if [[ $scenario == extra ]]; then echo '/dev/disk9 (external, physical):'; fi
        else
            echo "$2"
            if [[ $scenario == partition ]]; then echo 'disk7s1'; fi
        fi ;;
    info) echo "$3" ;;
    eraseDisk) echo "$*" >> log; touch used ;;
    apfs)
        if [[ $2 == list ]]; then echo 'Physical Store disk7s2'
        else echo "$*" >> log; fi ;;
    *) exit 99 ;;
    esac
}
plutil() {
    read -r name
    if [[ $scenario == oldplist* ]]; then
        [[ $1 == -p ]] || return 1
        echo '"TotalSize" => 68719476736'
        echo '"WholeDisk" => 1'
        echo '"ParentWholeDisk" => "disk6"'
        echo '"Writable" => 1'
        if [[ $scenario == oldplist ]]; then echo '"WritableMedia" => 1'; fi
        return 0
    fi
    case "$2" in
    TotalSize) if [[ $scenario == size ]]; then echo 99; else echo 68719476736; fi ;;
    WholeDisk|WritableMedia)
        case "$scenario:$2" in
            partitionflag:WholeDisk|readonly:WritableMedia) echo 0 ;;
            missing:WritableMedia) return 1 ;;
            numeric:*|legacy:*) echo 1 ;;
            *) echo true ;;
        esac ;;
    WritableVolume) echo 0 ;;
    Writable) echo 1 ;;
    ParentWholeDisk) if [[ $scenario == wrong && $name == */Stage ]]; then echo disk8; else echo disk6; fi ;;
    esac
}
dd() {
    if [[ ! -e used && $scenario != absent && ( "$1" == if=/dev/disk7 || $scenario == duplicate ) ]]; then
        printf '%s' "$marker"
    fi
}
"""
        result = subprocess.run(
            ["bash", "-c", mocks + script],
            cwd=self.work,
            capture_output=True,
            text=True,
            env=dict(os.environ, scenario=scenario, marker=self.claim),
        )
        return result

    def test_pre_monterey_plutil(self):
        self.assertNotEqual(self.execute("oldplist_missing").returncode, 0)
        self.assertFalse((self.media / "log").exists())
        result = self.execute("oldplist")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_numeric_disk_flags(self):
        result = self.execute("numeric")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_resume_old_media(self):
        path = self.work / "auto.sh"
        current = path.read_text()
        old = (
            current[: current.index("for flag in WholeDisk")]
            + (
                '[[ $(field "$target" Whole) == true && $(field "$target" Writable) == true ]] || stop "Invalid disk"\n'
            )
            + current[current.index('echo "Preparing new') :]
        )
        path.write_text(old)
        self.assertIn("Invalid disk", self.execute("legacy").stderr)
        # Run the actual in-memory transformation with a printer instead of
        # bash, then exercise the resulting script against mocked diskutil.
        cmd = g.RESUME.replace("bash -c ", "echo ", 1).replace(
            "/Volumes/RECOVERY/auto.sh", str(path)
        )
        transformed = subprocess.check_output(["bash", "-c", cmd], text=True)
        self.assertEqual(path.read_text(), old)
        path.write_text(transformed)
        for case in ("partition", "missing", "absent", "duplicate", "readonly", "partitionflag"):
            self.assertNotEqual(self.execute(case).returncode, 0)
            self.assertFalse((self.media / "log").exists())
        result = self.execute("legacy")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.execute("legacy").returncode, 0)

    def test_prepare_once(self):
        result = self.execute("ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(self.execute("ok").returncode, 0)
        self.assertEqual(
            (self.media / "log").read_text().splitlines(),
            [
                "eraseDisk APFS macOS GPT /dev/disk7",
                "apfs addVolume disk6 APFS Stage",
                "installer unattended",
            ],
        )

    def test_fail_closed(self):
        for case in (
            "size",
            "absent",
            "duplicate",
            "partition",
            "extra",
            "partitionflag",
            "readonly",
            "missing",
        ):
            with self.subTest(case=case):
                self.assertNotEqual(self.execute(case).returncode, 0)
                self.assertFalse((self.media / "log").exists())

    def test_wrong_container(self):
        self.assertNotEqual(self.execute("wrong").returncode, 0)
        self.assertNotIn("installer", (self.media / "log").read_text())

    def test_wrong_vm(self):
        with patch.object(g.socket, "socket") as factory:
            sock = factory.return_value.__enter__.return_value
            sock.makefile.return_value = io.BytesIO(
                b'{"QMP":{}}\n{"return":{}}\n{"return":{"UUID":"other"}}\n'
            )
            with self.assertRaisesRegex(RuntimeError, "UUID"):
                g.type_line(self.data, "test")
            self.assertEqual(
                [json.loads(c.args[0])["execute"] for c in sock.sendall.call_args_list],
                ["qmp_capabilities", "query-uuid"],
            )

    def launch(self, listing="", mounted=False, answer=None, missing=None, fail=False):
        root = self.work / "Volumes"
        root.mkdir(exist_ok=True)
        gate = g.gate_name(self.data)
        (self.media / gate).write_text(
            (self.work / gate).read_text().replace("/Volumes/", str(root) + "/")
        )
        for name in ["install.sh", "app.cpio", *(f"IA{i:02}" for i in range(8))]:
            (self.media / name).write_text("fixture")
        (self.media / "auto.sh").write_text("echo launched")
        if missing:
            (self.media / missing).unlink()
        if mounted:
            (root / "RECOVERY").mkdir()
            for file in self.media.iterdir():
                (root / "RECOVERY" / file.name).write_bytes(file.read_bytes())
        mocks = """
diskutil() {
    echo "$*" >> inventory
    printf '%s\\n' "$listing"
}
mount_msdos() {
    echo "$*" >> mounts
    [[ $fail == False ]] || return 1
    cp RECOVERY/* "$4/"
}
"""
        return subprocess.run(
            [
                "bash",
                "-c",
                mocks + g.launch_command(self.data).replace("/Volumes/", str(root) + "/"),
            ],
            cwd=self.work,
            env=dict(os.environ, listing=listing, fail=str(fail)),
            input=(self.data["answer"] if answer is None else answer) + "\n",
            capture_output=True,
            text=True,
        )

    def test_gate_refuses_bad_answer(self):
        result = self.launch(mounted=True, answer="wrong")
        self.assertNotIn("launched", result.stdout)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.work / "inventory").exists())

    def test_existing_mount(self):
        result = self.launch(mounted=True)
        self.assertIn("launched", result.stdout)
        self.assertFalse((self.work / "mounts").exists())

    def test_sequoia_mount(self):
        result = self.launch("""/dev/disk0 (internal, physical):
   0:                      *85.9 GB disk0
/dev/disk1 (internal, physical):
   0:             RECOVERY *17.2 GB disk1
/dev/disk2 (internal, physical):
   0: FDisk_partition_scheme *100.7 MB disk2
   1: DOS_FAT_32 EFI-PX-HACK 100.7 MB disk2s1""")
        self.assertIn("launched", result.stdout, result.stderr)
        self.assertEqual(
            (self.work / "mounts").read_text().strip(),
            f"-o rdonly /dev/disk1 {self.work}/Volumes/RECOVERY",
        )

    def test_ambiguous_or_missing_recovery(self):
        for listing in (
            "",
            "0: RECOVERY 1 GB disk0s1",
            "0: RECOVERY 1 GB disk0\n0: RECOVERY 2 GB disk2",
        ):
            result = self.launch(listing)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.work / "mounts").exists())

    def test_mount_failure(self):
        result = self.launch("0: RECOVERY 17 GB disk12", fail=True)
        self.assertIn("/dev/disk12 ", (self.work / "mounts").read_text())
        self.assertNotIn("Waiting for", result.stdout)
        self.assertNotEqual(result.returncode, 0)

    def test_missing_segment(self):
        result = self.launch(mounted=True, missing="IA07")
        self.assertIn("IA07", result.stdout)
        self.assertNotIn("Waiting for", result.stdout)
        self.assertNotEqual(result.returncode, 0)

    def test_wrong_media(self):
        result = self.launch(mounted=True, missing=g.gate_name(self.data))
        self.assertNotIn("Waiting for", result.stdout)
        self.assertNotEqual(result.returncode, 0)

    def test_mount_command_keymap(self):
        with patch.object(g, "send_keys") as send:
            g.type_line(self.data, g.launch_command(self.data))
        for group in send.call_args.args[1]:
            for key in group:
                self.assertRegex(key, r"^[a-z0-9][a-z0-9_]*$")

    def test_barcode(self):
        widths = [2, 5] * 6
        row = b"".join(
            (b"\xbb\x00\x00" if i % 2 == 0 else b"\x00\xbb\x00") * (8 * n)
            for i, n in enumerate(widths)
        )
        screen = (len(row) // 3, 20, row * 20)
        self.assertTrue(g.bands_visible(screen, widths))
        self.assertFalse(g.bands_visible(screen, widths[::-1]))

    def test_no_handshake_no_authorization(self):
        with patch.object(g, "frame", return_value=(1, 1, b"abc")), patch.object(
            g, "recovery_menu", side_effect=[True, True, False]
        ), patch.object(g.time, "sleep"), patch.object(g, "send_keys"), patch.object(
            g, "type_line"
        ) as entered:
            with self.assertRaisesRegex(RuntimeError, "No authorization"):
                g.automate(self.data, self.work)
            entered.assert_called_once_with(self.data, g.launch_command(self.data))

    def test_qm_import(self):
        config = "sata0: tank:boot,size=96M\nsata1: tank:target,size=64G\nsata2: tank:rec,size=17G"
        with patch.object(
            g, "run", side_effect=["Volid Format Type Size VMID", "", "", config]
        ) as run, patch.object(g, "check_storage"), patch.object(g, "automate") as start:
            g.create(self.data, "Intel", self.work)
            args = run.call_args_list[2].args
            self.assertIn(f"tank:0,import-from={self.work}/target.raw,discard=on", args)
            self.assertIn("uuid=" + self.data["uuid"], args)
            start.assert_called_once()

    def test_requires_explicit_consent(self):
        package = dict(URL="https://swcdn.apple.com/InstallAssistant.pkg", Size=12 * g.GIB)
        with patch.object(g, "catalogue_package", return_value=package), patch.object(
            g, "check_storage"
        ), patch("builtins.input", side_effect=["", "CREATE"]):
            self.assertIsNone(g.select_package(self.data, self.work))

    def test_verified_handoff(self):
        with patch.object(g, "frame", return_value=(1, 1, b"abc")), patch.object(
            g, "recovery_menu", side_effect=[True, True, False]
        ), patch.object(g.time, "sleep"), patch.object(g, "send_keys"), patch.object(
            g, "bands_visible", return_value=True
        ), patch.object(
            g, "type_line"
        ) as entered:
            g.automate(self.data, self.work)
            self.assertEqual(
                [item.args[1] for item in entered.call_args_list],
                [g.launch_command(self.data), self.data["answer"]],
            )

    def test_screen_detection(self):
        blank = bytearray(800 * 600 * 3)
        self.assertFalse(g.recovery_menu((800, 600, blank)))
        for y in range(100, 470, 94):
            for j in range(y, y + 48):
                for start, width in ((200, 50), (300, 90)):
                    offset = (j * 800 + start) * 3
                    blank[offset : offset + width * 3] = bytes((10, 170, 230)) * width
        self.assertTrue(g.recovery_menu((800, 600, blank)))
        self.assertTrue(g.recovery_menu((800, 600, bytes(255 - p for p in blank))))

    def test_disk_check_confirmation(self):
        config = (
            "smbios1: uuid="
            + self.data["uuid"]
            + "\n"
            + "\n".join(f"sata{i}: tank:vm-123-disk-{i},size=80G" for i in range(3))
        )
        with patch.object(g, "run", return_value=config), patch.object(
            g, "type_line"
        ) as send, patch("builtins.input", side_effect=["no", "123"]):
            g.check_recovery("123")
            send.assert_not_called()
            g.check_recovery("123")
            send.assert_called_once_with({"id": "123", "uuid": self.data["uuid"]}, g.DISK_CHECK)
            with self.assertRaises(RuntimeError):
                g.check_recovery("456")
            send.assert_called_once()

    def test_resume_confirmation(self):
        config = (
            "smbios1: uuid="
            + self.data["uuid"]
            + "\n"
            + "\n".join(f"sata{i}: tank:vm-123-disk-{i},size=80G" for i in range(3))
        )
        with patch.object(g, "run", return_value=config), patch.object(
            g, "type_line"
        ) as send, patch("builtins.input", side_effect=["123", "RESUME 123"]):
            g.check_recovery("123", resume=True)
            send.assert_not_called()
            g.check_recovery("123", resume=True)
            send.assert_called_once_with({"id": "123", "uuid": self.data["uuid"]}, g.RESUME)
