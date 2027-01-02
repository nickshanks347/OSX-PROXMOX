# OSX-PROXMOX

Create one macOS guest from the interactive root shell of a Proxmox VE 8 or 9 node. The wizard builds dedicated OpenCore and Apple Recovery disks, allocates a blank installation disk and leaves the guest stopped by default.

**Validation status.** A Ventura 13.7.8 installation reached Setup Assistant on PVE 9.3.1 with Intel, ZFS and the manual local workflow. The same tester reached Setup Assistant after resuming a stopped automatic Ventura run. A fresh unattended run and the other releases still need hardware verification. Start on an isolated node if possible. Check the [Apple software licence](https://www.apple.com/legal/sla/) for your release, including Apple hardware and virtualization restrictions.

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

### Choose your installation mode

In an SSH terminal at least 56 columns by 20 rows, use **↑ ↓** and **Enter** to choose, or press a row number for menus with up to nine options. Type values at editable prompts. **Enter** accepts the default, **b** goes back and **q** cancels. Set `NO_COLOR=1` for a monochrome display or `TERM=dumb` for line prompts. Small terminals use line prompts automatically.

Choose a release, free cluster VMID, name, storage, cores, memory, disk size, controller, existing bridge and MAC. Check custom MACs for conflicts. On an i5-12400 with ZFS, try 4 cores, 8 GiB RAM and 96 GiB on **sata1**, leaving capacity for other guests.

Select an installation mode and review the guest. For DIY type **CREATE**. For a local installer type **NEXT** to check the download before committing. With line prompts, type the mode name at the configuration summary.

| Choice | Installation workflow | Startup |
| --- | --- | --- |
| **FULL** | Experimental automatic Recovery input, disk preparation and local installation | Starts the new VM on confirmation |
| **ASSISTED** | One command in Recovery prepares the disk and starts local installation | Uses your startup choice |
| **MANUAL** | Local installer with manual Disk Utility setup, previously called FULL | Uses your startup choice |
| **DIY** or **CREATE** | Standard Internet Recovery | Uses your startup choice |

All nine listed releases offer the four modes. FULL and ASSISTED require **sata1**. The local modes are experimental. The wizard checks Apple's catalogue for the newest matching product by posting date.

| Releases | How local installation works |
| --- | --- |
| High Sierra, Mojave, Catalina | The wizard needs all six files from one Apple product. It verifies and boots that product's BaseSystem, stages InstallESD and diagnostics, and adjusts a private copy of InstallInfo.plist. Recovery copies the matching installer app from its root onto Stage and assembles SharedSupport there. High Sierra uses additional startosinstall arguments. |
| Big Sur, Monterey, Ventura, Sonoma, Sequoia, Tahoe | Press Enter for the catalogue or provide a matching direct Apple CDN URL ending in /InstallAssistant.pkg. The guest reconstructs the app and SharedSupport.dmg on Stage. |

Check the release, storage and expanded sata2 size. If Apple withdraws an older product or a required file, try **DIY**. Recovery availability, certificate validity and the guest's clock can all affect older installs. A different Recovery image may have a different installer app. Automatic legacy preparation checks for the expected startosinstall before erasing. The standard Reinstall macOS button may download the package again.

### FULL and ASSISTED

Only use these modes on a fresh guest. Read the Apple licence. Type **AGREE** only if you accept it and authorize formatting the new guest disk, then **CREATE**. FULL starts the VM even if you originally selected no. To inspect a stopped guest first, choose ASSISTED with startup disabled.

- **FULL** — Leave the host command running and the console keyboard idle. The wizard waits up to 12 minutes for the four-option Recovery menu in a light or dark window, then tries Command-Shift-T. It checks the VM UUID on each QEMU monitor connection and waits for a per-run visual response from a small guest script before sending its authorization code. Temporary screenshots stay in the private work directory and are removed after reading. The host reports the handoff and exits. Follow subsequent installation progress in the guest console.
- **ASSISTED** — Start the guest if necessary. Select Recovery or macOS Base System in OpenCore. Open Utilities → Terminal in Recovery and run the command below. **Skip Disk Utility.** This also works after FULL stops sending input if preparation has not started. Wait for any pending guest prompt to time out first.

```bash
bash /Volumes/RECOVERY/auto.sh
```

The wizard imports a fresh sparse target with a random first-sector marker. The guest requires three physical disks, exactly one marker match at the requested byte capacity, a writable whole disk and no detected partitions or existing macOS or Stage mounts. It checks the marker again before creating a GUID partition table and APFS macOS volume. Formatting consumes the marker. It checks the APFS physical store, adds Stage in that container, reassembles the package and runs Apple's `startosinstall --volume /Volumes/macOS --agreetolicense`. Only the guest restarts. If the command fails, the helper tries the graphical installer. Select **macOS**, never Stage.

**Sequoia and unmounted Recovery media.** FULL checks /Volumes/RECOVERY before starting its launcher. If the directory is absent, it looks for exactly one whole physical disk labelled RECOVERY, creates the mount point inside the guest and uses mount_msdos in read-only mode. Disk numbering can change between boots. The launcher name is specific to the new VM. It checks for both scripts, every expected installer segment and the release-specific support files before requesting authorization. Allow about 35 seconds for Terminal to receive the command. Leave the keyboard idle during this step.

If the volume is ambiguous, the mount fails or files are missing, stop and inspect the guest console. Do not run auto.sh with incomplete media. The manual read-only mount was confirmed on Sequoia. The automated fallback still needs a live test on newly created FULL media. Existing guests retain their original scripts.

A language picker, unexpected layout, non-US keyboard, unavailable monitor or unsupported shortcut may require ASSISTED. If disk preparation stops, inspect `diskutil list` before doing anything else. Do not rerun formatting after the disk is prepared. If both volumes are ready and Stage is empty, use the MANUAL helper below. If Stage already contains the reconstructed app, launch its InstallAssistant executable instead of staging again. Do not attach extra disks or clone an unconsumed target and its paired Recovery media.

### DIY and MANUAL

1. Type **CREATE** when prompted. Open the console and start the guest if stopped. In OpenCore choose Recovery or macOS Base System. Press Space if auxiliary entries are hidden.
2. In Disk Utility select **View → Show All Devices**. Identify the blank physical target by capacity. Erase only that disk with GUID Partition Map and APFS, naming it **macOS**. Leave OpenCore and RECOVERY intact.
3. For **DIY**, quit Disk Utility and select Reinstall macOS. For **MANUAL**, select the new macOS volume and choose **Edit → Add APFS Volume**. Name the second volume **Stage**, leave quotas unset and quit Disk Utility. Open Utilities → Terminal and run the following command.

```bash
bash /Volumes/RECOVERY/install.sh
```

Choose **macOS** in the local installer. In all modes keep the media attached during guest restarts. Select macOS Installer and later the installed system if OpenCore requires input. Complete Setup Assistant yourself. Keep sata0 for OpenCore. Only after a successful boot can you optionally remove the temporary Stage volume in guest Disk Utility after checking its name and contents.

### Download details

**Space and cache.** For a package of N GiB allow 2 × N + 10 GiB free under /var/cache on the first run and N + 10 GiB on cache hits. VM storage needs the requested target plus N rounded up + 6 GiB for media and firmware. Budget for both allocations if they share a filesystem. For example a 12 GiB package needs 34 GiB of host scratch/cache headroom and an 18 GiB allowance on VM storage beyond the target. The package stays in the private cache keyed by URL. A repeated request resumes a partial download where the CDN supports byte ranges. The wizard still contacts Apple for metadata.

**Progress.** The SSH wizard updates download, verification and staging bars in place. Widen the terminal for byte counts, throughput and estimated time remaining. Resumed downloads include existing bytes in the percentage and count only new bytes for speed. A completed download still needs to pass verification.

**Performance.** The wizard verifies installer chunks and whole-file hashes in one sequential pass, then streams 2 GiB parts directly into FAT32. It sizes sata2 from the actual payload plus overhead, rounded up to whole GiB within the confirmed maximum. Proxmox imports a private copy for each VM. The transfer counter shows logical size and can jump over empty regions of the sparse target. Compare the elapsed times for retrieval and verification, staging, and Proxmox VM creation to identify the slow step on your node.

**Checks.** Catalogue downloads use HTTPS and check supplied package digests and chunk hashes against Apple's HTTPS integrity data when present. The host does not independently authenticate the chunklist signature for InstallAssistant. Direct URLs normally skip catalogue matching and its checks. They depend on HTTPS, size and package structure, with a local SHA-256 for cache reuse. The helper checks hashes with shasum and the package signature with pkgutil when those tools are available in Recovery. Do not bypass signature failures.

**High Sierra package verification.** For Apple product 041-90855 the catalogue SHA-1 matches the compressed XAR table of contents. It differs from the file SHA-1. The wizard checks the table against both the catalogue and the stored XAR checksum, validates member ranges, then checks the archived bytes for InstallESD.dmg, PackageInfo and Scripts against their individual digests. It also records a whole-file SHA-256 for cache reuse. The table checks cover the listed members, not padding or the outer DMG trailer. They do not independently validate a signing certificate. Leave a previously retained package in place and select High Sierra again to recheck it.

**Catalogue digest differences.** For [Ventura 13.7.8 (22H730)](https://github.com/littlebyteorg/appledb/blob/main/osFiles/macOS/22x%20-%2013.x/22H730.json) and [Sequoia 15.8.5 (24H350)](https://github.com/littlebyteorg/appledb/blob/main/osFiles/macOS/24x%20-%2015.x/24H350.json), the observed catalogue Digest differs from AppleDB's independently recorded file SHA-1. For those exact Apple URLs the wizard checks the size, known catalogue value when present, every SHA-256 chunk in the matching Apple HTTPS manifest and the independent file SHA-1. Ventura also has a pinned manifest hash. Changes to the recorded catalogue values for these two products stop installation.

For additional [AppleDB builds](https://github.com/littlebyteorg/appledb/tree/main/osFiles/macOS) listed in `INSTALLERS` with no recorded catalogue digest, the wizard uses the independent whole-file SHA-1 in place of the catalogue SHA-1. It requires an exact Apple URL, size and every SHA-256 chunk from the corresponding Apple HTTPS manifest. The records are bundled with the script. Other catalogue downloads use the supplied digests and integrity data when present. The legacy path additionally checks the signed BaseSystem chunklist before staging. These checks do not establish that a particular installer will boot.

**Retrying a retained installer.** Leave the `.unverified` file in place. Choose the same release and package URL again. The wizard fetches fresh verification metadata and rechecks the retained file before promoting it to the cache. If the catalogue now offers a newer build, paste the original Apple package URL at the installer prompt. Never manually rename a disputed file into the verified cache.

**How it works.** The host reads the XAR archive table, decodes the installer app payload where needed and splits the original package into 2 GiB pieces on the enlarged FAT32 Recovery disk. The guest reconstructs the app on Stage with the entire package as Contents/SharedSupport/SharedSupport.dmg. This follows the [SlickStick Intel media research](https://github.com/mjevange/slickstick/blob/main/docs/intel.md) and uses the [Recovery app launch approach](https://github.com/trihutama/macdmg-on-recovery). No USB device, host mount, network share or host service is needed.

**Limitations.** This is experimental. Apple may still require network access. The development environment uses fixture packages. A direct URL must match the Recovery release and support an HTTPS HEAD request. If RECOVERY is missing, check `diskutil list` and mount the FAT32 volume in Disk Utility. If extraction tools are missing, the app is rejected or the local installer fails, quit it and use Internet Recovery from the same VM. The helper refuses to overwrite an existing Stage/LocalInstaller directory. It does not resume an interrupted guest extraction. No existing VM is retrofitted.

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
   Expect sata0 (96 MiB OpenCore), sata2 (3 GiB Recovery or larger with FULL), efidisk0 (firmware variables) and sata1 (requested size). Check for a backing volume and an attached QEMU disk device. An unused volume, CD-ROM or missing device points to a configuration problem. Boot order alone does not attach disks.
2. In Recovery Terminal run `diskutil list`. A 64 GiB disk is about **68.7 GB**. If listed, show all devices in Disk Utility. Never assume disk0 is the target. If uncertain, stop before erasing.
3. If the target is absent from diskutil but attached in QEMU, check `ioreg -p IOService -w0 | grep -Ei 'AHCI|VirtIO|BlockStorage'`. Try a separate fresh SATA guest if the failed attempt used VirtIO. If SATA also fails, record the PVE and Recovery versions, CPU, controller and redacted disk lines. Do not delete or reassign existing volumes to experiment.

## Safety and diagnostics

If automatic preparation stops before formatting, leave the guest at an empty Recovery Terminal prompt with a US keyboard layout. From a Proxmox SSH session in a reviewed checkout, run `/usr/bin/python3 -I guest.py --check-recovery 402` with your own VMID. Check the selected console and enter the VMID to confirm. This types a fixed read-only disk inspection command in the running guest and displays its results there. It requires the UUID and three SATA disks created by FULL. Leave the keyboard idle until the prompt returns.


**Resume older FULL media after `Stopped: Invalid disk`.** Use this only if the initial disk check stopped before formatting. Leave the guest at an empty US Recovery Terminal prompt. From Proxmox SSH run `/usr/bin/python3 -I guest.py --resume-recovery 402` from a reviewed checkout, substituting your VMID. Check the displayed SATA target before typing `RESUME 402`. This authorizes formatting the fresh marked guest disk and continuing the previously accepted installation. It corrects the original script's disk flags in memory and keeps the original marker and partition checks. It does not recreate the VM or edit the Recovery disk. If formatting already started, inspect the guest console instead.

- One [qm create](https://pve.proxmox.com/pve-docs/qm.1.html) imports the prepared disks and requests optional startup. The wizard rechecks the cluster ID and rejects existing volumes for that ID on the selected storage. It reads back the attachments and target size. It never calls guest deletion, modifies another guest or edits host networking, boot parameters, modules, APT sources or the web UI. No host restart or package installation is performed.
- Temporary work is private and removed on normal exit or handled errors. If creation or startup fails, inspect the PVE task log and guest state before retrying. Partial allocations may remain. There is deliberately no automatic destructive rollback.
- The root-only cache at `/var/cache/osx-proxmox` holds verified downloads, a lock and `create.log`. Keep the log private. For stale Recovery media, move only the corresponding recovery-VERSION directory aside while idle. GitHub assets are pinned by commit and SHA-256. The upstream Apple discovery protocol uses HTTP. The helper checks Apple's signed chunklist and every DMG chunk, including on cache reuse. Signatures do not establish freshness.
- Each guest gets a private copy of the EFI config with a random UUID, synthetic serial and MLB, and a ROM derived from its MAC. These are local identifiers without Apple service guarantees.
- For boot loops, inspect KVM errors and TSC stability on the node. Try two cores in a new guest. If the host reports unhandled MSRs, consult the administrator before considering any host-wide workaround. The wizard only reads the current setting.

## Development and credits

Run from the checkout with Python 3.11+, ShellCheck and mtools. No root or Proxmox is required.

```bash
shellcheck setup install.sh
python3 -B -c 'import guest; print(guest.RECOVERY_SCRIPT)' | shellcheck -
python3 -B -c 'import guest; print(guest.LEGACY_SCRIPT)' | shellcheck -
python3 -B -c 'import guest; print(guest.PROVISION)' | shellcheck -
python3 -B -c 'import guest; print(guest.GATE)' | shellcheck -
python3 -B -c 'import guest; print(guest.MOUNT_RECOVERY)' | shellcheck -s bash -
python3 -B -m unittest -v
```

Tests drive the keyboard wizard in a pseudo-terminal, simulate all nine catalogue selections and run both installer helpers against fixture files and stand-in executables. They mock PVE commands, check conflict handling, input validation and failure paths, edit a copy of the real EFI disk, and read back a FAT32 image containing fixture data. Live Apple delivery, qm imports, ZFS allocation, boot, disk visibility and installation require independent hardware tests. For each reported result include PVE version, CPU, release, storage, controller and whether the installed guest rebooted successfully.

The terminal UI takes inspiration from [SkeuseManager’s CLI](https://github.com/KiwiOnGit/SkeuseManager/tree/cli). The legacy installer layout follows [gibMacOS BuildmacOSInstallApp](https://github.com/corpnewt/gibMacOS/blob/master/BuildmacOSInstallApp.py). The Recovery shortcut and provisioning approach draw on [WSM](https://github.com/mxhm11cr/WSM/blob/869e370b91bfc2ffb1f3ead8d0b87a8e47b6b0c8/src/wsm-runtime/src/provisioner.cpp). Derived from [Gabriel Luchina's OSX-PROXMOX](https://github.com/luchina-gabriel/OSX-PROXMOX/tree/576ea00a631b416232f5e04cdf6274e227ad82d7) and the supplied macos-guest prototypes. Thanks to [Acidanthera](https://github.com/acidanthera/OpenCorePkg) for OpenCore and vit9696 for macrecovery. Existing notices and component licences remain applicable. Apple supplies the Recovery payload separately.
