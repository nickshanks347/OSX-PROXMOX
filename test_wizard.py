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
