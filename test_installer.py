import hashlib
import io
import lzma
from pathlib import Path
import plistlib
import struct
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zlib

import guest as g


def fixture(archive):
    chunk = lzma.compress(archive)
    body = b"pbzx" + struct.pack(">QQQ", 1 << 24, len(archive), len(chunk)) + chunk
    xml = f"<xar><toc><file><name>Payload</name><data><offset>0</offset><length>{len(body)}</length></data></file></toc></xar>".encode()
    toc = zlib.compress(xml)
    return (
        struct.pack(">4sHHQQI", b"xar!", 28, 1, len(toc), len(xml), 0)
        + toc
        + body
        + b"koly"
        + bytes(508)
    )


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(g, "CACHE", self.work))

    def test_all_catalogue_generations(self):
        products = {}
        for i, (_, version, *_) in enumerate(g.RELEASES, 1):
            names = (*g.LEGACY_FILES, g.ESD) if i <= 3 else ("InstallAssistant.pkg",)
            products[version] = dict(
                PostDate=i,
                Distributions={"en": version},
                Packages=[
                    dict(
                        URL=f"https://swcdn.apple.com/{version}/{name}",
                        Size=6 * g.GIB if name.endswith(".pkg") else 500,
                    )
                    for name in names
                ],
            )

        def metadata(url, work):
            if url == g.CATALOG:
                return plistlib.dumps(dict(Products=products))
            return f"<key>VERSION</key><string>{url}.6</string>".encode()

        with patch.object(g, "metadata", metadata):
            for i, (_, version, *_) in enumerate(g.RELEASES, 1):
                data = dict(release=str(i), pool="tank", disk="96", mode="FULL", id="402")
                answers = ([] if i <= 3 else [""]) + ["AGREE", "CREATE"]
                with patch("builtins.input", side_effect=answers), patch.object(
                    g, "stores", return_value={"tank": 200}
                ), patch("sys.stdout", new_callable=io.StringIO) as output:
                    pkg = g.select_package(data, self.work)
                self.assertIn(g.RELEASES[i - 1][0] + "   /   Local installation", output.getvalue())
                self.assertIn("/" + version + "/", pkg["URL"])
                self.assertEqual(data["start"], "y")
                self.assertEqual("support" in pkg, i <= 3)
            products["10.14"]["Packages"].pop(0)
            with self.assertRaisesRegex(RuntimeError, "No complete"):
                g.catalogue_package("10.14", self.work)

    def test_high_sierra_retained_xar(self):
        # High Sierra's heap starts with SHA-1, RSA, CMS and 32 bytes of padding.
        heap = bytearray(9524)
        files = []
        positions = []
        for name, body in (
            ("InstallESD.dmg", b"D" * (4 << 20)),
            ("PackageInfo", b"I" * 372),
            ("Scripts", b"S" * 442),
        ):
            positions.append(len(heap))
            files.append(f"""<file><name>{name}</name><data>
            <offset>{len(heap)}</offset><length>{len(body)}</length>
            <archived-checksum style="sha1">{hashlib.sha1(body).hexdigest()}</archived-checksum>
            </data></file>""")
            heap.extend(body)
        xml = (
            '<xar><toc><checksum style="sha1"><offset>0</offset><size>20</size></checksum>'
            + "".join(reversed(files))
            + "</toc></xar>"
        ).encode()
        packed = zlib.compress(xml)
        heap[:20] = hashlib.sha1(packed).digest()
        header = struct.pack(">4sHHQQI", b"xar!", 28, 1, len(packed), len(xml), 1) + packed
        body = header + heap + b"koly" + bytes(508)
        url = "https://swcdn.apple.com/041-90855/InstallESDDmg.pkg"
        pkg = dict(URL=url, Size=len(body), Digest=hashlib.sha1(packed).hexdigest())
        retained = self.work / (hashlib.sha256(url.encode()).hexdigest() + ".unverified")
        with patch.object(g, "run") as curl, patch.object(g.shutil, "disk_usage") as disk:
            disk.return_value.free = 100 * g.GIB
            for pos in [0, *positions]:
                damaged = bytearray(body)
                damaged[len(header) + pos] ^= 1
                retained.write_bytes(damaged)
                with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                    g.installer(pkg, self.work)
                self.assertTrue(retained.exists())
            retained.write_bytes(body)
            with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
                g.installer(dict(pkg, Digest="ff" * 20), self.work)
            cached = g.installer(pkg, self.work)
            self.assertFalse(retained.exists())
            self.assertEqual(cached.read_bytes(), body)
            self.assertEqual(g.installer(pkg, self.work), cached)
            self.assertEqual(
                cached.with_suffix(".sha256").read_text(), hashlib.sha256(body).hexdigest()
            )
            curl.assert_not_called()

    def test_legacy_media(self):
        # Feed the actual cache verifier small files as if curl had finished.
        original = plistlib.dumps({"Payload Image Info": {"URL": g.ESD, "chunklistURL": "old"}})
        files = {}
        for name in (*g.LEGACY_FILES, g.ESD):
            url = "https://swcdn.apple.com/" + name
            body = (
                original
                if name == "InstallInfo.plist"
                else (b"koly" + bytes(508) if name == g.ESD else name.encode())
            )
            files[name] = dict(URL=url, Size=len(body), Digest=hashlib.sha256(body).digest())
            (self.work / (hashlib.sha256(url.encode()).hexdigest() + ".part")).write_bytes(body)
        pkg = dict(files[g.ESD], support=files)
        with patch.object(g, "resource", return_value="helper"), patch.object(
            g, "run"
        ) as verify, patch("shutil.disk_usage") as free:
            free.return_value.free = 100 * g.GIB
            source = g.legacy_support(pkg, self.work)
            verify.assert_called_once()
            self.assertIn(g.HELPER, verify.call_args.args)
            package = g.installer(pkg, self.work)
        self.assertEqual((source / "InstallInfo.plist").read_bytes(), original)
        image = self.work / "fat.raw"
        with image.open("wb") as f:
            f.truncate(128 << 20)
        g.run("mformat", "-i", image, "-F", "::")
        g.run("mmd", "-i", image, "::/com.apple.recovery.boot")
        g.run("mcopy", "-i", image, *source.glob("BaseSystem.*"), "::/com.apple.recovery.boot/")
        for i in range(1, 4):
            with patch.object(g, "PART_SIZE", 256):
                g.add_installer(dict(release=str(i)), self.work, image, package, None)
            root = self.work / str(i)
            media = root / "RECOVERY"
            media.mkdir(parents=True)
            g.run("mcopy", "-s", "-i", image, "::*", media)
            (root / "Stage").mkdir()
            app = root / ("Install macOS " + g.RELEASES[i - 1][0] + ".app")
            tool = app / "Contents/Resources/startosinstall"
            tool.parent.mkdir(parents=True)
            tool.write_text('#!/bin/bash\necho "$@"\n')
            tool.chmod(0o755)
            script = (
                (media / "install.sh")
                .read_text()
                .replace("/Volumes/", str(root) + "/")
                .replace('cp -R "/$app"', 'cp -R "' + str(root) + '/$app"')
                .replace("stat -f %z", "stat -c %s")
            )
            result = subprocess.run(
                ["bash", "-c", script, "install.sh", "unattended"], text=True, capture_output=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--agreetolicense", result.stdout)
            self.assertEqual("--applicationpath" in result.stdout, i == 1)
            support = root / "Stage/LocalInstaller" / app.name / "Contents/SharedSupport"
            self.assertEqual((support / "InstallESD.dmg").read_bytes(), package.read_bytes())
            payload = plistlib.loads((support / "InstallInfo.plist").read_bytes())[
                "Payload Image Info"
            ]
            self.assertEqual(payload, {"URL": "InstallESD.dmg", "id": "com.apple.dmg.InstallESD"})
            g.run(
                "mdel",
                "-i",
                image,
                "::/IA00",
                "::/IA01",
                "::/install.sh",
                "::/AppleDiagnostics.*",
                "::/InstallInfo.plist",
            )

    def test_independent_file_pins_require_apple_chunks(self):
        for url, record in g.INSTALLERS.items():
            if record.catalogue is not None:
                continue
            pkg = dict(URL=url, Size=record.size, Digest="00" * 20)
            with patch.object(g, "metadata", return_value=b"invalid") as fetch:
                with self.assertRaises(RuntimeError):
                    g.verification_plan(pkg, self.work)
                fetch.assert_called_once_with(url + ".integrityDataV1", self.work)
            with patch.object(g, "metadata", return_value=b"manifest"), patch.object(
                g, "chunk_records", return_value=[(record.size, b"")]
            ):
                expected, _ = g.verification_plan(pkg, self.work)
                self.assertEqual(len(expected), 20)
                self.assertEqual(expected.hex(), record.file_sha1)
            with self.assertRaisesRegex(RuntimeError, "catalogue changed"):
                g.verification_plan(dict(pkg, Digest="00" * 32), self.work)

    def test_apple_only(self):
        self.assertEqual(g.apple_url("http://swcdn.apple.com/a"), "https://swcdn.apple.com/a")
        for url in [
            "https://swcdn.apple.com.example.org/file",
            "file:///root",
            "https://apple.com@bad.org/pkg",
            "https://evilapple.com/a",
        ]:
            with self.assertRaises(RuntimeError):
                g.apple_url(url)

    def test_catalogue(self):
        pkg = {"URL": "http://swcdn.apple.com/a/InstallAssistant.pkg", "Size": 12 * g.GIB}
        items = {
            str(n): {
                "Packages": [dict(pkg, Size=n * g.GIB)],
                "PostDate": n,
                "Distributions": {"English": f"https://swdist.apple.com/{n}"},
            }
            for n in [12, 13, 14]
        }

        def metadata(url, work):
            if url == g.CATALOG:
                return plistlib.dumps({"Products": items})
            return f"<key>macOSProductVersion</key><string>{url[-2:]}.1</string>".encode()

        data = dict(release="6", pool="tank", disk="100")
        with patch.object(g, "metadata", metadata), patch.object(
            g, "stores", return_value={"tank": 120}
        ), patch("builtins.input", side_effect=["", "CREATE"]):
            selected = g.select_package(data, self.work)
        self.assertEqual(selected["Size"], 13 * g.GIB)
        self.assertEqual(data["media"], 18)
        with patch.object(g, "stores", return_value={"tank": 118}), self.assertRaises(RuntimeError):
            g.check_storage(data)

    def test_manifest(self):
        body = b"fixture"
        header = struct.pack("<4sIBBBxQQQ", b"CNKL", 36, 1, 1, 1, 1, 36, 72)
        data = header + struct.pack("<I32s", len(body), hashlib.sha256(body).digest())
        g.verify_chunks(io.BytesIO(body), data)
        for wrong in [body + b"!", body[:-1], b"invalid"]:
            with self.assertRaises(RuntimeError):
                g.verify_chunks(io.BytesIO(wrong), data)

    def test_cache_and_corruption(self):
        body = fixture(b"app")
        pkg = {
            "URL": "https://swcdn.apple.com/InstallAssistant.pkg",
            "Size": len(body),
            "Digest": hashlib.sha256(body).digest(),
        }

        def fetch(*cmd, **kwargs):
            self.assertIn("-C", cmd)
            Path(cmd[-2]).write_bytes(body)

        with patch.object(g, "run", side_effect=fetch) as curl, patch.object(
            g.shutil, "disk_usage"
        ) as usage:
            usage.return_value.free = 100 * g.GIB
            cached = g.installer(pkg, self.work)
            self.assertEqual(g.installer(pkg, self.work), cached)
            self.assertEqual(curl.call_count, 1)
            cached.write_bytes(bytes(len(body)))
            g.installer(pkg, self.work)
            self.assertEqual(curl.call_count, 2)
            pkg["Digest"] = bytes(32)
            with self.assertRaises(RuntimeError):
                g.installer(pkg, self.work)

    def test_media_and_guest_handoff(self):
        self.media_handoff(False)

    def test_startosinstall(self):
        self.media_handoff(True)

    def media_handoff(self, unattended):
        # Exercise a real FAT32 round trip and Bash helper with a stand-in
        # executable and tar archive. macOS uses libarchive to read cpio.
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            info = tarfile.TarInfo("Install macOS Ventura.app/Contents/MacOS/InstallAssistant")
            body = b"#!/bin/bash\necho launched\n"
            info.mode = 0o755
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
            tool = tarfile.TarInfo("Install macOS Ventura.app/Contents/Resources/startosinstall")
            tool.mode = 0o755
            body = b'#!/bin/bash\necho "$@"\n'
            tool.size = len(body)
            archive.addfile(tool, io.BytesIO(body))
        pkg = self.work / "ventura.pkg"
        pkg.write_bytes(fixture(buf.getvalue()))
        pkg.with_suffix(".sha256").write_text(g.file_hash(pkg))
        image = self.work / "fat.raw"
        with image.open("wb") as f:
            f.truncate(128 << 20)
        g.run("mformat", "-i", image, "-F", "::")
        with patch.object(g, "PART_SIZE", 256):
            archive_path = self.work / "app.cpio"
            g.app_archive(pkg, archive_path)
            g.add_installer({"release": "6"}, self.work, image, pkg, archive_path)
            self.assertFalse((self.work / "segment").exists())
        media = self.work / "RECOVERY"
        media.mkdir()
        g.run("mcopy", "-i", image, "::*", media)
        self.assertGreater(len(list(media.glob("IA*"))), 1)
        stage = self.work / "Stage"
        stage.mkdir()
        script = (
            (media / "install.sh")
            .read_text()
            .replace("/Volumes/", str(self.work) + "/")
            .replace("stat -f %z", "stat -c %s")
        )
        args = ["bash", "-c", script, "install.sh"]
        if unattended:
            args.append("unattended")
        result = subprocess.run(args, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        if unattended:
            self.assertIn(f"--volume {self.work}/macOS --agreetolicense", result.stdout)
            self.assertNotIn("launched", result.stdout)
        else:
            self.assertIn("launched", result.stdout)
        (dmg,) = stage.rglob("SharedSupport.dmg")
        self.assertEqual(dmg.read_bytes(), pkg.read_bytes())
        self.assertNotEqual(
            subprocess.run(["bash", "-c", script], capture_output=True).returncode, 0
        )

    def test_direct_url_confirmation(self):
        data = dict(release="6", pool="tank", disk="96")
        url = "http://swcdn.apple.com/a/InstallAssistant.pkg"
        with patch.object(
            g, "run", return_value=f"HTTP/2 200\ncontent-length: {12*g.GIB+1}"
        ) as curl, patch.object(g, "stores", return_value={"tank": 200}), patch(
            "builtins.input", side_effect=[url, "", url, "CREATE"]
        ):
            self.assertIsNone(g.select_package(data, self.work))
            self.assertEqual(
                g.select_package(data, self.work)["URL"],
                "https://swcdn.apple.com/a/InstallAssistant.pkg",
            )
            self.assertEqual(data["media"], 18)
            self.assertEqual(curl.call_count, 2)
            self.assertIn("-sSI", curl.call_args.args)

    def test_catalogue_digest_encodings(self):
        body = fixture(b"ventura")
        pkg = {"URL": "https://swcdn.apple.com/InstallAssistant.pkg", "Size": len(body)}

        def fetch(*cmd, **kw):
            Path(cmd[-2]).write_bytes(body)

        with patch.object(g, "run", side_effect=fetch) as curl, patch.object(
            g.shutil, "disk_usage"
        ) as usage:
            usage.return_value.free = 100 * g.GIB
            for algorithm in (hashlib.sha1, hashlib.sha256):
                h = algorithm(body)
                for value in (h.hexdigest(), h.hexdigest().upper().encode(), h.digest()):
                    pkg["Digest"] = plistlib.loads(plistlib.dumps(value))
                    self.assertEqual(g.installer(pkg, self.work).read_bytes(), body)
            self.assertEqual(curl.call_count, 1)
            pkg["Digest"] = "0" * 40
            with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
                g.installer(pkg, self.work)

    def test_invalid_digest_before_download(self):
        with patch.object(g, "run") as curl:
            for invalid in ("x" * 40, "abc", bytes(45), 40):
                with self.assertRaisesRegex(RuntimeError, "digest"):
                    g.installer({"Digest": invalid}, self.work)
            curl.assert_not_called()

    def test_verification_error_preserves_download_for_retry(self):
        body = fixture(b"ventura")
        pkg = {
            "URL": "https://swcdn.apple.com/InstallAssistant.pkg",
            "Size": len(body),
            "Digest": hashlib.sha1(body).hexdigest(),
        }

        def fetch(*cmd, **kw):
            Path(cmd[-2]).write_bytes(body)

        with patch.object(g, "run", side_effect=fetch) as curl, patch.object(
            g.shutil, "disk_usage"
        ) as usage:
            usage.return_value.free = 100 * g.GIB
            with patch.object(g, "verify_installer", side_effect=OSError), self.assertRaises(
                OSError
            ):
                g.installer(pkg, self.work)
            self.assertEqual(g.installer(pkg, self.work).read_bytes(), body)
            self.assertEqual(curl.call_count, 1)

    def test_disputed_package_requires_catalogue_recheck(self):
        body = fixture(b"ventura")
        pkg = {
            "URL": "https://swcdn.apple.com/InstallAssistant.pkg",
            "Size": len(body),
            "Digest": "0" * 40,
            "IntegrityDataURL": "https://swcdn.apple.com/chunks",
        }
        header = struct.pack("<4sIBBBxQQQ", b"CNKL", 36, 1, 1, 1, 1, 36, 72)
        manifest = header + struct.pack("<I32s", len(body), hashlib.sha256(body).digest())

        def fetch(*cmd, **kwargs):
            Path(cmd[-2]).write_bytes(body)

        with patch.object(g, "run", side_effect=fetch) as curl, patch.object(
            g, "metadata", return_value=manifest
        ), patch.object(g.shutil, "disk_usage") as usage:
            usage.return_value.free = 100 * g.GIB
            with self.assertRaisesRegex(RuntimeError, "Apple chunk hashes passed"):
                g.installer(pkg, self.work)
            self.assertFalse(list(self.work.glob("*.pkg")))
            self.assertEqual(next(self.work.glob("*.unverified")).read_bytes(), body)
            with self.assertRaisesRegex(RuntimeError, "catalogue verification"):
                g.installer(dict(pkg, Digest=None, IntegrityDataURL=None), self.work)
            pkg["Digest"] = hashlib.sha1(body).hexdigest()
            self.assertEqual(g.installer(pkg, self.work).read_bytes(), body)
            self.assertEqual(curl.call_count, 1)

    def test_inconsistent_manifest_stops_before_large_download(self):
        pkg = {
            "URL": "https://swcdn.apple.com/InstallAssistant.pkg",
            "Size": 123,
            "IntegrityDataURL": "https://swcdn.apple.com/chunks",
        }
        header = struct.pack("<4sIBBBxQQQ", b"CNKL", 36, 1, 1, 1, 1, 36, 72)
        manifest = header + struct.pack("<I32s", 122, bytes(32))
        with patch.object(g, "run") as curl, patch.object(
            g, "metadata", return_value=manifest
        ), patch.object(g.shutil, "disk_usage") as usage:
            usage.return_value.free = 100 * g.GIB
            with self.assertRaisesRegex(RuntimeError, "disagree on package size"):
                g.installer(pkg, self.work)
            curl.assert_not_called()

    def test_ventura_manifest_and_file_required(self):
        pkg = dict(
            URL=g.VENTURA_URL, Size=12205110942, Digest="072098c6b951701714537d333f8e7dded6d64390"
        )
        with patch.object(g, "metadata", return_value=bytes(41972)) as metadata, patch.object(
            g, "run"
        ) as curl:
            with self.assertRaisesRegex(RuntimeError, "integrity file changed"):
                g.installer(pkg, self.work)
            metadata.assert_called_once_with(g.VENTURA_URL + ".integrityDataV1", self.work)
            with self.assertRaisesRegex(RuntimeError, "catalogue changed"):
                g.installer(dict(pkg, Digest="1" * 40), self.work)
            curl.assert_not_called()

    def test_ventura_plan_keeps_both_checks(self):
        pkg = dict(
            URL=g.VENTURA_URL, Size=12205110942, Digest=g.INSTALLERS[g.VENTURA_URL].catalogue
        )
        # Synthetic manifest with the observed record count and total byte size.
        header = struct.pack("<4sIBBBxQQQ", b"CNKL", 36, 1, 1, 2, 1164, 36, 41940)
        record = struct.Struct("<I32s")
        manifest = (
            header
            + record.pack(10 << 20, bytes(32)) * 1163
            + record.pack(pkg["Size"] - 1163 * (10 << 20), bytes(32))
            + bytes(32)
        )
        with patch.object(g, "metadata", return_value=manifest), patch.dict(
            g.INSTALLERS,
            {
                g.VENTURA_URL: g.INSTALLERS[g.VENTURA_URL]._replace(
                    manifest_sha1=hashlib.sha1(manifest).hexdigest()
                )
            },
        ):
            expected, checks = g.verification_plan(pkg, self.work)
            self.assertEqual(expected.hex(), "1ddaf5f11f2fafc57168df540b4000a8a5d3be6a")
            self.assertEqual(checks, manifest)
            with self.assertRaisesRegex(g.InvalidPackage, "chunk mismatch"):
                g.verify_chunks(io.BytesIO(b"bad"), checks)

    def test_sequoia_24h350_metadata(self):
        pkg = dict(
            URL=g.SEQUOIA_URL, Size=15653327810, Digest="46cf10e6c3962c2a2fad3458d58fb3bc4192b7c0"
        )
        self.assertEqual(
            hashlib.sha256(pkg["URL"].encode()).hexdigest(),
            "20c742a65d761cfacbabfbb46e8b0a07bd83bd6cbe79300ff66f864230e0156b",
        )
        with patch.object(g, "metadata", return_value=b"fixture") as fetch, patch.object(
            g, "chunk_records", return_value=[(pkg["Size"], bytes(32))]
        ):
            for source in [pkg, dict(pkg, Digest=None)]:
                expected, _ = g.verification_plan(source, self.work)
                self.assertEqual(expected.hex(), "a7241d863f6ef2144cc722870e416879feda0a07")
                fetch.assert_called_with(pkg["URL"] + ".integrityDataV1", self.work)
            for change in [
                dict(Digest="0" * 40),
                dict(Size=1),
                dict(IntegrityDataURL="https://swcdn.apple.com/wrong"),
            ]:
                with self.assertRaises(RuntimeError):
                    g.verification_plan(dict(pkg, **change), self.work)
            self.assertEqual(fetch.call_count, 2)

    def test_retained_sequoia_requires_valid_chunks_before_promotion(self):
        body = fixture(b"sequoia")
        record = g.INSTALLERS[g.SEQUOIA_URL]._replace(
            size=len(body), file_sha1=hashlib.sha1(body).hexdigest()
        )
        pkg = dict(URL=g.SEQUOIA_URL, Size=len(body), Digest=record.catalogue)
        retained = (
            self.work
            / "20c742a65d761cfacbabfbb46e8b0a07bd83bd6cbe79300ff66f864230e0156b.unverified"
        )
        retained.write_bytes(body)
        header = struct.pack("<4sIBBBxQQQ", b"CNKL", 36, 1, 1, 1, 1, 36, 72)

        def manifest(chunk):
            return header + struct.pack("<I32s", len(body), hashlib.sha256(chunk).digest())

        with patch.dict(g.INSTALLERS, {g.SEQUOIA_URL: record}), patch.object(
            g, "run"
        ) as download, patch.object(
            g, "metadata", side_effect=[manifest(b"bad"), manifest(body)]
        ), patch.object(
            g.shutil, "disk_usage"
        ) as usage:
            usage.return_value.free = 100 * g.GIB
            with self.assertRaisesRegex(g.InvalidPackage, "chunk mismatch"):
                g.installer(pkg, self.work)
            self.assertTrue(retained.exists())
            self.assertFalse(retained.with_suffix(".pkg").exists())
            self.assertEqual(g.installer(pkg, self.work).read_bytes(), body)
            self.assertFalse(retained.exists())
            download.assert_not_called()

    def test_verification_reads_package_once(self):
        pieces = [b"one", b"two"]
        header = struct.pack("<4sIBBBxQQQ", b"CNKL", 36, 1, 1, 1, 2, 36, 108)
        manifest = header + b"".join(
            struct.pack("<I32s", len(b), hashlib.sha256(b).digest()) for b in pieces
        )

        class Sequential(io.BytesIO):
            def seek(self, *args):
                raise AssertionError("Unexpected second read")

        body = b"".join(pieces)
        self.assertEqual(
            g.verify_chunks(Sequential(body), manifest, sha1=True),
            (hashlib.sha256(body).hexdigest(), hashlib.sha1(body).digest()),
        )

    def test_stream_fallback_and_short_read(self):
        import errno

        image = self.work / "recovery.raw"
        with image.open("xb") as f:
            f.truncate(128 << 20)
        g.run("mformat", "-i", image, "-F", "::")
        source = self.work / "input"
        source.write_bytes(bytes(range(256)) * 9000)
        with source.open("rb", buffering=0) as stream, patch.object(
            g.os, "sendfile", side_effect=OSError(errno.EINVAL, "unsupported")
        ):
            g.stream_part(stream, source.stat().st_size, image, 0)
            with self.assertRaisesRegex(RuntimeError, "ended"):
                g.stream_part(stream, 1, image, 1)
        g.run("mcopy", "-i", image, "::/IA00", self.work / "output")
        self.assertEqual(source.read_bytes(), (self.work / "output").read_bytes())

    def test_media_size(self):
        self.assertEqual(g.media_size(12 * g.GIB), 13)
        self.assertEqual(g.media_size(1), 3)
        self.assertEqual(g.media_size(16 * g.GIB - 1), 17)

    def test_changed_manifest_does_not_redownload_intact_cache(self):
        url = "https://swcdn.apple.com/a/InstallAssistant.pkg"
        body = fixture(b"cached")
        cached = self.work / (hashlib.sha256(url.encode()).hexdigest() + ".pkg")
        cached.write_bytes(body)
        cached.with_suffix(".sha256").write_text(g.file_hash(cached))
        pkg = dict(URL=url, Size=len(body), IntegrityDataURL=url + ".integrityDataV1")
        manifest = struct.pack(
            "<4sIBBBxQQQI32s", b"CNKL", 36, 1, 1, 1, 1, 36, 72, len(body), bytes(32)
        )
        with patch.object(g, "metadata", return_value=manifest), patch.object(
            g, "run"
        ) as download, patch.object(g.shutil, "disk_usage") as usage:
            usage.return_value.free = 100 * g.GIB
            with self.assertRaisesRegex(g.InvalidPackage, "chunk mismatch"):
                g.installer(pkg, self.work)
            download.assert_not_called()
            self.assertEqual(cached.read_bytes(), body)
