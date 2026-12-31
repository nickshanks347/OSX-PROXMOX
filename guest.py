#!/usr/bin/python3
"""Create one new Proxmox guest. Python 3.11+, standard library only."""

import fcntl
import hashlib
import logging
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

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


def run(*args, live=False, cwd=None, timeout=180):
    logging.getLogger(__name__).info(
        "%s", " ".join(map(str, args)) if "-c" not in args else "macrecovery " + " ".join(args[5:])
    )
    result = subprocess.run(
        args, cwd=cwd, text=True, timeout=timeout, stdout=None if live else subprocess.PIPE
    )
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


def wizard(vendor):
    pools = stores()
    bridges = bridges_on_host()
    require(pools and bridges, "Need active VM image storage and a Linux bridge.")
    require(max(pools.values()) >= 68, "Need at least 68 GiB available on one storage.")
    nextid = run("pvesh", "get", "/cluster/nextid")
    mac = "02:" + secrets.token_bytes(5).hex(":").upper()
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
            print(
                f"\n  {name} / {vendor} / VM {data['id']} / {data['name']}\n"
                f"  {data['cores']} cores / {data['ram']} GiB RAM / {data['bridge']} / {data['mac']}\n"
                f"  {pool}: sata0 OpenCore + sata2 Recovery + EFI vars + {data['target']} {data['disk']} GiB\n"
                f"  Start: {data['start']} / GitHub + Apple downloads / cache {CACHE}\n"
                "  Temporary mtools if missing. Check memory headroom and MAC uniqueness."
            )
            answer = input("  Type CREATE to proceed, b to edit or Enter to cancel: ")
            if answer == "CREATE":
                return data
            if answer != "b":
                return None
            step -= 1
            continue
        key, label, default, valid = fields[step]
        default = data.get(key, default)
        value = input(f"  {step+1:02}  {label} [{default}] › ").strip() or default
        if value == "q":
            return None
        if value == "b":
            step = max(0, step - 1)
            continue
        if not valid(value) or (key == "pool" and pools[value] < 68):
            print("  Invalid choice or insufficient space. Try again.")
            continue
        if key == "id":
            try:
                available(value)
            except RuntimeError:
                print("  ID unavailable or cluster check failed.")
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
    run(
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
        "-#",
        BASE + key,
        "-o",
        dest,
        live=True,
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


def prepare(data, work):
    mtools(work)
    release = int(data["release"])
    boot = work / "boot.raw"
    shutil.copyfile(resource(EFI, work), boot)
    personalize(boot, work, release, data["mac"])
    source = recovery(release, work)
    folder = work / "com.apple.recovery.boot"
    folder.mkdir()
    for suffix in ("dmg", "chunklist"):
        file = source / ("BaseSystem." + suffix)
        os.link(file, folder / file.name)
    image = work / "recovery.raw"
    with image.open("xb") as stream:
        stream.truncate(3 * GIB)
    print("Preparing Recovery FAT32 disk…")
    run("mformat", "-i", image, "-F", "-v", "RECOVERY", "::")
    run("mcopy", "-i", image, "-s", folder, "::/", timeout=900)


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


def create(data, vendor, work):
    vmid, pool, target = data["id"], data["pool"], data["target"]
    require(stores().get(pool, 0) >= int(data["disk"]) + 4, "Storage unavailable or space changed.")
    volumes = run("pvesm", "list", pool, "--vmid", vmid).splitlines()
    require(
        len(volumes) == 1 and volumes[0].startswith("Volid"),
        "Existing volumes found for this ID. Choose another VMID.",
    )
    available(vmid)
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
        f"{pool}:{data['disk']},discard=on",
        "--start",
        "1" if data["start"] == "y" else "0",
        live=True,
        timeout=None,
    )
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
    print(
        f"VM {vmid} created. Keep sata0. Recovery → Disk Utility → View → Show All Devices.\n"
        f"Erase only the {data['disk']} GiB target ({int(data['disk'])*GIB/1e9:.1f} GB), GUID / APFS."
    )


def main():
    os.umask(0o077)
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
            prepare(data, work)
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
