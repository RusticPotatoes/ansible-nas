---
title: "NAS storage faults"
---

What to do, and what to watch, when several drives vanish at once. A PCIe SATA add-in card
(for example an ASMedia ASM1166) can wedge its DMA engine after IOMMU page faults. Every drive
on the card then fails together, so it looks like a cable or power fault when no disk is
failing. A reboot resets the card.

## What the roles set

- **`iommu=pt`** (`ansible_nas_kernel_cmdline_args` in `ansible-nas-general`): IOMMU passthrough
  mode, written as a GRUB drop-in. It applies at the next boot. The role never reboots and, by
  default, does not even write `/var/run/reboot-required`, so nothing reboots the host for you:
  you choose the time. (Setting `ansible_nas_kernel_cmdline_flag_reboot: true` writes the marker;
  with `ansible_nas_unattended_reboot` on, the host then reboots itself at the set time.)
- **`nofail` on the Docker data mount, with `RequiresMountsFor`** (`docker_data_mount_guard` in
  `ansible-nas-docker`): a missing data disk no longer holds up boot, and Docker will not start
  without it (or without the disk holding its data-root), so it cannot fill the root disk by
  starting on an empty folder. `RequiresMountsFor` lists the data-root and every mount that gets
  `nofail` (`docker_data_mount_points`). The two are always applied together.

Apply, then reboot at a time you choose:

```sh
make run TAGS=ansible-nas-general,ansible-nas-docker
sudo reboot
```

Check after the reboot:

```sh
cat /proc/cmdline                                  # contains iommu=pt
systemctl show docker -p RequiresMountsFor         # RequiresMountsFor=/mnt/docker/docker-data /mnt/docker
findmnt -o TARGET,OPTIONS /mnt/docker              # options include nofail
```

`systemctl show` prints the paths without a trailing slash, even where the drop-in has one.

## Scrub a btrfs array on demand

A full scrub reads every block and checks its checksum. On a 4 TB array it takes about seven
hours and keeps the disks busy, so start it when the NAS is quiet. It does not wait for the
monthly job (`nas_btrfs_scrub_mountpoints`, `nas_btrfs_scrub_period` in `nas_maintenance`).

```sh
sudo btrfs scrub start -Bd /mnt/media     # -B stays in the foreground, -d prints per device
```

To run it in the background instead, leave out `-B` and `-d` (`-d` only works together with
`-B`) and check on it:

```sh
sudo btrfs scrub start /mnt/media
sudo btrfs scrub status -d /mnt/media     # progress per device, errors found and corrected
sudo btrfs scrub cancel /mnt/media        # stop it; `scrub resume` continues later
sudo btrfs device stats /mnt/media        # every counter should be 0
```

Uncorrectable errors in `scrub status`, or a non-zero counter in `device stats`, mean that you should
restore the named files from backup and look at the disk's SMART data (`sudo smartctl -a
/dev/sdX`).

## Watch for a repeat

The fault leaves these lines in the kernel log before the drives drop. On a host that is
healthy the commands print nothing:

```sh
journalctl -k -b | grep -E 'AMD-Vi.*IO_PAGE_FAULT'                    # this boot
journalctl -k --since "7 days ago" | grep -E 'AMD-Vi.*IO_PAGE_FAULT'  # last week
journalctl -k -b | grep -E 'ata[0-9]+(\.[0-9]+)?: (.*interface fatal error|failed to IDENTIFY|SError)'
```

A hit means the card's DMA is faulting again. Reboot cleanly at a convenient time, before it
wedges, and check that `iommu=pt` is on the kernel command line (`cat /proc/cmdline`). If it
keeps coming back with `iommu=pt` set, move the drives to the board's own SATA ports or replace
the card. After any outage, check `btrfs device stats`, run the scrub above and read SMART.
