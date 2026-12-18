# Installation ISO

`xcraft iso` makes the installation ISO of the distribution, from a snapshot like `xcraft publish --local` makes, of
its architecture only, without the source packages, which the ISO does not have, with nothing else to install, like
[create-install-image](https://github.com/xcp-ng/create-install-image) does for XCP-ng:

- `install.img`, the installer's root filesystem, is installed from the snapshot: its packages, `[iso] installer` in
  `xcraft.toml`, are published with the others. The firmware files no driver names are removed, and the files of
  `iso/installimg/` of the project are added, like its systemd units. Its packages, once installed, are cached in
  `.xcraft/cache/installroots/<arch>/`, by what they are: an ISO whose installer did not change installs nothing;
- the boot files are its kernel, for UEFI, the EFI boot loader the hook puts in `EFI/BOOT/`, like `BOOTX64.EFI`, or
  else grub's image for CDs and its modules, from `grub2-efi-x64-cdboot` and `grub2-efi-x64-modules` of the snapshot,
  and isolinux, for BIOS, configured by the files of `iso/tree/`; `boot/efiboot.img`, which the firmwares boot from,
  has the whole `EFI/` of the tree, with each `efiboot.cfg` there as `grub.cfg`;
- its repository has `[iso] packages`, like `xcp-ng-deps`, and what they need, signed like the snapshot, unless
  `--netinstall`, where the installer gets the packages from the network;
- it is hybrid: it boots with BIOS and UEFI, from a CD or a USB stick.

What is particular to the distribution, like the installer, Xen or the branding of XCP-ng, is made by the hook of the
project, the executable `iso/hook`, which xcraft runs as root in the build environment, on `install.img` then on the
tree of the ISO: see `xcraft/buildenv/scripts/iso.py` for its arguments. `[iso]` names the ISOs:

```toml
[iso]
name = "xcp-ng"
version = "8.99.0"
volid = "XCP-NG_899"  # the name and version, in capitals, with underscores, by default
```

The tools making it, like xorriso and syslinux, are installed in the containers making it, from the packages pinned
for them in the lock, in `iso`, resolved with the build roots. The ISO is `.xcraft/iso/<name>-<version>-<id>-<arch>[-netinstall].iso` by default:
`<arch>` is the RPM architecture, like `x86_64_v2`, and `<id>`, like `4772c1`, identifies what the ISOs are made of,
the same for the full and netinstall ones of all the architectures: the beginning of a hash of their keys, which
cover the packages, the lock and the ISO's configuration.
Images are cached in `.xcraft/cache/isos/<arch>/<key>/`, which those of `.xcraft/iso/` are hard links to, rather than
copies; `xcraft clean` removes those unused for 15 days but those of the checkout: full and netinstall, signed with the default key, with
those of the builds of the storage, or unsigned, of final builds or of the development ones. Both `xcraft iso` and `xcraft vm boot-iso` reuse the matching local
image, then try the trusted remote storage, and only assemble a snapshot and build an ISO on a cache miss. Unless
`--final`, in dev mode, its snapshot keeps the signatures of our builds, the developer's, CI's for the builds fetched
from the storage, rather than signing them again, and the ISO imports the keys of all their signers, published next
to the snapshot's key as `RPM-GPG-KEY-<fingerprint>`. A cache
hit needs no build containers or signing secrets. The key covers package inputs and the whole of both locks, on all
the architectures, as the build keys do, read before the build IDs are computed again, ISO templates and
configuration, the build recipe and its format, architecture, netinstall and volume-id options, and signing identity.
Local edits invalidate it; the publish stage, remote credentials and output path do not affect it.

Like `xcraft build`, `xcraft iso` and `xcraft vm boot-iso` take the development builds of the packages whose build ID is not
the main branch's, see [Development builds](builds.md#development-builds), with `--dev NAME`, or final builds with `--final`: the
ISO is the one of what `xcraft build` just made, without building them again as final ones. Its key covers the
suffixes of the development builds, and its name has their identifier, like `<name>-<version>-<id>.dev-<arch>.iso`;
it is never taken from the remote storage, nor pushed to it, like them. Of final builds, without `--key`, when the
ISO signed with the default key, like the developer's, is neither cached nor in the remote storage, the one CI
published, signed with a key of `trusted_keys` of the storage, is taken rather than made. The ISOs are always signed:
without a key, the developer's is made, as for the builds of dev mode.

The cache of a full ISO also has, in `repository/`, the files of its root that the installer reads in a network
repository, `.treeinfo` and the key file it names, for the publications to put them in the repositories of the
netinstall ISO, see [Publishing](publishing.md).

`xcraft push isos` uploads cached images matching the checkout, with signed manifests like RPM builds.
Publishing ISOs also populates this keyed remote cache, independently of the dated snapshots.

Repository assembly caches successful RPM signature and installability checks locally. Signature checks are keyed
by the RPM's bytes, trusted keys and verification environment. Installability checks are keyed by the ordered
repositories' RPM contents and checker environment. Changed packages, keys or verification recipes are checked again.

`xcraft publish` publishes both ISOs, with the packages and netinstall, with the snapshot: see
[Publishing](publishing.md).

## Booting the installer locally

`xcraft vm boot-iso` reuses or downloads the ISO matching the checkout, building it on a cache miss, and
boots it in QEMU/KVM. It currently supports x86_64 and x86_64_v2, with UEFI boot, 8 GiB of RAM, four virtual CPUs,
and two 80 GiB sparse qcow2 disks in `.xcraft/vm/<arch>/`: `disk.qcow2`, where the installation goes, and
`disk2.qcow2`, blank, for the tests needing a second disk, like a software RAID or a storage repository of its own. The
second disk is on the same controller, `sdb` or `nvme1n1`. QEMU ignores the flushes of the guest to the disks, which
makes the installation faster, but a crash of the host may lose them.

```bash
xcraft patchset /path/to/host-installer --package host-installer --base <ref>
xcraft vm boot-iso                            # reuse, fetch or build the matching ISO, then run the installer
xcraft vm start                               # boot the resulting installation, without the ISO
xcraft vm boot-iso --iso /path/to/image.iso   # boot an existing ISO
xcraft vm boot-iso --iso https://host/x.iso   # boot an ISO downloaded for this boot only
xcraft vm boot-iso --stage pr-123             # boot the ISO published in a stage of the main storage
```

`--iso` takes a URL too, like the one of an ISO of another source, downloaded to a temporary directory of
`.xcraft/tmp/`, which is removed when `xcraft vm boot-iso` exits: QEMU keeps reading it then, after `--background`. Nothing
checks it, as with a file. `--stage` boots the ISO of the architecture that `SHA256SUMS` lists in
`isos/<release>/<stage>/latest/` of the storage of `--from`, `main` by default, through its public URL, downloaded like
the one of a URL. With `--netinstall`, it boots the netinstall ISO of the stage, whose installer installs from the
repository of the same stage, `repos/<release>/<stage>/latest/base/<arch>/`: nothing is served then, so it allows
`--background`.

The disk persists between runs and is never resized or recreated automatically. `xcraft vm boot-iso` boots the ISO even when
the disk has an installed system, whose boot entry the UEFI firmware variables would put first: the ISO is first in
the boot order QEMU gives the firmware, with BIOS and UEFI alike. Use `--disk /path/to/new.qcow2`
for a fresh installation, with `--disk-size 100G` to change the size of the new disks. The second disk stays in the
directory of the VM. The installer VM exits when it
requests a reboot, which tells the installation finished: `xcraft vm boot-iso` ends then with a ✓, and fails when the VM
stops otherwise, from the reason QEMU gives, like a power-off, or a kernel panic with the pvpanic driver of the
guest; or a panic of the kernel or of Xen on its serial console, which stops the VM: pvpanic does not tell those of
dom0, nor of Xen, which would reboot like the installer. `xcraft vm boot-iso --start` boots its disk then, in the same VM, which ejects the ISO: its window stays, and
`serial.log` has the installer's output, then the boot of the installed system. Otherwise, `xcraft vm start` boots its disk, with the options of `xcraft vm boot-iso`, its firmware variables
and its SSH port, if still free; `--memory`, `--cpus` and `--ssh-port` change them. It returns once QEMU runs, and
`xcraft vm wait` waits for the boot; `--foreground` waits for QEMU to exit instead, and stops it on Ctrl-C or a panic. The project lock covers startup, then is released so packages
can be edited and rebuilt while the VM runs.

`--netinstall`, without `--stage`, boots the netinstall ISO, always made here, as its repository is the local snapshot it is made of:
`base/<arch>/` of `.xcraft/publish/`, with the files of the full ISO that the installer reads there, `.treeinfo` and
the key file it names, the full ISO made too unless cached. `xcraft vm boot-iso` serves it over HTTP, on a free port of the
loopback, which the VM reaches at `http://10.0.2.2:<port>/` on the user network of QEMU: it shows that URL, to type in
the installer, or gives it as the `source` of the answer file with `--unattended`. It serves it for as long as it runs,
so not with `--background`.

`--kernel-args` adds arguments to the kernel command line of the default entry of the ISO's GRUB menu, in GRUB's
editor, then waits for the kernel booted with them. `--unattended` installs with the answer file of `unattended` in the
`[iso]` section of `xcraft.toml`, relative to the project, which does not change the ISO:

```toml
[iso]
unattended = "unattended.xml"
```

QEMU itself serves it to the installer, at `http://10.0.2.100/unattended.xml` on its user network, which
`rt_answerfile` on the kernel command line gives: for as long as the installer runs, even after `xcraft vm boot-iso
--background` returned. With `--start`, the installed system does not get it, with its root password. `log_console=hvc1` writes the installer's log to a virtio console, which QEMU writes to `install.log` of
the session, as the installer runs on the screen: xcraft vm boot-iso fails unless it says the installation succeeded. Dom0
drives the console itself, while the serial console goes through Xen, a byte at a time, which slowed the installation
down by ~5 s. `--answer`, repeatable, changes it first: `NAME=VALUE` sets the text of the element `NAME` of the
installation, `NAME.ATTR=VALUE` an attribute of it, each added when missing, and `.ATTR=VALUE` an attribute of the
installation, like `.mode=upgrade`. The names are those of the answer files
of the installer:

```bash
xcraft vm boot-iso --unattended   # then xcraft vm start
xcraft vm boot-iso --unattended --start   # the same, at once
xcraft vm boot-iso --unattended --answer primary-disk.fs-type=ext4 --answer keymap=fr
xcraft vm boot-iso --unattended --answer system-snapshot.name=installed
```

`--fast` changes it with the answers of `fast` in `[iso]`, before those of `--answer`, for a faster installation, without
what the tests do not need, like the checks of the signatures:

```toml
[iso]
unattended = "unattended.xml"
fast = ["bootloader.fallback=false", ".gpgcheck=false", ".repo-gpgcheck=false"]
```

For another answer file entirely, `--kernel-args 'rt_answerfile=<url>'` gives its URL.

The firmware boots the entries of its variables first, like the one of a previous installation: use a new session,
with `--vm-dir`, to install again.

OVMF firmware is detected in common distribution locations. Use `--firmware-code` and `--firmware-vars` together
to supply another CODE image and VARS template. The template is copied only once to the session's `OVMF_VARS.fd`;
that writable copy persists across installer and installed-disk boots. `--bios` selects legacy BIOS explicitly.

`--memory` sets RAM in MiB, and `--cpus` sets the CPU count. `--disk-bus` puts the disk on another controller than the SATA of q35 on x86 and the virtio-scsi of aarch64: `scsi`, virtio-scsi, or `nvme`, to install on NVMe. `--unattended` answers the first disk as the primary disk, by its link in
`/dev/disk/by-id`: the kernel may find the two disks in any order, so `sda` or `nvme0n1` may be the second one. `xcraft vm start` keeps the controller. `--headless` disables the display window; use `xcraft vm`
for console access. `--background` returns once the control monitor is ready, keeping the window unless `--headless`. A foreground
VM stops on Ctrl-C. The default accelerator is KVM, which needs access to `/dev/kvm`, and on aarch64 nested
virtualization, for Xen to run at EL2 (`kvm-arm.mode=nested`), with QEMU 10.1 or later; otherwise, `--accel tcg`, the
default then, uses slower software emulation. With KVM, QEMU exposes the host CPU, including nested virtualization when
enabled on the host.

Networking uses NAT with an emulated e1000 NIC. Once SSH is running in the installed host, connect with
`ssh -p 2222 root@127.0.0.1`, or the port `xcraft vm boot-iso` shows: the first free one from 2222, as another VM may use it.
`--ssh-port` gives the forwarded localhost port, or disables forwarding with `0`.
Extra QEMU arguments can be supplied individually, like `--qemu-arg=-display --qemu-arg=gtk`.

### Controlling a session

Each session retains `session.json`, `qmp.sock`, the `serial.in` input FIFO, `serial.log`, `qemu.log`, and the
`install.log` of an unattended installation alongside
its disk and firmware variables. Serial capture starts with QEMU and continues while no agent is connected. A new
launch archives the previous transcripts. A second launch in a running session is rejected.

```sh
xcraft vm boot-iso --background --iso /path/to/image.iso
xcraft vm status                       # whether it runs, what it boots, its machine and SSH; --json for all
xcraft vm console --wait 'Select Keymap' --timeout 90
xcraft vm text --escape '\t\r'         # serial input, interpreting backslash escapes
xcraft vm text --enter 'some text'     # literal UTF-8 followed by Enter
xcraft vm key ctrl alt f2              # physical QEMU key-code chord
xcraft vm text --physical --enter 'tail -60 /tmp/install-log'
xcraft vm screenshot /tmp/installer.png
xcraft vm logs /tmp/installer-diagnostics
xcraft vm stop                         # the ACPI power button, then at once after --timeout; --force at once
xcraft vm start                        # the installed disk, without the ISO; --foreground waits
xcraft vm wait                         # until the boot finished; --reboot after a reboot
xcraft vm ssh-copy-id                  # your SSH key for root, asking its password once
xcraft vm ssh                          # a login shell in the VM, or: xcraft vm ssh rpm -qa --last
xcraft vm destroy                      # stopped, and its session deleted, with its disk: asks first, but --yes
```

`ssh` and `ssh-copy-id` reach root on the SSH port of the VM, on localhost, without checking its host key, which each
installation changes; like ssh, `ssh` gives the remote shell its command as one line, and exits with its code.
`ssh-copy-id` gives the root password of the answer file, when it has it in clear. `--ask-password` lets ssh ask for it
instead, like after it changed, on the terminal or to sshpass: `sshpass -p PASSWORD xcraft vm ssh-copy-id
--ask-password`.

`wait` waits until ssh reaches the VM, then until systemd finished the boot, and shows its state, its time and the
failed units. It exits with 0 when the state is `running`, and 1 otherwise, like `degraded` when a unit failed. Each
wait records the ID of the boot in the session. After a reboot, `--reboot` skips that boot, which ssh may still reach
while it goes down, and fails when it keeps running without going down for a minute. It fails once the serial console shows a panic of Linux or Xen, which the next wait no longer
reports. It logs in like `ssh-copy-id`, and saves a diagnostics bundle on a panic or a timeout, like `console`.

`console` renders the current 80-by-24 serial screen and waits for output stability. A wait timeout prints the screen,
saves a diagnostics bundle in the session directory, and fails. Physical typing uses the US keyboard layout, which
is useful for diagnostic shells that do not read serial input.

Use `boot --vm-dir /tmp/my-vm` for a separate session, then `xcraft vm --vm-dir /tmp/my-vm <command>` to attach,
even outside the project. Otherwise both commands select `.xcraft/vm/<arch>`; use `--arch`
to select another architecture. Both options can also follow the subcommand. A custom `--disk` changes the disk path, not the session directory.

`vm logs` creates a new directory with the launch details, raw logs, rendered console, and a screenshot/status when
the VM is reachable. It also works after QEMU exits. Guest files such as `/tmp/install-log` require access inside the
guest; the `installer-vm` skill in `xcp-ng-dist` includes a retrieval helper. SSH forwarding does not enable guest SSH.
