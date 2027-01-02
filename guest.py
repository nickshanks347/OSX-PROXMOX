#!/usr/bin/python3
"""Create one new Proxmox guest. Python 3.11+, standard library only."""

from contextlib import contextmanager, nullcontext
import json
import socket
import struct
import lzma
import zlib
import xml.etree.ElementTree as ET
import errno
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import plistlib
import re
import secrets
import select
import shutil
import subprocess
import sys
import threading
import termios
import tty
import tempfile
import time
import uuid
from typing import NamedTuple

GIB = 1 << 30
CACHE = Path("/var/cache/osx-proxmox")
BASE = "https://raw.githubusercontent.com/luchina-gabriel/OSX-PROXMOX/576ea00a631b416232f5e04cdf6274e227ad82d7/"
EFI = "EFI/opencore-osx-proxmox-vm.iso"
RECOVERY = "tools/macrecovery/macrecovery.py"
HASHES = {
    EFI: "0972a5627895ceef219c5e534af66634baba3c5d3eeebe66b56dee1d261182aa",
    RECOVERY: "a36a8be248f8185134ba89d16f738305dd60ddbd74ce6df4cfac542f6ac80d45",
}
# Acidanthera OpenCorePkg Utilities/macrecovery/recovery_urls.txt
RELEASES = [
    ("High Sierra", "10.13", "BE088AF8C5EB4FA2", "J803"),
    ("Mojave", "10.14", "7BA5B2DFE22DDD8C", "KXPG"),
    ("Catalina", "10.15", "00BE6ED71E35EB86", None),
    ("Big Sur", "11", "2BD1B31983FE1663", None),
    ("Monterey", "12", "E43C1C25D4880AD6", None),
    ("Ventura", "13", "B4831CEBD52A0C4C", None),
    ("Sonoma", "14", "827FAC58A8FDFA22", None),
    ("Sequoia", "15", "7BA5B2D9E42DDD94", None),
    ("Tahoe", "26", "CFF7D910A743CAAF", None),
]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def amount(n):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.1f} {unit}"
        n /= 1024


def meter(label, done, total, speed, width):
    fraction = min(1, done / total)
    percent = f"{min(99.9, fraction*100) if done < total else 100:5.1f}%"
    details = ""
    if width >= 62:
        details += "  " + amount(done) + " / " + amount(total)
    if speed and width >= 79:
        details += "  " + amount(speed) + "/s"
        if done < total and width >= 91:
            minutes, seconds = divmod(int((total - done) / speed), 60)
            details += f"  ETA {minutes:02}:{seconds:02}"
    label = f"  {label:<10}  "
    length = min(34, width - len(label) - len(details) - len(percent) - 4)
    if length < 4:
        return (label + percent)[: max(0, width - 1)]
    filled = int(length * fraction)
    ink = "1;32" if done == total else "1;36"
    bar = colour(ink, "━" * filled) + colour("2", "─" * (length - filled))
    return label + bar + "  " + colour(ink, percent) + details


class Progress:
    """One transient SSH line, with speed based only on this attempt."""

    def __init__(self, label, total, offset=0):
        self.label, self.total, self.done = label, total, offset
        self.offset = offset
        self.start = time.monotonic()
        self.last = None
        self.enabled = interactive()

    def update(self, done, *, final=False):
        if not self.enabled or (not final and done >= self.total):
            return
        now = time.monotonic()
        if done < self.done:
            self.start, self.offset = now, done
        self.done = done
        if self.last is not None and now - self.last < 0.2:
            return
        self.last = now
        speed = (done - self.offset) / (now - self.start) if now - self.start > 0.5 else 0
        line = meter(self.label, done, self.total, speed, shutil.get_terminal_size().columns)
        print("\r\033[K" + line, end="", flush=True)

    def finish(self, success):
        if self.enabled and success:
            self.last = None
            self.update(self.total, final=True)
        if self.last is not None:
            print(flush=True)


def download(args, path, size, timeout=None):
    """Keep curl's resume, retry and timeout handling. Sample the output file."""

    def received():
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0

    progress = Progress("Download", size, received())
    stop = threading.Event()

    def refresh():
        while not stop.wait(0.25):
            progress.update(received())

    worker = threading.Thread(target=refresh)
    if progress.enabled:
        progress.update(progress.done)
        worker.start()
    success = False
    try:
        run(*args, live=True, timeout=timeout)
        success = received() == size
    finally:
        stop.set()
        if worker.ident is not None:
            worker.join()
        progress.finish(success)


def recovery_output(lines, folder):
    """Replace the pinned helper's fixed-width rows, retaining diagnostics."""
    progress = None
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        match = re.match(r"([\d.]+)/([\d.]+) MB .*% downloaded", line)
        if match and float(match[2]) > 0:
            if progress is None:
                progress = Progress("Recovery", int(float(match[2]) * (1 << 20)))
            progress.update(int(float(match[1]) * (1 << 20)))
            continue
        chunk = re.fullmatch(r"Chunk \d+ \((\d+) bytes\)", line)
        if chunk:
            if progress is None:
                progress = Progress("Verify", (folder / "BaseSystem.dmg").stat().st_size)
            progress.update(progress.done + int(chunk[1]))
            continue
        if progress:
            complete = line in ("Download complete!", "Image verification complete!")
            progress.finish(complete)
            progress = None
            if complete:
                continue
        if line.startswith("Saving ") and " to " in line:
            line = "  ◆  " + Path(line.split(" to ")[-1].removesuffix("...")).name
        print(line, flush=True)
    if progress:
        progress.finish(False)


@contextmanager
def recovery_pipe(folder):
    # Keep subprocess.run's timeout and interrupt handling in the main thread.
    read, write = os.pipe()
    with os.fdopen(read, errors="replace") as lines:
        reader = threading.Thread(target=recovery_output, args=(lines, folder))
        reader.start()
        try:
            yield write
        finally:
            os.close(write)
            reader.join()


def import_progress(args):
    # Only qm create streams long sequences of newline-delimited transfers.
    # Preserve diagnostics and leave stderr attached to the console.
    with subprocess.Popen(args, stdout=subprocess.PIPE, text=True, errors="replace") as process:
        active = False
        for line in process.stdout:
            match = re.match(r"transferred (.+) \((\d+(?:\.\d+)?)%\)\s*$", line)
            if match:
                n = min(20, int(float(match[2]) / 5))
                bar = colour("36", "━" * n) + colour("2", "─" * (20 - n))
                print(f"\r\033[K  {bar}  {float(match[2]):5.1f}%  {match[1]}", end="", flush=True)
                active = True
            else:
                print(("\n" if active else "") + line, end="", flush=True)
                active = False
        if active:
            print()
        require(process.wait() == 0, f"qm create failed (exit {process.returncode})")
    return ""


def run(*args, live=False, cwd=None, timeout=180):
    logging.getLogger(__name__).info(
        "%s", " ".join(map(str, args)) if "-c" not in args else "macrecovery " + " ".join(args[5:])
    )
    if args[:2] == ("qm", "create") and live and timeout is None and interactive():
        return import_progress(args)
    output = nullcontext(None if live else subprocess.PIPE)
    if live and HELPER in args and interactive():
        output = recovery_pipe(cwd)
    with output as stdout:
        result = subprocess.run(args, cwd=cwd, text=True, timeout=timeout, stdout=stdout)
    if result.returncode:
        raise RuntimeError(f"{args[0]} {args[1]} failed (exit {result.returncode})")
    return (result.stdout or "").strip()


def preflight():
    require(os.geteuid() == 0 and sys.stdin.isatty(), "Run interactively as root on Proxmox.")
    for tool in ("pveversion", "pvesh", "pvesm", "qm", "curl"):
        require(shutil.which(tool), f"Missing command: {tool}")
    version = run("pveversion")
    require(re.match(r"pve-manager/[89]\.", version), f"Expected PVE 8 or 9, found {version}")
    cpu = Path("/proc/cpuinfo").read_text().split("\n\n")[0]
    vendor = "Intel" if "GenuineIntel" in cpu else "AMD" if "AuthenticAMD" in cpu else None
    require(vendor and Path("/dev/kvm").is_char_device(), "Intel or AMD with KVM required.")
    require(
        {"avx2", "sse4_2", "constant_tsc"} <= set(cpu.split()),
        "Need AVX2, SSE4.2 and constant TSC.",
    )
    print(f"\n  OSX-PROXMOX   /   {vendor}   /   {version}")
    msr = Path("/sys/module/kvm/parameters/ignore_msrs")
    if not msr.exists() or msr.read_text().strip() != "Y":
        print("Warning: KVM may reject guest MSRs. No host settings will change.")
    return vendor


def stores():
    rows = run("pvesm", "status", "--content", "images").splitlines()
    return {
        r[0]: int(r[5]) // 1048576
        for r in map(str.split, rows)
        if len(r) >= 6 and r[2] == "active" and r[5].isdigit()
    }


def available(vmid):
    run("pvesh", "get", "/cluster/nextid", "--vmid", vmid)


def number(low, high):
    return lambda s: re.fullmatch("[1-9][0-9]{0,8}", s) and low <= int(s) <= high


def valid_mac(value):
    return (
        re.fullmatch(r"[\da-fA-F]{2}(:[\da-fA-F]{2}){5}", value, re.ASCII)
        and not int(value[:2], 16) & 1
        and int(value.replace(":", ""), 16)
    )


def bridges_on_host():
    return sorted(p.parent.name for p in Path("/sys/class/net").glob("*/bridge"))


def interactive():
    return (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and os.getenv("TERM", "dumb") != "dumb"
        and shutil.get_terminal_size().columns >= 56
        and shutil.get_terminal_size().lines >= 20
    )


def colour(code, text):
    return text if "NO_COLOR" in os.environ or not interactive() else f"\033[{code}m{text}\033[0m"


def keypress(fd):
    key = os.read(fd, 1)
    if key in (b"", b"\x04"):
        raise EOFError
    if key == b"\033":
        for _ in range(8):
            if not select.select([fd], [], [], 0.08)[0]:
                break
            key += os.read(fd, 1)
            if len(key) >= 3 and key[-1] >= 64:
                break
        return {b"\033[A": "up", b"\033[B": "down", b"\033[D": "b", b"\033": "b"}.get(key, "")
    return key.decode("ascii", "ignore")


def panel(vendor, title, rows, current, note, footer):
    width = min(shutil.get_terminal_size().columns - 5, 74)

    def line(value, code="0"):
        clean = "".join(c if c.isprintable() else "?" for c in value)
        return "  " + colour(code, clean[:width])

    lines = [
        line("◆  OSX-PROXMOX" + f"Proxmox VE  /  {vendor}".rjust(width - 14), "1;36"),
        line("─" * width, "36"),
        line(title, "1"),
        "",
    ]
    for i, (label, description) in enumerate(rows):
        active = current == i
        value = (" ❯ " if active else "   ") + f"{label:<19}  {description}"
        lines.append(line(value.ljust(width), "1;7;36" if active else "0"))
    lines += ["", line(note, "33"), line(footer, "36")]
    print("\033[H" + "\033[K\n".join(lines) + "\033[J", end="", flush=True)


def choose(vendor, title, options, default, note):
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    current = next((i for i, item in enumerate(options) if item[0] == default), 0)
    try:
        tty.setcbreak(fd)
        print("\033[?25l", end="")
        while True:
            height = max(1, shutil.get_terminal_size().lines - 8)
            first = max(0, current - height + 1)
            rows = [(f"{i+1:2}  {label}", hint) for i, (_, label, hint) in enumerate(options)]
            panel(
                vendor,
                title,
                rows[first : first + height],
                current - first,
                note,
                "↑ ↓  Move    Enter  Select    b  Back    q  Quit",
            )
            key = keypress(fd)
            if key in ("q", "b"):
                return key
            if key in ("\n", "\r"):
                return options[current][0]
            if key in ("up", "down"):
                current = (current + (1 if key == "down" else -1)) % len(options)
            if len(options) <= 9 and key.isdigit() and 1 <= int(key) <= len(options):
                return options[int(key) - 1][0]
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        print("\033[?25h", end="", flush=True)


def wizard(vendor):
    styled = interactive()
    if styled:
        print("\033[?1049h\033[2J", end="", flush=True)
    try:
        data = configure(vendor, styled)
    finally:
        if styled:
            print("\033[?1049l", end="", flush=True)
    if styled and data:
        print(
            f"\n  {data.get('mode','DIY')}  •  {data['name']}  •  VM {data['id']}  •  {data['pool']}  •  {data['disk']} GiB"
        )
    return data


def configure(vendor, styled):
    pools = stores()
    bridges = bridges_on_host()
    require(pools and bridges, "Need active VM image storage and a Linux bridge.")
    require(max(pools.values()) >= 68, "Need at least 68 GiB available on one storage.")
    nextid = run("pvesh", "get", "/cluster/nextid")
    mac = "02:" + secrets.token_bytes(5).hex(":").upper()
    menus = {
        "release": [(str(i), n, "macOS " + v) for i, (n, v, *_) in enumerate(RELEASES, 1)],
        "pool": [(p, p, f"{v} GiB free") for p, v in pools.items()],
        "cores": [(n, n + " cores", "Default" if n == "4" else "") for n in ("2", "4", "8")],
        "bridge": [(p, p, "Linux bridge") for p in bridges],
        "start": [
            ("n", "Leave stopped", "FULL always starts the VM"),
            ("y", "Start guest", "After creation"),
        ],
    }
    notice = ""
    if not styled:
        print("\n  Enter accepts defaults   •   b back   •   q quit")
        for i, (name, version, *_) in enumerate(RELEASES, 1):
            print(f"  {i}   {name:<13} {version}")
        print("  Free GiB:", "   ".join(f"{k} ({v})" for k, v in pools.items()))
    data = {}
    step = 0
    while True:
        release = int(data.get("release", "8"))
        name = RELEASES[release - 1][0].replace(" ", "-")
        pool = data.get("pool", max(pools, key=pools.get))
        fields = [
            ("release", "Release", "8", number(1, len(RELEASES))),
            ("id", "Cluster VMID", nextid, number(100, 999999999)),
            (
                "name",
                "VM name",
                "macOS-" + name,
                lambda s: re.fullmatch("[A-Za-z][A-Za-z0-9-]{0,61}[A-Za-z0-9]?", s)
                and not s.endswith("-"),
            ),
            ("pool", "Storage", pool, pools.__contains__),
            ("cores", "Cores (2/4/8)", "4", ("2", "4", "8").__contains__),
            ("ram", "Memory GiB (4–128)", "8", number(4, 128)),
            (
                "disk",
                f"Target GiB (64–{pools[pool]-4})",
                str(min(80, pools[pool] - 4)),
                number(64, pools[pool] - 4),
            ),
            (
                "target",
                "Controller (sata1 recommended, virtio0 experimental from Catalina)",
                "sata1",
                lambda s: s == "sata1" or (release >= 3 and s == "virtio0"),
            ),
            (
                "bridge",
                "Bridge (" + ", ".join(bridges) + ")",
                "vmbr0" if "vmbr0" in bridges else bridges[0],
                bridges.__contains__,
            ),
            ("mac", "Unicast MAC", mac, valid_mac),
            ("start", "Start after creation (y/n)", "n", ("y", "n").__contains__),
        ]
        if step == len(fields):
            modes = [
                ("FULL", "FULL", "Automate guest setup • SATA"),
                ("ASSISTED", "ASSISTED", "One command in Recovery"),
                ("MANUAL", "MANUAL", "Local installer • Disk Utility"),
                ("DIY", "DIY", "Internet Recovery"),
            ]
            if styled:
                if data["target"] != "sata1":
                    modes = modes[2:]
                    notice = "VirtIO supports manual setup only. Use SATA for FULL."
                answer = choose(
                    vendor,
                    "Installation  /  " + name,
                    modes,
                    "DIY",
                    notice or "FULL starts the VM and prepares its new disk.",
                )
                if answer == "q":
                    return None
                if answer != "b":
                    rows = [
                        ("Release", name + "  /  " + answer),
                        ("Guest", data["id"] + "  " + data["name"]),
                        ("Compute", data["cores"] + " cores   " + data["ram"] + " GiB RAM"),
                        ("Storage", pool),
                        ("Target", data["target"] + "   " + data["disk"] + " GiB"),
                        ("Boot media", "sata0 OpenCore   sata2 Recovery"),
                        ("Network", data["bridge"] + "   " + data["mac"]),
                        ("Start VM", "Yes" if answer == "FULL" or data["start"] == "y" else "No"),
                    ]
                    panel(
                        vendor,
                        "Review your guest",
                        rows,
                        None,
                        "Check free memory and MAC uniqueness.",
                        "Apple + GitHub   /var/cache/osx-proxmox",
                    )
                    print("\n  Temporary mtools if needed.")
                    token = "CREATE" if answer == "DIY" else "NEXT"
                    reply = input(f"  {token} to continue, b back, Enter cancels › ").strip()
                    if reply == "b":
                        continue
                    if reply != token:
                        return None
            else:
                print(
                    f"\n  {name} / {vendor} / VM {data['id']} / {data['name']}\n"
                    f"  {data['cores']} cores / {data['ram']} GiB RAM / {data['bridge']} / {data['mac']}\n"
                    f"  {pool}: sata0 OpenCore + sata2 Recovery + EFI vars + {data['target']} {data['disk']} GiB\n"
                    f"  Start: {data['start']} / GitHub + Apple downloads / cache {CACHE}\n"
                    "  Temporary mtools if missing. Check memory headroom and MAC uniqueness."
                )
                print(
                    "  FULL      Start VM + automate Recovery (experimental, SATA)\n"
                    "  ASSISTED  Run one command in Recovery (SATA)\n"
                    "  MANUAL    Local installer with manual Disk Utility setup"
                )
                answer = (
                    input("  DIY or CREATE → Internet Recovery, b to edit, Enter to cancel › ")
                    .strip()
                    .upper()
                )
            notice = ""
            if answer in ("FULL", "ASSISTED", "MANUAL"):
                if answer != "MANUAL" and data["target"] != "sata1":
                    notice = "Select sata1 for automation or use MANUAL."
                    print(notice)
                    continue
                data.update(full=True, mode=answer)
                return data
            if answer in ("DIY", "CREATE"):
                return data
            if answer != "b":
                return None
            step -= 1
            continue
        key, label, default, valid = fields[step]
        default = data.get(key, default)
        menus["target"] = [("sata1", "SATA", "Recommended • all modes")]
        if release >= 3:
            menus["target"].append(("virtio0", "VirtIO", "Experimental • DIY or MANUAL"))
        title = f"{step+1:02} / {len(fields)}    " + {
            "target": "Disk controller",
            "bridge": "Network bridge",
        }.get(key, label)
        if styled and key in menus:
            value = choose(
                vendor,
                title,
                menus[key],
                default,
                notice
                or (
                    "Press a number to select a row."
                    if len(menus[key]) <= 9
                    else "Use the arrows to scroll."
                ),
            )
        elif styled:
            rows = [
                (k.title(), RELEASES[int(v) - 1][0] if k == "release" else v)
                for k, v in list(data.items())[:step]
            ]
            panel(
                vendor,
                title,
                rows,
                None,
                notice or "Type a value or accept the default.",
                "Enter  Accept    b  Back    q  Quit",
            )
            value = input(f"\n  {label} [{default}] › ").strip() or default
        else:
            value = input(f"  {step+1:02}  {label} [{default}] › ").strip() or default
        notice = ""
        if value == "q":
            return None
        if value == "b":
            step = max(0, step - 1)
            continue
        if not valid(value) or (key == "pool" and pools[value] < 68):
            notice = "Invalid choice or insufficient space. Try again."
            print(notice)
            continue
        if key == "id":
            try:
                available(value)
            except RuntimeError:
                notice = "ID unavailable or cluster check failed."
                print(notice)
                continue
        if key == "release" and value != data.get(key):
            data.pop("name", None)
        data[key] = value
        step += 1


def mtools(work):
    if all(shutil.which(t) for t in ("mcopy", "mformat")):
        return
    print("Extracting temporary mtools from configured Debian package indexes…")
    run("apt-get", "download", "mtools", cwd=work, live=True)
    (package,) = work.glob("mtools_*.deb")
    run("dpkg-deb", "-x", package, work / "tools")
    os.environ["PATH"] = str(work / "tools/usr/bin") + ":" + os.environ["PATH"]
    run("mcopy", "-V")


def matches(path, expected):
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected


def resource(key, work):
    digest = HASHES[key]
    cached = CACHE / digest
    if matches(cached, digest):
        return cached
    local = Path(globals().get("__file__", ".")).resolve().parent / key
    dest = work / digest
    if globals().get("__file__") and Path(__file__).name == "guest.py" and local.is_file():
        shutil.copyfile(local, dest)
        require(matches(dest, digest), f"Local SHA-256 mismatch: {key}")
        return dest
    print(f"  ↓  {Path(key).name}…", flush=True)
    download(
        (
            "curl",
            "-q",
            "-fL",
            "--proto",
            "=https",
            "--retry",
            "3",
            "--connect-timeout",
            "20",
            "--max-time",
            "600",
            "-sS",
            BASE + key,
            "-o",
            dest,
        ),
        dest,
        100663296 if key == EFI else 20210,
        timeout=2500,
    )
    require(matches(dest, digest), f"SHA-256 mismatch: {key}")
    dest.replace(cached)
    return cached


# Apple's legacy discovery endpoint uses HTTP. Confine urllib requests including
# redirects to Apple and require the pinned helper's signed chunklist validation.
HELPER = """
import resource, runpy, socket, sys, urllib.parse
resource.setrlimit(resource.RLIMIT_FSIZE, (2600 << 20, 2600 << 20))
socket.setdefaulttimeout(60)
def guard(event, args):
    if event == 'urllib.Request':
        url = urllib.parse.urlsplit(args[0])
        if (url.scheme not in ('http','https') or not url.hostname.endswith('.apple.com')
                or url.username or url.port):
            raise ValueError('Unexpected Apple download location')
sys.addaudithook(guard)
sys.argv.pop(0)
helper = runpy.run_path(sys.argv[0])
if len(sys.argv) == 1:
    helper['verify_image']('BaseSystem.dmg', 'BaseSystem.chunklist')
else:
    sys.exit(helper['main']())
"""


def recovery(release, work):
    name, version, board, code = RELEASES[release - 1]
    helper = resource(RECOVERY, work)
    cmd = [sys.executable, "-I", "-c", HELPER, helper]
    cached = CACHE / ("recovery-" + version)
    if cached.is_dir():
        print("Checking cached Recovery…")
        try:
            run(*cmd, cwd=cached, live=True)
            return cached
        except (RuntimeError, subprocess.TimeoutExpired):
            print("Invalid cached Recovery. Fetching a verified replacement.")
    download = work / "download"
    download.mkdir()
    mlb = "00000000000" + (code or "0000") + "00"
    args = ["-b", "Mac-" + board, "-m", mlb, "-o", ".", "-n", "BaseSystem", "download"]
    if name == "Tahoe":
        args.extend(["-os", "latest"])
    for attempt in range(3):
        print(f"Apple Recovery • {name} • attempt {attempt+1}/3", flush=True)
        try:
            run(*cmd, *args, cwd=download, live=True, timeout=3600)
            break
        except (RuntimeError, subprocess.TimeoutExpired):
            if attempt == 2:
                raise
            time.sleep(2**attempt)
    cached.mkdir(exist_ok=True)
    for suffix in ("dmg", "chunklist"):
        file = download / ("BaseSystem." + suffix)
        file.replace(cached / file.name)
    return cached


def personalize(image, work, release, mac):
    drive = str(image) + "@@512"  # upstream MBR, first partition starts at LBA 1
    path = "::/EFI/OC/config.plist"
    cfg = work / "config.plist"
    run("mcopy", "-i", drive, path, cfg)
    config = plistlib.loads(cfg.read_bytes())
    generic = config["PlatformInfo"]["Generic"]
    # Synthetic local identifiers only. Never reuse the template's identity.
    legacy = release <= 2
    generic.update(
        SystemProductName="iMacPro1,1" if legacy else "MacPro7,1",
        SystemSerialNumber=secrets.token_hex(4).upper() + ("HX87" if legacy else "P7QM"),
        MLB=secrets.token_hex(9)[:17].upper(),
        SystemUUID=str(uuid.uuid4()).upper(),
        ROM=bytes.fromhex(mac.replace(":", "")),
    )
    cfg.write_bytes(plistlib.dumps(config, sort_keys=False))
    run("mcopy", "-o", "-i", drive, cfg, path)


PART_SIZE = 2 * GIB
CATALOG = (
    "https://swscan.apple.com/content/catalogs/others/index-26-15-14-13-12-10.16-10.15-"
    "10.14-10.13-10.12-10.11-10.10-10.9-mountainlion-lion-snowleopard-leopard.merged-1.sucatalog"
)
CURL = ("curl", "-q", "-f", "--proto", "=https", "--connect-timeout", "20", "--retry", "3")


def apple_url(url):
    require(
        re.fullmatch(r"https?://[a-z0-9.-]+\.apple\.com/[a-zA-Z0-9_./%+-]+", url),
        "Expected a direct Apple CDN URL without credentials or query string.",
    )
    return url.replace("http://", "https://", 1)


def metadata(url, work):
    path = work / "metadata"
    run(*CURL, "-sS", "--max-filesize", str(64 << 20), "-o", path, apple_url(url))
    return path.read_bytes()


LEGACY_FILES = (
    "BaseSystem.dmg",
    "BaseSystem.chunklist",
    "AppleDiagnostics.dmg",
    "AppleDiagnostics.chunklist",
    "InstallInfo.plist",
)
ESD = "InstallESDDmg.pkg"


def catalogue_package(major, work):
    print("Checking the Apple software update catalogue…", flush=True)
    try:
        products = plistlib.loads(metadata(CATALOG, work))["Products"]
    except (RuntimeError, plistlib.InvalidFileException, KeyError) as error:
        raise RuntimeError(
            "Apple catalogue unavailable. Retry or use DIY Internet Recovery."
        ) from error
    for product in sorted(products.values(), key=lambda p: p["PostDate"], reverse=True):
        items = product.get("Packages", [])
        pkg = next((p for p in items if p.get("URL", "").endswith("/InstallAssistant.pkg")), None)
        if major.startswith("10."):
            files = {p["URL"].rsplit("/", 1)[-1]: p for p in items if p.get("URL")}
            pkg = None
            if all(name in files for name in (*LEGACY_FILES, ESD)):
                pkg = dict(files[ESD], support={name: files[name] for name in LEGACY_FILES})
        if not pkg:
            continue
        dist = product.get("Distributions", {})
        url = dist.get("English") or dist.get("en")
        if not url:
            continue
        try:
            xml = metadata(url, work)
        except RuntimeError:
            continue
        match = re.search(
            rb"<key>(?:macOSProductVersion|VERSION)</key>\s*<string>([0-9.]+)</string>", xml
        )
        if match and (match[1].decode() + ".").startswith(major + "."):
            print("Selected macOS", match[1].decode())
            return pkg
    if major.startswith("10."):
        raise RuntimeError(
            "No complete Apple product for " + major + ". Try DIY Internet Recovery."
        )
    raise RuntimeError(
        "No matching full installer. Retry with a direct Apple URL or Internet Recovery."
    )


def select_package(data, work):
    name, major, *_ = RELEASES[int(data["release"]) - 1]
    url = (
        ""
        if major.startswith("10.")
        else input(
            f"  Apple InstallAssistant.pkg URL for {name} [Enter for Apple catalogue, q cancels] › "
        ).strip()
    )
    if url == "q":
        return None
    if url:
        url = apple_url(url)
        require(url.endswith("/InstallAssistant.pkg"), "Expected InstallAssistant.pkg")
        header = run(*CURL, "-sSI", url)
        size = re.search(r"(?im)^content-length:\s*(\d+)", header)
        require(size, "Apple did not provide a package size.")
        pkg = {"URL": url, "Size": int(size[1])}
    else:
        pkg = catalogue_package(major, work)
    pkg["URL"] = apple_url(pkg["URL"])
    size = pkg["Size"]
    for filename, item in pkg.get("support", {}).items():
        item["URL"] = apple_url(item["URL"])
        require(
            0 < item["Size"] < (3 * GIB if filename.endswith(".dmg") else 16 << 20),
            "Unexpected " + filename + " size.",
        )
        size += item["Size"]
    require(GIB < pkg["Size"] <= size <= 30 * GIB, "Unexpected installer size.")
    data["media"] = 5 + (size + GIB - 1) // GIB
    check_storage(data)
    print(colour("1;36", f"\n  ◆  {name}   /   Local installation"))
    print(f"  {size/GIB:.2f} GiB download   •   up to {data['media']} GiB on sata2")
    print("  " + pkg["URL"])
    if data.get("mode") in ("FULL", "ASSISTED"):
        print(
            "  Automatic guest disk preparation and installation. Keep the console idle in FULL mode."
        )
    else:
        print("  Requires a separate Stage volume in the guest and a Recovery Terminal command.")
    print(
        "  macOS and Stage share target space. Allow at least 96 GiB on the target for recent versions."
    )
    print(f"  Allow {2*size/GIB+10:.1f} GiB free in {CACHE} for a first download.")
    if data.get("mode") in ("FULL", "ASSISTED"):
        if data["mode"] == "FULL":
            print("  FULL starts the VM now, even if you previously selected n.")
            data["start"] = "y"
        print(
            f"  {data['mode']} will erase only VM {data['id']}'s newly marked {data['disk']} GiB SATA target, "
            "create macOS + Stage and run startosinstall --agreetolicense.\n"
            "  Review the Apple software licence at https://www.apple.com/legal/sla/ before accepting."
        )
        if input("  Type AGREE to accept the licence and authorize guest formatting › ") != "AGREE":
            return None
    return pkg if input("  Type CREATE to download and create the VM › ") == "CREATE" else None


def chunk_records(manifest):
    record = struct.Struct("<I32s")
    # IntegrityDataURL is delivered over authenticated HTTPS. Validate each
    # Apple CNKL record against the package, without trusting its chunk sizes.
    require(len(manifest) >= 36, "Truncated Apple integrity header.")
    magic, header, version, method, _, count, offset, end = struct.unpack_from(
        "<4sIBBBxQQQ", manifest
    )
    require(
        (magic, header, version, method, offset) == (b"CNKL", 36, 1, 1, 36)
        and count
        and end == offset + record.size * count <= len(manifest),
        "Invalid Apple integrity data.",
    )
    for pos in range(offset, end, record.size):
        length, digest = record.unpack_from(manifest, pos)
        require(0 < length <= 64 << 20, "Unexpected Apple chunk size.")
        yield length, digest


def verified_blocks(stream, manifest):
    if manifest is None:
        yield from iter(lambda: stream.read(4 << 20), b"")
        return
    for length, digest in chunk_records(manifest):
        part = stream.read(length)
        if len(part) != length or hashlib.sha256(part).digest() != digest:
            raise InvalidPackage("Apple chunk mismatch.")
        yield part
    require(not stream.read(1), "Extra data after final Apple chunk.")


class Member(NamedTuple):
    start: int
    end: int
    name: str
    algorithm: str
    digest: bytes


def catalogue_members(stream, size, expected, asset):
    """Recognize an Apple XAR TOC digest before treating it as a file digest."""
    stream.seek(0)
    magic, header, version, packed, raw, kind = struct.unpack(">4sHHQQI", stream.read(28))
    if magic != b"xar!" or header != 28 or version != 1 or kind not in (1, 3):
        return None
    if not (0 < packed <= 16 << 20 and 0 < raw <= 16 << 20):
        return None
    compressed = stream.read(packed)
    algorithm = {1: "sha1", 3: "sha256"}[kind]
    actual = hashlib.new(algorithm, compressed).digest()
    if actual != expected:
        return None
    decoder = zlib.decompressobj()
    xml = decoder.decompress(compressed, raw + 1)
    require(decoder.eof and not decoder.unused_data and len(xml) == raw, "Invalid XAR table.")
    toc = ET.fromstring(xml).find("toc")
    require(
        toc is not None
        and toc.findtext("checksum/offset") == "0"
        and toc.findtext("checksum/size") == str(len(actual))
        and toc.find("checksum").get("style") == algorithm
        and stream.read(len(actual)) == actual,
        "XAR table checksum mismatch.",
    )
    heap = header + packed
    members = []
    for node in toc.iter("file"):
        data = node.find("data")
        if data is None:
            require(node.findtext("type") == "directory", "Missing XAR member data.")
            continue
        checksum = data.find("archived-checksum")
        require(
            checksum is not None and checksum.get("style") in ("sha1", "sha256"),
            "Missing or unsupported XAR member checksum.",
        )
        start = heap + int(data.findtext("offset"))
        end = start + int(data.findtext("length"))
        digest = package_digest(checksum.text)
        require(
            digest and len(digest) == hashlib.new(checksum.get("style")).digest_size,
            "Invalid XAR member digest.",
        )
        members.append(Member(start, end, node.findtext("name"), checksum.get("style"), digest))
    primary = "InstallESD.dmg" if asset == ESD else "Payload"
    require(sum(m.name == primary for m in members) == 1, "Missing or ambiguous XAR payload.")
    cursor = heap + len(actual)
    for member in sorted(members):
        require(cursor <= member.start < member.end <= size, "Invalid XAR member range.")
        if asset == ESD and member.name == primary:
            require(member.end - member.start > size // 2, "Unexpected InstallESD size.")
        cursor = member.end
    print(f"     Apple catalogue matches the XAR table • {len(members)} files", flush=True)
    return actual, sorted(members, reverse=True)


def verify_chunks(stream, manifest, *, sha1=False, members=None, progress=None):
    """Hash file, Apple chunks and authenticated XAR ranges in one pass."""
    full = hashlib.sha256()
    legacy = hashlib.sha1() if sha1 else None
    offset = 0
    current = None
    for part in verified_blocks(stream, manifest):
        full.update(part)
        if legacy is not None:
            legacy.update(part)
        limit = offset + len(part)
        while members and members[-1].start < limit:
            member = members[-1]
            if current is None:
                current = hashlib.new(member.algorithm)
            current.update(memoryview(part)[max(0, member.start - offset) : member.end - offset])
            if member.end > limit:
                break
            if current.digest() != member.digest:
                raise InvalidPackage(f"XAR checksum mismatch for {member.name}.")
            members.pop()
            current = None
        offset = limit
        if progress:
            progress.update(offset)
    require(not members, "Truncated XAR payload.")
    return full.hexdigest(), (legacy or full).digest()


def verify_installer(path, size, manifest, expected, asset="InstallAssistant.pkg"):
    require(path.stat().st_size == size, "Incomplete installer.")
    with path.open("rb") as f:
        if asset == "InstallAssistant.pkg" and f.read(4) != b"xar!":
            raise InvalidPackage("Expected an Apple XAR package.")
        table = None
        if asset in ("InstallAssistant.pkg", ESD):
            f.seek(-512, 2)
            if f.read(4) != b"koly":
                raise InvalidPackage("Missing pkgdmg trailer.")
            if expected and (asset == ESD or manifest is not None):
                table = catalogue_members(f, size, expected, asset)
        f.seek(0)
        progress = Progress("Verify", size)
        success = False
        try:
            digest, actual = verify_chunks(
                f,
                manifest,
                sha1=not table and expected is not None and len(expected) == 20,
                members=table[1] if table else None,
                progress=progress,
            )
            if table:
                actual = table[0]
            success = expected is None or actual == expected
            return digest, actual
        finally:
            progress.finish(success)


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def package_digest(value):
    """Apple catalogues can encode the package hash as plist data or hex."""
    if value is None:
        return None
    if isinstance(value, bytes) and len(value) in (20, 32):
        return value
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            raise RuntimeError("Unsupported binary Apple package digest.") from None
    if isinstance(value, str) and re.fullmatch(
        r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", value.strip()
    ):
        return bytes.fromhex(value.strip())
    raise RuntimeError("Invalid Apple package digest. Expected SHA-1 or SHA-256 in binary or hex.")


class InstallerRecord(NamedTuple):
    release: str
    size: int
    catalogue: str | None
    file_sha1: str
    manifest_sha1: str | None = None


# Some catalogue Digest fields differ from the package SHA-1. Only match
# exact Apple assets with independent whole-file records (AppleDB, README).
VENTURA_URL = (
    "https://swcdn.apple.com/content/downloads/09/46/093-22004-A_QNZEDC334I/"
    "phigx2zvoggml6sh79my4y51fnvgy8hix4/InstallAssistant.pkg"
)
SEQUOIA_URL = (
    "https://swcdn.apple.com/content/downloads/22/47/142-82567-A_VLNBW2YORC/"
    "8j0gj24j4tvu2yj5flu5uw1989rs4i4yjc/InstallAssistant.pkg"
)
INSTALLERS = {
    "https://swcdn.apple.com/content/downloads/62/53/012-90253-A_05NBWHTA4J/wk1on4mznvduz1jbd0javp5p1zid5z5uvn/InstallAssistant.pkg": InstallerRecord(
        "macOS 11.7.1 (20G918)", 12410109410, None, "a4b29ef08f011951ee88544d1e2f4f2829c74a42"
    ),
    "https://swcdn.apple.com/content/downloads/34/21/062-40406-A_GZQ27OUQER/ggclib72ow1omcvfexvp84bc9x5ei5tyqu/InstallAssistant.pkg": InstallerRecord(
        "macOS 12.7.6 (21H1320)", 12409187001, None, "c6c739887291bb4ac38f62e98a783ea078c7a529"
    ),
    "https://swcdn.apple.com/content/downloads/40/12/140-75436-A_GB8UWVHS9N/5xfegq6xrfx5iewmc26aruzvv4ykpubijg/InstallAssistant.pkg": InstallerRecord(
        "macOS 14.8.8 (23J620)", 13654004934, None, "731d86e52367f2eaa388b4f1535799d28b836cdd"
    ),
    "https://swcdn.apple.com/content/downloads/13/30/140-88558-A_TN3FIE7J63/p61cqj3ktmcqilz3q64ls4ekp1os9c8qbp/InstallAssistant.pkg": InstallerRecord(
        "macOS 14.8.9 (23J631)", 13654790295, None, "a8b796d408b5b3870be14161b43042b8bfca40f9"
    ),
    "https://swcdn.apple.com/content/downloads/57/63/142-25748-A_9TJ4EWAV9X/kai6jx18zkb0vhaxe8wss69i17hx7furqv/InstallAssistant.pkg": InstallerRecord(
        "macOS 14.8.10 (23J643)", 13653261174, None, "dfc9b187532b7943c55137ae56198260f0f40efa"
    ),
    "https://swcdn.apple.com/content/downloads/02/21/142-54128-A_OWMUBNYT6S/xlorkwl2msc8dgn34ayr8dk2jm8xka68z3/InstallAssistant.pkg": InstallerRecord(
        "macOS 26.7.3 (25G342)", 18388869343, None, "549e175e2887896b0ca1a11f42ceb4faca8c1a14"
    ),
    "https://swcdn.apple.com/content/downloads/41/14/142-74223-A_H5G5MXYK6W/pda2h5x998ukm40i2pciefgiko6caf3llw/InstallAssistant.pkg": InstallerRecord(
        "macOS 26.7.4 (25G429)", 18391199226, None, "6d277f463440f8f9ada00c6d5a3959074df686c5"
    ),
    "https://swcdn.apple.com/content/downloads/56/25/142-76409-A_12GDBACTIY/h1z8je5npxmtjlll9qr3pnc4gsm5b6dnmf/InstallAssistant.pkg": InstallerRecord(
        "macOS 26.7.5 (25G450)", 18389700804, None, "3e210b9babcc5d9f35e5726d303749a150862073"
    ),
    VENTURA_URL: InstallerRecord(
        "Ventura 13.7.8 (22H730)",
        12205110942,
        "072098c6b951701714537d333f8e7dded6d64390",
        "1ddaf5f11f2fafc57168df540b4000a8a5d3be6a",
        "0dc86b61e1f9b117b9a733c98c98c3845f6a36e1",
    ),
    SEQUOIA_URL: InstallerRecord(
        "Sequoia 15.8.5 (24H350)",
        15653327810,
        "46cf10e6c3962c2a2fad3458d58fb3bc4192b7c0",
        "a7241d863f6ef2144cc722870e416879feda0a07",
    ),
}


def verification_plan(pkg, work):
    expected = package_digest(pkg.get("Digest"))
    url = pkg.get("IntegrityDataURL")
    record = INSTALLERS.get(pkg["URL"])
    if record:
        # A missing catalogue pin means the exact asset uses AppleDB SHA-1
        # plus all Apple SHA-256 chunks. Never substitute for a SHA-256 digest.
        require(pkg["Size"] == record.size, f"Unexpected {record.release} package size.")
        if expected is not None and (record.catalogue or len(expected) != 20):
            require(
                expected.hex() in (record.catalogue, record.file_sha1),
                f"{record.release} catalogue changed. Review package metadata before downloading.",
            )
        # Always require the matching HTTPS chunk list, including direct URL retries.
        canonical = pkg["URL"] + ".integrityDataV1"
        require(not url or apple_url(url) == canonical, "Unexpected installer integrity URL.")
        url = canonical
    manifest = metadata(url, work) if url else None
    if record:
        if record.manifest_sha1:
            require(
                len(manifest) == 41972
                and hashlib.sha1(manifest).hexdigest() == record.manifest_sha1,
                f"{record.release} integrity file changed. Review Apple metadata before downloading.",
            )
        print(f"{record.release} • checking Apple SHA-256 chunks and independent file SHA-1")
        expected = bytes.fromhex(record.file_sha1)
    if manifest is not None:
        require(
            sum(n for n, _ in chunk_records(manifest)) == pkg["Size"],
            "Apple integrity data and catalogue disagree on package size.",
        )
    return expected, manifest


class InvalidPackage(RuntimeError):
    """Package content or integrity checks failed."""


def installer(pkg, work):
    expected, manifest = verification_plan(pkg, work)
    url, size = pkg["URL"], pkg["Size"]
    asset = url.rsplit("/", 1)[-1]
    key = hashlib.sha256(url.encode()).hexdigest()
    cached = CACHE / (key + ".pkg")
    stamp = cached.with_suffix(".sha256")
    partial = cached.with_suffix(".part")
    disputed = cached.with_suffix(".unverified")
    if disputed.exists():
        require(expected is not None, f"Use catalogue verification for {disputed}.")
        require(disputed.stat().st_size == size, f"Unexpected size for {disputed}.")
    free = shutil.disk_usage(CACHE).free
    require(free >= size + 10 * GIB, f"Need {size/GIB+10:.1f} GiB free to stage the installer.")
    print(colour("1;36", f"  ◆  {asset}") + "  " + amount(size), flush=True)
    if cached.is_file() and cached.stat().st_size == size and stamp.is_file():
        print("     Checking cached copy…", flush=True)
        try:
            digest, actual = verify_installer(cached, size, manifest, expected, asset)
        except InvalidPackage:
            # A changed manifest must not trigger another multi-GiB download
            # when the local file is still identical to its verified copy.
            if matches(cached, stamp.read_text()):
                raise
            print("Cached installer is invalid. Fetching a verified replacement.")
        else:
            if stamp.read_text() == digest:
                require(
                    expected is None or actual == expected,
                    "Apple package digest mismatch. Cached file retained.",
                )
                return cached
            print("Cached installer SHA-256 changed. Fetching a verified replacement.")
    path = disputed if disputed.exists() else partial
    existing = path.stat().st_size if path.is_file() else 0
    needed = size + 10 * GIB + max(0, size - existing)
    require(
        free >= needed,
        f"Need {needed/GIB:.1f} GiB free for full installer staging.",
    )
    if existing != size:
        if not interactive():
            print("     Downloading…", flush=True)
        download(
            (
                *CURL,
                "-sS",
                "--speed-limit",
                "1024",
                "--speed-time",
                "120",
                "--max-filesize",
                str(size),
                "-C",
                "-",
                "-o",
                partial,
                url,
            ),
            partial,
            size,
        )
    if path == disputed:
        print("Rechecking retained installer without downloading the package again.", flush=True)
    if not interactive():
        print("     Verifying…", flush=True)
    try:
        digest, actual = verify_installer(path, size, manifest, expected, asset)
        if expected is not None and actual != expected:
            if path != disputed:
                path.replace(disputed)
            checks = "Apple chunk hashes passed" if manifest is not None else "No Apple chunk list"
            raise RuntimeError(
                f"Apple package digest mismatch. Expected {expected.hex()}, got {actual.hex()}. "
                f"{checks}. Kept {disputed} for re-verification. Installation blocked."
            )
    except InvalidPackage:
        if path == partial:
            partial.unlink(missing_ok=True)
        raise
    path.replace(cached)
    stamp.write_text(digest)
    return cached


def legacy_support(pkg, work):
    """Use one signed BaseSystem for both boot and the installer app."""
    source = work / "legacy"
    source.mkdir()
    for name in LEGACY_FILES:
        os.link(installer(pkg["support"][name], work), source / name)
    run(sys.executable, "-I", "-c", HELPER, resource(RECOVERY, work), cwd=source, live=True)
    info = plistlib.loads((source / "InstallInfo.plist").read_bytes())
    payload = info.get("Payload Image Info", {})
    require(
        payload.get("URL", "").rsplit("/", 1)[-1] in (ESD, "InstallESD.dmg"),
        "Unexpected InstallInfo payload.",
    )
    payload.update(URL="InstallESD.dmg", id="com.apple.dmg.InstallESD")
    for key in ("chunklistURL", "chunklistid"):
        payload.pop(key, None)
    # The input is hard-linked to the cache. Write a separate output.
    (work / "InstallInfo.plist").write_bytes(plistlib.dumps(info))
    return source


def app_archive(package, output):
    # Read only the app skeleton. Never extract any package paths onto the host.
    with package.open("rb") as f, output.open("xb") as dst:
        magic, header, version, packed, raw, _ = struct.unpack(">4sHHQQI", f.read(28))
        require(
            magic == b"xar!" and version == 1 and max(packed, raw) <= 16 << 20,
            "Invalid XAR header.",
        )
        f.seek(header)
        decoder = zlib.decompressobj()
        xml = decoder.decompress(f.read(packed), raw + 1)
        require(decoder.eof and len(xml) == raw, "Invalid XAR table.")
        entry = ET.fromstring(xml).find(".//file[name='Payload']/data")
        require(entry is not None, "Missing InstallAssistant Payload.")
        f.seek(header + packed + int(entry.findtext("offset")))
        remaining = int(entry.findtext("length"))
        require(12 < remaining < GIB, "Unexpected Payload size.")
        if f.read(4) != b"pbzx":
            f.seek(-4, 1)
            while remaining:
                block = f.read(min(1 << 20, remaining))
                require(block, "Truncated installer archive.")
                dst.write(block)
                remaining -= len(block)
            return
        f.read(8)
        remaining -= 12
        while remaining:
            _, length = struct.unpack(">QQ", f.read(16))
            require(0 < length <= min(remaining - 16, 64 << 20), "Invalid pbzx record.")
            block = f.read(length)
            require(len(block) == length, "Truncated pbzx record.")
            if block.startswith(b"\xfd7zXZ\x00"):
                decoder = lzma.LZMADecompressor(memlimit=128 << 20)
                block = decoder.decompress(block, max_length=64 << 20)
                require(decoder.eof, "Invalid pbzx compression.")
            dst.write(block)
            require(dst.tell() < GIB, "App archive too large.")
            remaining -= 16 + length


# Bash 3.2, executed only inside Recovery.
PROVISION = r"""#!/bin/bash
set -euo pipefail
export LC_ALL=C
cd /Volumes/RECOVERY
stop() { echo "Stopped: $*" >&2; exit 1; }
trap 'echo "Installation stopped at line $LINENO. Check diskutil list." >&2' ERR
for tool in diskutil plutil dd awk; do
    command -v "$tool" >/dev/null || stop "Missing $tool"
done
field() {
    local info result
    info=$(diskutil info -plist "$1") || return 1
    if result=$(plutil -extract "$2" raw -o - - <<<"$info" 2>/dev/null); then
        echo "$result"
    else
        # Before Monterey, plutil only supports the -p representation.
        plutil -p - <<<"$info" | awk -v key="$2" '
            $1 == "\"" key "\"" && $2 == "=>" && NF == 3 {
                value=$3; gsub(/"/,"",value); count++
            }
            END { if (count != 1) exit 1; print value }'
    fi
}
claim() {
    [[ $(field "$1" TotalSize) == "@BYTES@" ]] || return 1
    [[ $(dd if="$1" bs=512 count=1 2>/dev/null) == "@CLAIM@" ]]
}
[[ ! -e /Volumes/macOS && ! -e /Volumes/Stage ]] || stop "macOS or Stage already exists"
disks=$(diskutil list physical | awk '/^\/dev\/disk[0-9]+ / {print $1}')
count=0
target=
for d in $disks; do
    count=$((count+1))
    if claim "$d"; then
        [[ -z "$target" ]] || stop "Duplicate target marker"
        target=$d
    fi
done
[[ $count == 3 && -n "$target" ]] || stop "Expected three physical disks and one fresh marked target"
layout=$(diskutil list "$target")
[[ "$layout" == *"$target"* && ! "$layout" =~ disk[0-9]+s[0-9]+ ]] || stop "Unexpected partitions"
for flag in WholeDisk WritableMedia; do
    value=$(field "$target" "$flag") || stop "Cannot read $flag for $target"
    case "$value" in
        true|1) ;;
        *) stop "$target failed $flag check ($value)" ;;
    esac
done
echo "Preparing new @GIB@ GiB disk $target for VM @ID@"
claim "$target" || stop "Target changed"
diskutil eraseDisk APFS macOS GPT "$target"
container=$(field /Volumes/macOS ParentWholeDisk)
[[ $container =~ ^disk[0-9]+$ ]] || stop "Expected an APFS container"
stores=$(diskutil apfs list "$container")
[[ "$stores" =~ ${target#/dev/}s2([^0-9]|$) ]] || stop "Unexpected APFS physical store"
diskutil apfs addVolume "$container" APFS Stage
[[ $(field /Volumes/Stage ParentWholeDisk) == "$container" ]] || stop "Wrong Stage volume"
[[ $(field /Volumes/macOS ParentWholeDisk) == "$container" ]] || stop "Wrong macOS volume"
exec bash /Volumes/RECOVERY/install.sh unattended
"""

GATE = r"""#!/bin/bash
set -eu
cd /Volumes/RECOVERY
for file in auto.sh install.sh @FILES@; do
    [[ -f "$file" && -s "$file" ]] || { echo "Missing or empty installer file: $file"; exit 1; }
done
echo "Waiting for OSX-PROXMOX…"
printf '@BANDS@\033[0m\n'
read -r -t 35 answer || exit 1
[[ $answer == "@ANSWER@" ]] || exit 1
exec bash /Volumes/RECOVERY/auto.sh
"""


def provision_media(data, work, image, parts):
    claim = secrets.token_hex(256)
    capacity = int(data["disk"]) * GIB
    # Sparse, never mounted. Only qm create imports this fresh file.
    with (work / "target.raw").open("xb") as disk:
        disk.write(claim.encode("ascii"))
        disk.truncate(capacity)
    script = PROVISION.replace("@CLAIM@", claim).replace("@BYTES@", str(capacity))
    script = script.replace("@GIB@", data["disk"]).replace("@ID@", data["id"])
    if int(data.get("release", "8")) <= 3:
        app = "Install macOS " + RELEASES[int(data["release"]) - 1][0] + ".app"
        guard = f'[[ -x "/{app}/Contents/Resources/startosinstall" ]] || stop "Wrong BaseSystem installer"'
        script = script.replace("disks=$(diskutil", guard + "\ndisks=$(diskutil")
    (work / "auto.sh").write_text(script)
    files = [work / "auto.sh"]
    if data["mode"] == "FULL":
        data["uuid"] = str(uuid.uuid4())
        data["answer"] = secrets.token_hex(6)
        # Alternating colours, randomized run widths in character cells.
        data["widths"] = [secrets.choice((2, 5)) for _ in range(12)]
        bands = "".join(
            r"\033[4" + str(1 + i % 2) + "m" + " " * n for i, n in enumerate(data["widths"])
        )
        required = [f"IA{i:02}" for i in range(parts)]
        if int(data["release"]) <= 3:
            required.extend(
                "com.apple.recovery.boot/" + f if f.startswith("BaseSystem.") else f
                for f in LEGACY_FILES
            )
        else:
            required.append("app.cpio")
        # Bind the launch path to this VM before executing anything on the volume.
        gate = work / gate_name(data)
        gate.write_text(
            GATE.replace("@FILES@", " ".join(required))
            .replace("@BANDS@", bands)
            .replace("@ANSWER@", data["answer"])
        )
        files.append(gate)
    run("mcopy", "-i", image, *files, "::/")


STAGE = r"""#!/bin/bash
set -euo pipefail
cd /Volumes/RECOVERY
stage=/Volumes/Stage
[[ -d "$stage" && ! -e "$stage/LocalInstaller" ]] || {
    echo "Add a fresh APFS volume named Stage to the new guest target first."
    exit 1
}
mkdir "$stage/LocalInstaller"
cd "$stage/LocalInstaller"
"""

LAUNCH = r"""
args=(--volume /Volumes/macOS --agreetolicense)
if [[ "$app" == "Install macOS High Sierra.app" ]]; then
    args+=(--applicationpath "$PWD/$app" --nointeraction)
fi
if [[ ${1:-} == unattended ]]; then
    echo "Launching macOS installation. The guest will restart."
    if "$PWD/$app/Contents/Resources/startosinstall" "${args[@]}"; then
        exit 0
    fi
    echo "Automatic installation failed. Opening the local installer instead."
fi
echo "Choose the macOS target in the installer. Never select Stage."
exec "$PWD/$app/Contents/MacOS/InstallAssistant"
"""


RECOVERY_SCRIPT = STAGE + r"""
echo "Reassembling the Apple package on Stage…"
cat /Volumes/RECOVERY/IA[0-9][0-9] > InstallAssistant.pkg
[[ $(stat -f %z InstallAssistant.pkg) == @SIZE@ ]] || { echo "Incomplete package"; exit 1; }
if command -v shasum >/dev/null; then
    echo "@SHA@  InstallAssistant.pkg" | shasum -a 256 -c -
    echo "@APP@  /Volumes/RECOVERY/app.cpio" | shasum -a 256 -c -
fi
if command -v pkgutil >/dev/null; then
    pkgutil --check-signature InstallAssistant.pkg
fi
if command -v tar >/dev/null; then
    tar -xf /Volumes/RECOVERY/app.cpio
else
    ditto -x /Volumes/RECOVERY/app.cpio .
fi
app="Install macOS @NAME@.app"
if [[ -d "Applications/$app" ]]; then
    app="Applications/$app"
fi
[[ -x "$app/Contents/MacOS/InstallAssistant" ]] || {
    echo "Installer does not match the selected release."
    exit 1
}
mkdir -p "$app/Contents/SharedSupport"
mv InstallAssistant.pkg "$app/Contents/SharedSupport/SharedSupport.dmg"
""" + LAUNCH

LEGACY_SCRIPT = STAGE + r"""
app="Install macOS @NAME@.app"
echo "Building $app from Apple Recovery…"
cp -R "/$app" .
support="$app/Contents/SharedSupport"
mkdir -p "$support"
cp /Volumes/RECOVERY/com.apple.recovery.boot/BaseSystem.{dmg,chunklist} "$support/"
cp /Volumes/RECOVERY/AppleDiagnostics.{dmg,chunklist} /Volumes/RECOVERY/InstallInfo.plist "$support/"
cat /Volumes/RECOVERY/IA[0-9][0-9] > "$support/InstallESD.dmg"
[[ $(stat -f %z "$support/InstallESD.dmg") == @SIZE@ ]] || { echo "Incomplete ESD"; exit 1; }
if command -v shasum >/dev/null; then
    echo "@SHA@  $support/InstallESD.dmg" | shasum -a 256 -c -
fi
""" + LAUNCH


def add_installer(data, work, image, package, archive):
    started = time.monotonic()
    script = work / "install.sh"
    name = RELEASES[int(data["release"]) - 1][0]
    size = package.stat().st_size
    if archive:
        files = [archive]
        template = RECOVERY_SCRIPT.replace("@APP@", file_hash(archive))
    else:
        files = [
            work / "InstallInfo.plist",
            work / "legacy/AppleDiagnostics.dmg",
            work / "legacy/AppleDiagnostics.chunklist",
        ]
        template = LEGACY_SCRIPT
    script.write_text(
        template.replace("@NAME@", name)
        .replace("@SIZE@", str(size))
        .replace("@SHA@", package.with_suffix(".sha256").read_text())
    )
    run("mcopy", "-i", image, *files, script, "::/", timeout=900)
    # Stream bounded pieces straight into FAT32. No intermediate segment file.
    parts = (size + PART_SIZE - 1) // PART_SIZE
    progress = Progress("Stage", size)
    success = False
    try:
        with package.open("rb", buffering=0) as src:
            for index in range(parts):
                if not progress.enabled:
                    print(f"Staging installer • part {index+1} of {parts}", flush=True)
                stream_part(src, min(PART_SIZE, size - src.tell()), image, index, progress)
        success = True
    finally:
        progress.finish(success)
    elapsed("Installer staging", started)
    return parts


def stream_part(src, length, image, index, progress=None):
    """Pipe exactly one part to mtools, including on filesystems without sendfile."""
    cmd = ["mcopy", "-i", image, "-", f"::/IA{index:02}"]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, bufsize=0) as proc:
        try:
            fd = proc.stdin.fileno()
            os.set_blocking(fd, False)
            remaining = length
            direct = True
            pending = memoryview(b"")
            while remaining:
                require(select.select([], [fd], [], 900)[1], "Installer staging stalled.")
                try:
                    if direct:
                        sent = os.sendfile(fd, src.fileno(), None, min(remaining, 4 << 20))
                    else:
                        if not pending:
                            pending = memoryview(src.read(min(remaining, 1 << 20)))
                        sent = os.write(fd, pending)
                        pending = pending[sent:]
                except BlockingIOError:
                    continue
                except OSError as error:
                    if direct and error.errno in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
                        direct = False
                        continue
                    raise
                require(sent > 0, "Installer ended before the expected part size.")
                remaining -= sent
                if progress:
                    progress.update(index * PART_SIZE + length - remaining)
            proc.stdin.close()
            require(proc.wait(timeout=900) == 0, f"mcopy failed staging installer part {index+1}.")
        finally:
            if proc.poll() is None:
                proc.kill()


def check_storage(data):
    require(
        stores().get(data["pool"], 0) >= int(data["disk"]) + data.get("media", 3) + 1,
        "Storage unavailable or insufficient for target and media.",
    )


def elapsed(label, started):
    message = f"{label} completed in {time.monotonic()-started:.1f}s"
    logging.info(message)
    print(message, flush=True)


def media_size(content_bytes):
    # Room for FAT tables, directory entries, cluster rounding and small scripts.
    padding = max(128 << 20, content_bytes // 50)
    return max(3, (content_bytes + padding + GIB - 1) // GIB)


def prepare(data, work, package=None):
    mtools(work)
    release = int(data["release"])
    boot = work / "boot.raw"
    shutil.copyfile(resource(EFI, work), boot)
    personalize(boot, work, release, data["mac"])
    legacy = package is not None and release <= 3
    source = work / "legacy" if legacy else recovery(release, work)
    folder = work / "com.apple.recovery.boot"
    folder.mkdir()
    for suffix in ("dmg", "chunklist"):
        file = source / ("BaseSystem." + suffix)
        os.link(file, folder / file.name)
    if package:
        archive = None
        if legacy:
            payload = package.stat().st_size + sum(p.stat().st_size for p in source.iterdir())
        else:
            archive = work / "app.cpio"
            app_archive(package, archive)
            payload = sum(p.stat().st_size for p in (package, archive, *folder.iterdir()))
        capacity = media_size(payload)
        require(capacity <= data["media"], "Recovery contents exceed the confirmed capacity.")
        data["media"] = capacity
    image = work / "recovery.raw"
    capacity = data.get("media", 3)
    with image.open("xb") as stream:
        stream.truncate(capacity * GIB)
    print(f"Preparing {capacity} GiB Recovery FAT32 disk…")
    run("mformat", "-i", image, "-F", "-v", "RECOVERY", "::")
    run("mcopy", "-i", image, "-s", folder, "::/", timeout=900)

    if package:
        parts = add_installer(data, work, image, package, archive)
        if data.get("mode") in ("FULL", "ASSISTED"):
            provision_media(data, work, image, parts)


def hardware(vendor, release):
    if vendor == "AMD" and release <= 5:
        cpu = "Penryn,+ssse3,+sse4.2,+popcnt,+avx,+avx2,+aes,+fma,+bmi1,+bmi2,+xsave,+xsaveopt"
    elif vendor == "AMD":
        cpu = "Skylake-Client-v4,-pcid,-hle,-rtm,-spec-ctrl"
    else:
        cpu = "Haswell-noTSX" if release <= 5 else "Skylake-Client-v4"
    pointer = "virtio-tablet-pci" if release == 9 else "usb-tablet"
    return (
        '-device isa-applesmc,osk="ourhardworkbythesewordsguardedpleasedontsteal(c)AppleComputerInc" '
        f"-smbios type=2 -device qemu-xhci -device usb-kbd -device {pointer} "
        "-global nec-usb-xhci.msi=off -global ICH9-LPC.acpi-pci-hotplug-with-bridge-support=off "
        f"-cpu {cpu},kvm=on,vendor=GenuineIntel,+hypervisor,+invtsc,vmware-cpuid-freq=on"
    )


# Use short connections to PVE's local monitor. Bind every input batch to
# the newly created machine, even if its numeric VMID has been recycled.
@contextmanager
def monitor(data):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(4)
        sock.connect("/run/qemu-server/" + data["id"] + ".qmp")
        with sock.makefile("rb") as stream:
            require("QMP" in json.loads(stream.readline()), "Invalid monitor greeting.")

            def request(command, **arguments):
                sock.sendall(
                    json.dumps({"execute": command, "arguments": arguments}).encode() + b"\n"
                )
                while True:
                    reply = json.loads(stream.readline())
                    if "event" not in reply:
                        require("return" in reply, f"QMP {command} failed: {reply.get('error')}")
                        return reply["return"]

            request("qmp_capabilities")
            identity = request("query-uuid")["UUID"]
            require(identity.lower() == data["uuid"], "Unexpected guest UUID. No input sent.")
            yield request


def frame(data, work):
    path = work / "screen.ppm"
    with monitor(data) as request:
        request("screendump", filename=str(path), format="ppm")
    with path.open("rb") as f:
        require(f.readline() == b"P6\n", "Unexpected screenshot format.")
        width, height = map(int, f.readline().split())
        require(
            f.readline() == b"255\n" and 0 < width <= 4096 and 0 < height <= 4096,
            "Unexpected display size.",
        )
        pixels = f.read(width * height * 3)
    path.unlink()
    require(len(pixels) == width * height * 3, "Incomplete screenshot.")
    return width, height, pixels


def recovery_menu(screen):
    return utility_panel(screen, False) or utility_panel(screen, True)


def utility_panel(screen, light):
    # Look for the four vertically aligned utility icons with text beside
    # them on the central panel. No OCR, screenshot storage or remote VNC.
    w, h, pixels = screen
    for scale in (1, 2):
        if w < 540 * scale or h < 440 * scale:
            continue

        def sample(x, y):
            offset = (y * w + w // 2 + x * scale) * 3
            rgb = pixels[offset : offset + 3]
            return tuple(255 - c for c in rgb) if light else rgb

        rows = []
        for y in range(0, h, 4 * scale):
            icon = [sample(x, y) for x in range(-212, -128, 4)]
            text = [sample(x, y) for x in range(-128, 140, 4)]
            rows.append(
                (
                    sum(max(p) > 105 for p in icon) >= 4,
                    any(max(p) - min(p) > 50 for p in icon),
                    any(max(p) > 110 for p in text) and sum(max(p) < 100 for p in text) > 35,
                )
            )
        for pitch in range(16 if light else 19, 27):
            for top in range(2, len(rows) - 3 * pitch - 12):
                if not rows[top][0]:
                    continue
                blocks = [rows[i : i + 12] for i in range(top, top + 4 * pitch, pitch)]
                if (
                    all(sum(r[0] for r in b) >= 7 and sum(r[2] for r in b) >= 2 for b in blocks)
                    and sum(any(r[1] for r in b) for b in blocks) >= 2
                    and all(not rows[top + i * pitch + (14 if light else 16)][0] for i in range(3))
                ):
                    return True
    return False


def bands_visible(screen, widths):
    # The one-time guest gate prints a red/green barcode using ANSI backgrounds.
    w, h, pixels = screen
    for y in range(0, h, 5):
        runs = []
        for x in range(0, w, 2):
            offset = (y * w + x) * 3
            r, g, b = pixels[offset : offset + 3]
            colour = 1 if r > max(g, b) + 45 else 2 if g > max(r, b) + 35 else 0
            if runs and colour == runs[-1][0]:
                runs[-1][1] += 2
            else:
                runs.append([colour, 2])
        for i in range(len(runs) - len(widths) + 1):
            part = runs[i : i + len(widths)]
            if any(c != 1 + j % 2 for j, (c, _) in enumerate(part)):
                continue
            cell = sum(n for _, n in part) / sum(widths)
            if 4 <= cell <= 26 and all(abs(n - k * cell) <= 3 for (_, n), k in zip(part, widths)):
                return True
    return False


def send_keys(data, groups):
    with monitor(data) as request:
        for group in groups:
            request(
                "send-key",
                keys=[{"type": "qcode", "data": code} for code in group],
                **{"hold-time": 50},
            )
            time.sleep(0.12)


def type_line(data, line):
    keys = {
        " ": "spc",
        ".": "dot",
        "=": "equal",
        "/": "slash",
        "-": "minus",
        "'": "apostrophe",
        ";": "semicolon",
        "\\": "backslash",
        "[": "bracket_left",
        "]": "bracket_right",
    }
    shifted = {
        "$": "4",
        "_": "minus",
        "&": "7",
        "+": "equal",
        '"': "apostrophe",
        "~": "grave_accent",
        "(": "9",
        ")": "0",
        "^": "6",
        "{": "bracket_left",
        "}": "bracket_right",
        "|": "backslash",
    }
    groups = []
    for c in line:
        key = shifted.get(c, keys.get(c, c.lower()))
        groups.append((["shift"] if c.isupper() or c in shifted else []) + [key])
    send_keys(data, groups + [["ret"]])


DISK_CHECK = (
    r"for d in $(diskutil list physical | awk '/^\/dev/ {print $1}'); do echo $d; "
    r"diskutil info -plist $d | plutil -p - | grep -Ei 'whole|writ|readonly|totalsize'; done"
)


# Older FULL media has a machine-specific marker embedded in auto.sh. Adapt
# only its disk-flag condition in memory, preserving all other checks.
RESUME = "bash -c \"$(sed 's/ Whole)/ WholeDisk)/;s/ Writable)/ WritableMedia)/;s/== true/=~ ^(true|1)$/g' /Volumes/RECOVERY/auto.sh)\""


def check_recovery(vmid, resume=False):
    require(number(100, 999999999)(vmid), "Invalid VMID.")
    config = run("qm", "config", vmid)
    match = re.search(r"^smbios1: .*?uuid=([a-fA-F0-9-]{36})", config, re.M)
    require(
        match
        and all(re.search(rf"^sata{i}: [^,:]+:.*vm-{vmid}-disk-", config, re.M) for i in range(3)),
        "Expected a guest UUID and three dedicated SATA disks.",
    )
    identity = str(uuid.UUID(match[1]))
    if resume:
        target = re.search(r"^sata1: (.+)$", config, re.M)[1]
        print(
            f"VM {vmid} • sata1: {target}\n"
            "Only continue at an empty US Recovery Terminal prompt after 'Stopped: Invalid disk'.\n"
            "This retries formatting the fresh marked guest target and launches startosinstall "
            "with the previously accepted Apple licence. Leave the guest keyboard idle."
        )
        if (
            input(f"Type RESUME {vmid} to authorize guest formatting › ").strip()
            == f"RESUME {vmid}"
        ):
            type_line({"id": vmid, "uuid": identity}, RESUME)
            print("Retry command sent. Check Recovery Terminal for the result.")
        return
    print(f"VM {vmid}: open Recovery Terminal at an empty prompt. This will type:\n{DISK_CHECK}")
    if input(f"Type {vmid} to confirm this console › ").strip() == vmid:
        type_line({"id": vmid, "uuid": identity}, DISK_CHECK)
        print("Read the disk flags in the guest console.")


def gate_name(data):
    return "go" + uuid.UUID(data["uuid"]).hex[:16]


# Typed into Recovery's Bash 3.2, before the media scripts are accessible.
# Whole FAT volumes appear as "0: RECOVERY *17.2 GB disk1". Never guess a disk.
MOUNT_RECOVERY = (
    'r=/Volumes/RECOVERY; (test -d "$r" || (set -o pipefail; '
    "d=$(diskutil list physical | awk '"
    '$2=="RECOVERY" && $NF~/^disk[0-9]+$/{n++;d=$NF}END{if(n==1)print d}'
    "'"
    ') && test -n "$d" && mkdir "$r" && mount_msdos -o rdonly "/dev/$d" "$r"))'
)


def launch_command(data):
    return MOUNT_RECOVERY + ' && bash "$r"/' + gate_name(data)


def automate(data, work):
    print("Waiting up to 12 minutes for Recovery. Leave the guest keyboard idle.", flush=True)
    deadline = time.monotonic() + 720
    while time.monotonic() < deadline:
        time.sleep(5)
        if recovery_menu(frame(data, work)):
            time.sleep(2)
            if recovery_menu(frame(data, work)):
                break
    else:
        raise RuntimeError("Recovery menu not recognized.")
    print("Opening Recovery Terminal…", flush=True)
    send_keys(data, [["shift", "meta_l", "t"]])
    time.sleep(7)
    require(not recovery_menu(frame(data, work)), "Terminal did not open.")
    print("Checking Recovery media and mounting read-only if needed…", flush=True)
    type_line(data, launch_command(data))
    for _ in range(20):
        time.sleep(1)
        if bands_visible(frame(data, work), data["widths"]):
            type_line(data, data["answer"])
            print(
                "Sent one-time authorization. Watch the VM console for installer progress and guest restarts."
            )
            return
    raise RuntimeError("Recovery script did not acknowledge the launch. No authorization sent.")


def create(data, vendor, work):
    vmid, pool, target = data["id"], data["pool"], data["target"]
    check_storage(data)
    volumes = run("pvesm", "list", pool, "--vmid", vmid).splitlines()
    require(
        len(volumes) == 1 and volumes[0].startswith("Volid"),
        "Existing volumes found for this ID. Choose another VMID.",
    )
    automated = data.get("mode") in ("FULL", "ASSISTED")
    target_spec = f"{pool}:{data['disk']},discard=on"
    identity = []
    if automated:
        require(
            target == "sata1" and (work / "target.raw").stat().st_size == int(data["disk"]) * GIB,
            "Missing marked SATA target.",
        )
        target_spec = f"{pool}:0,import-from={work}/target.raw,discard=on"
        if data["mode"] == "FULL":
            identity = ["--smbios1", "uuid=" + data["uuid"]]
    available(vmid)
    started = time.monotonic()
    print(f"Creating VM {vmid}… If interrupted, inspect its state before retrying.")
    run(
        "qm",
        "create",
        vmid,
        "--name",
        data["name"],
        "--cores",
        data["cores"],
        "--memory",
        str(int(data["ram"]) * 1024),
        "--balloon",
        "0",
        "--onboot",
        "0",
        "--machine",
        "q35",
        "--bios",
        "ovmf",
        "--ostype",
        "other",
        "--tablet",
        "0",
        "--efidisk0",
        f"{pool}:1,efitype=4m,pre-enrolled-keys=0",
        "--vga",
        "vmware",
        "--net0",
        f"vmxnet3={data['mac']},bridge={data['bridge']}",
        "--args",
        hardware(vendor, int(data["release"])),
        "--boot",
        f"order=sata0;{target}",
        "--sata0",
        f"{pool}:0,import-from={work}/boot.raw",
        "--sata2",
        f"{pool}:0,import-from={work}/recovery.raw",
        "--" + target,
        target_spec,
        *identity,
        "--start",
        "1" if data["start"] == "y" else "0",
        live=True,
        timeout=None,
    )
    elapsed("Proxmox VM creation and disk imports", started)
    config = dict(
        line.split(": ", 1) for line in run("qm", "config", vmid).splitlines() if ": " in line
    )
    for key in ("sata0", "sata2", target):
        disk = config.get(key, "")
        print(f"  {key}: {disk}")
        require(
            disk.startswith(pool + ":") and "media=cdrom" not in disk,
            f"VM {vmid}: inspect missing or unexpected {key}. No rollback attempted.",
        )
    size = re.search(r"(?:^|,)size=([0-9]+)([MGT])(?:,|$)", config[target])
    require(
        size and int(size[1]) * 1024 ** "MGT".index(size[2]) == int(data["disk"]) * 1024,
        f"VM {vmid}: verify target capacity manually before installing.",
    )
    if automated:
        print(f"VM {vmid} created. Keep all three disks. Do not format the marked target manually.")
        if data["mode"] == "FULL":
            try:
                automate(data, work)
                return
            except (RuntimeError, OSError, ValueError, KeyError) as error:
                logging.exception("Automatic Recovery handoff stopped")
                print(
                    f"Automatic input stopped: {error} Check the console. If installation has begun, leave it running."
                )
        print(
            "Only if setup has not started and RECOVERY is mounted with all files intact,\n"
            "run in Recovery → Utilities → Terminal:\n"
            "  bash /Volumes/RECOVERY/auto.sh"
        )
        return
    print(
        f"VM {vmid} created. Keep sata0. Recovery → Disk Utility → View → Show All Devices.\n"
        f"Erase only the {data['disk']} GiB target ({int(data['disk'])*GIB/1e9:.1f} GB), GUID / APFS."
    )

    if data.get("full"):
        print(
            "Add an APFS volume named Stage alongside macOS on the target. In Recovery Terminal run:"
        )
        print("  bash /Volumes/RECOVERY/install.sh")


def main():
    os.umask(0o077)
    if len(sys.argv) > 1:
        require(
            len(sys.argv) == 3 and sys.argv[1] in ("--check-recovery", "--resume-recovery"),
            "Usage: guest.py [--check-recovery VMID | --resume-recovery VMID]",
        )
        return check_recovery(sys.argv[2], resume=sys.argv[1] == "--resume-recovery")
    vendor = preflight()
    data = wizard(vendor)
    if not data:
        print("Cancelled.")
        return
    CACHE.mkdir(mode=0o700, exist_ok=True)
    require(
        not CACHE.is_symlink()
        and CACHE.is_dir()
        and CACHE.stat().st_uid == 0
        and CACHE.stat().st_mode & 0o077 == 0,
        "Need a private root-owned cache.",
    )
    with (CACHE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print("Diagnostic log:", CACHE / "create.log")
        logging.basicConfig(
            filename=CACHE / "create.log", level=logging.INFO, format="%(asctime)s %(message)s"
        )
        require(shutil.disk_usage(CACHE).free >= 7 * GIB, "Need 7 GiB free on cache filesystem.")
        with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
            work = Path(tmp)
            package = None
            if data.get("full"):
                pkg = select_package(data, work)
                if not pkg:
                    print("Cancelled.")
                    return
                started = time.monotonic()
                if "support" in pkg:
                    legacy_support(pkg, work)
                package = installer(pkg, work)
                elapsed("Installer retrieval and verification", started)
            prepare(data, work, package)
            create(data, vendor, work)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("Interrupted. Check VM state if creation had started.")
    except Exception as error:
        if logging.root.handlers:
            logging.exception("Creation failed")
        sys.exit(f"Error: {error}\nNo VM deletion attempted.")
