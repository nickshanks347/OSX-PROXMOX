# OSX-PROXMOX

Create one macOS guest from the interactive root shell of a Proxmox VE 8 or 9 node. The wizard builds dedicated OpenCore and Apple Recovery disks, allocates a blank installation disk and leaves the guest stopped by default.

**Hardware validation pending.** The automated tests simulate Proxmox and exercise the real OpenCore image. No release here has been boot-tested with this rewrite. Start on an isolated node if possible. Check the [Apple software licence](https://www.apple.com/legal/sla/) for your release, including Apple hardware and virtualization restrictions.

## Run

Review [guest.py](guest.py) before granting root access. This single command fetches the fork's Python entry point and runs it only after curl succeeds. For reproducible deployment replace `main` with a reviewed commit SHA.

```bash
( code=$(curl -q -fsSL --proto '=https' --retry 3 https://raw.githubusercontent.com/nickshanks347/OSX-PROXMOX/main/guest.py) && /usr/bin/python3 -I -c "$code" )
```

Alternatively run `./setup` inside a trusted checkout to reuse its pinned assets. The included `install.sh` downloads the main branch CLI. Older revisions of that installer performed host maintenance. Avoid running older installers.

### Before you begin

- Use the local node's interactive root shell, system Python 3.11+, curl, KVM, a Linux bridge and active storage supporting VM images. No ISO storage or desktop is needed.
- Allow 7 GiB free under /var/cache and the requested target capacity plus at least 4 GiB on guest storage. Leave extra headroom for ZFS, snapshots and production guests. The wizard checks reported storage space, not future pool usage or memory contention.
- Have mtools available or allow a temporary download via the node's existing authenticated APT indexes. The wizard extracts the package privately with dpkg-deb. If indexes are stale or the cache is mounted noexec, have your administrator provide working mcopy and mformat separately.
- Allow GitHub raw downloads and Apple's Recovery service and CDN. The guest also needs network access for installation. Apple controls which builds remain available.

### Create and install

1. Enter accepts a default. Use **b** to go back or **q** to cancel. Choose a release, free cluster VMID, name, storage, CPU cores, memory, disk size, controller, existing bridge and MAC. The generated MAC is locally administered. Check any custom address for conflicts.
2. For an i5-12400 with ZFS, start with 4 cores, 8 GiB RAM and 80 GiB on **sata1**. Verify the selected pool and bridge. Leave automatic startup off for inspection. Review the summary and type **CREATE**.
3. Open the guest console and start the new guest if stopped. In OpenCore select Recovery or macOS Base System. Press Space if auxiliary entries are hidden.
4. In Disk Utility select **View → Show All Devices**. Identify the blank physical disk by capacity. Erase only that disk with GUID Partition Map and APFS. Quit Disk Utility and run Reinstall macOS.
5. During guest restarts select macOS Installer, then the installed system. Keep sata0 attached for OpenCore. Recovery can stay attached.

## Compatibility

| Recovery request | Guest identity | Disk and input |
| --- | --- | --- |
| High Sierra 10.13, Mojave 10.14 | iMacPro1,1 | SATA only, USB tablet |
| Catalina 10.15, Big Sur 11, Monterey 12 | MacPro7,1 | SATA recommended, USB tablet |
| Ventura 13, Sonoma 14, Sequoia 15 | MacPro7,1 | SATA recommended, USB tablet |
| Tahoe 26 | MacPro7,1 | SATA recommended, VirtIO tablet to avoid upstream USB cursor freezes |

The profiles require AVX2, SSE4.2 and constant TSC. Intel uses Haswell-noTSX through Monterey and Skylake-Client-v4 thereafter. AMD uses an extended Penryn profile through Monterey and a masked Skylake profile thereafter. AMD is experimental. CPU masking may be insufficient for particular Ryzen generations or kernel builds. The wizard does not install kernel patches. All profiles use Q35, OVMF without pre-enrolled keys and VMXNET3. GPU passthrough and graphics acceleration are outside this workflow.

[Acidanthera's recovery catalogue](https://github.com/acidanthera/OpenCorePkg/blob/master/Utilities/macrecovery/recovery_urls.txt) also lists Lion through Sierra. Those releases predate both configured Mac models and need separate legacy boot and network validation. They are excluded. Tahoe requests the latest available recovery for its board, which can change. Older Apple recovery servers and certificates can fail. Check the installer version before erasing anything.

## If only EFI appears

The first prototype requested a real 64 GiB disk on **virtio0**. That is QEMU VirtIO Block, distinct from VirtIO SCSI. Selecting a SCSI controller does not change the driver needed for virtio0. Recovery can see SATA boot media while lacking a matching VirtIO driver. The bundled OpenCore configuration has unrestricted ScanPolicy, APFS jumpstart enabled and no additional VirtIO storage kext. OpenCore's picker lists bootable entries and cannot establish whether a blank disk is visible to the running kernel.

The second prototype moved the target to Q35 SATA/AHCI. This wizard uses that layout by default to avoid depending on VirtIO in Recovery. The original failure cannot be conclusively diagnosed without the affected guest's configuration and Recovery disk inventory.

1. Inspect the new guest with the following read-only commands, substituting its ID. Keep full QEMU output private.
   ```bash
   qm config 123
   qm showcmd 123 --pretty
   ```
   Expect sata0 (96 MiB OpenCore), sata2 (3 GiB Recovery), efidisk0 (firmware variables) and sata1 (requested size). Check for a backing volume and an attached QEMU disk device. An unused volume, CD-ROM or missing device points to a configuration problem. Boot order alone does not attach disks.
2. In Recovery Terminal run `diskutil list`. A 64 GiB disk is about **68.7 GB**. If listed, show all devices in Disk Utility. Never assume disk0 is the target. If uncertain, stop before erasing.
3. If the target is absent from diskutil but attached in QEMU, check `ioreg -p IOService -w0 | grep -Ei 'AHCI|VirtIO|BlockStorage'`. Try a separate fresh SATA guest if the failed attempt used VirtIO. If SATA also fails, record the PVE and Recovery versions, CPU, controller and redacted disk lines. Do not delete or reassign existing volumes to experiment.

## Safety and diagnostics

- One [qm create](https://pve.proxmox.com/pve-docs/qm.1.html) imports both raw disks and requests optional startup. The wizard rechecks the cluster ID and rejects existing volumes for that ID on the selected storage. It reads back the attachments and target size. It never calls guest deletion, modifies another guest or edits host networking, boot parameters, modules, APT sources or the web UI. No host restart or package installation is performed.
- Temporary work is private and removed on normal exit or handled errors. If creation or startup fails, inspect the PVE task log and guest state before retrying. Partial allocations may remain. There is deliberately no automatic destructive rollback.
- The root-only cache at `/var/cache/osx-proxmox` holds verified downloads, a lock and `create.log`. Keep the log private. For stale Recovery media, move only the corresponding recovery-VERSION directory aside while idle. GitHub assets are pinned by commit and SHA-256. The upstream Apple discovery protocol uses HTTP. The helper checks Apple's signed chunklist and every DMG chunk, including on cache reuse. Signatures do not establish freshness.
- Each guest gets a private copy of the EFI config with a random UUID, synthetic serial and MLB, and a ROM derived from its MAC. These are local identifiers without Apple service guarantees.
- For boot loops, inspect KVM errors and TSC stability on the node. Try two cores in a new guest. If the host reports unhandled MSRs, consult the administrator before considering any host-wide workaround. The wizard only reads the current setting.

## Development and credits

Run from the checkout with Python 3.11+, ShellCheck and mtools. No root or Proxmox is required.

```bash
shellcheck setup install.sh
python3 -B -m unittest -v
```

Tests mock PVE commands, check conflict handling, input validation and failure paths, edit a copy of the real EFI disk, and read back a FAT32 image containing fixture data. Live Apple delivery, qm imports, ZFS allocation, boot, disk visibility and installation require independent hardware tests. For each reported result include PVE version, CPU, release, storage, controller and whether the installed guest rebooted successfully.

Derived from [Gabriel Luchina's OSX-PROXMOX](https://github.com/luchina-gabriel/OSX-PROXMOX/tree/576ea00a631b416232f5e04cdf6274e227ad82d7) and the supplied macos-guest prototypes. Thanks to [Acidanthera](https://github.com/acidanthera/OpenCorePkg) for OpenCore and vit9696 for macrecovery. Existing notices and component licences remain applicable. Apple supplies the Recovery payload separately.
