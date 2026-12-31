import io
import os
import pty
import select
import subprocess
import sys
import termios
import unittest
from unittest.mock import patch

import guest as g


class WizardTests(unittest.TestCase):
    def test_resizing(self):
        with patch.dict(os.environ, {"NO_COLOR": "1"}):
            for width in range(15, 151):
                line = g.meter("Download", 2 * g.GIB, 4707399520, 32 << 20, width)
                self.assertLess(len(line), width)
                self.assertNotIn("\033", line)
                if width >= 91:
                    self.assertIn("ETA", line)
                    self.assertIn("MiB/s", line)

    def test_resume_speed_and_interrupt(self):
        with patch.object(g, "interactive", return_value=True), patch.object(
            g.time, "monotonic", side_effect=[5, 7]
        ), patch("sys.stdout", new_callable=io.StringIO) as out, patch.object(
            g.shutil, "get_terminal_size", return_value=os.terminal_size((110, 24))
        ):
            p = g.Progress("Download", 4 * g.GIB, g.GIB)
            p.update(g.GIB + (32 << 20))
            p.finish(False)
            self.assertIn("16.0 MiB/s", out.getvalue())
            self.assertNotIn("100.0%", out.getvalue())
            self.assertTrue(out.getvalue().endswith("\n"))

    def test_recovery_progress_and_diagnostics(self):
        with patch.object(g, "interactive", return_value=True), patch(
            "sys.stdout", new_callable=io.StringIO
        ) as out:
            with g.recovery_pipe(None) as fd:
                os.write(
                    fd,
                    b"\r1.0/5.0 MB |===| 20.0% downloaded\r5.0/5.0 MB |=====| 100.0% downloaded\nDownload complete!\nERROR: unavailable\n",
                )
            self.assertIn("Recovery", out.getvalue())
            self.assertIn("100.0%", out.getvalue())
            self.assertIn("ERROR: unavailable", out.getvalue())
            self.assertNotIn("===", out.getvalue())

    def test_terminal_session(self):
        # Exercise real canonical/cbreak transitions without any PVE access.
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        initial = termios.tcgetattr(slave)
        termios.tcsetwinsize(slave, (24, 80))
        script = """
import guest as g
g.stores=lambda: {'tank':150}
g.bridges_on_host=lambda:['vmbr0']
g.run=lambda *args:'402'
print(g.wizard('Intel'))
"""
        with subprocess.Popen(
            [sys.executable, "-B", "-c", script],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=dict(os.environ, TERM="xterm"),
        ) as proc:
            try:

                def wait(marker):
                    buf = b""
                    while marker.encode() not in buf:
                        self.assertTrue(select.select([master], [], [], 3)[0], buf)
                        buf += os.read(master, 65536)
                    return buf

                wait("q  Quit")
                os.write(master, b"\033[A")
                self.assertIn("Sonoma", wait("q  Quit").decode())
                os.write(master, b"\r")
                wait("[402]")
                os.write(master, b"b\r")
                wait("q  Quit")
                os.write(master, b"1")
                for marker in (
                    "[402]",
                    "[macOS-High-Sierra]",
                    "q  Quit",
                    "q  Quit",
                    "[8]",
                    "[80]",
                    "q  Quit",
                    "q  Quit",
                    "Unicast MAC [",
                    "q  Quit",
                ):
                    wait(marker)
                    os.write(master, b"\r")
                wait("q  Quit")
                os.write(master, b"1")
                wait("NEXT to continue")
                os.write(master, b"NEXT\r")
                output = wait("'mode': 'FULL'")
                self.assertIn(b"\033[?1049l", output)
                self.assertIn(b"'release': '1'", output)
                self.assertEqual(proc.wait(2), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertEqual(initial, termios.tcgetattr(slave))

    def test_import_progress_preserves_errors(self):
        script = "print('transferred 1 GiB of 2 GiB (50.00%)'); print('disk unavailable');exit(1)"
        with patch("sys.stdout", new_callable=io.StringIO) as output:
            with self.assertRaisesRegex(RuntimeError, "exit 1"):
                g.import_progress([sys.executable, "-c", script])
            self.assertIn("50.0%", output.getvalue())
            self.assertIn("disk unavailable", output.getvalue())
