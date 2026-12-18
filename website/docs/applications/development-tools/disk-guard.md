# Disk guard

Keeps each T3 Code remote's disks from filling, so it runs indefinitely without anyone cleaning
up after the agents. `t3.yml` installs it on every machine in the `t3` group: a script and an
hourly systemd user timer that

- **caps build output**: cargo `target` folders (only those holding cargo's `CACHEDIR.TAG`)
  under `disk_guard_roots`, and build folders of any name directly inside `disk_guard_cargo_dirs`
  (where `CARGO_TARGET_DIR` points, e.g. `/mnt/scratch/cargo/<worktree>`; marked by the tag or
  by cargo's `.rustc_info.json`), are deleted once unused for `disk_guard_target_max_age_days`, then the
  least recently used go until their total is under `disk_guard_target_cap_mb`. A folder
  written to in the last `disk_guard_active_minutes` is never touched. Machines in the
  `builders` group keep up to 60 GB for 3 days; any other machine is not for building, so 2 GB
  for a day;
- **cleans build scratch**: an entry directly inside a `disk_guard_stale_dirs` folder
  (`/mnt/scratch/builds` after 24 h, `/mnt/scratch/tmp` after 6 h) is deleted once its newest
  file (modification or change time) is older than its `max_age_hours`, with one journal line
  per path. It is kept when a process of the same user has a file open or works inside it, when
  it holds a git checkout (`.git`) anywhere inside, when it is a mount point, when its name
  starts with `_` or `.` (e.g. `_kept-receipts`), or on any error while checking it. Other
  users' processes cannot be seen; the line counts them. Run
  the script by hand with `DISK_GUARD_DRY_RUN=1` to only list what it would delete;
- **prunes old logs**: files older than `disk_guard_log_max_age_days` under `disk_guard_log_dirs`
  (T3's provider logs by default);
- **alerts early**: when a disk in `disk_guard_mounts` reaches `disk_guard_alert_percent` (80%),
  it says so in the journal and, if a topic is set, on [ntfy](https://ntfy.sh), at most once
  every `disk_guard_alert_every_hours`. If `disk_guard_announce_command` is set, it also speaks
  one short line ("Disk alert: the scratch disk is at 85 percent.", named by the last folder of the mount, since a spoken path becomes "a file") through that command, at most
  once per mount every `disk_guard_alert_every_hours`. The line is added as the command's first
  argument, then `--source disk-guard`; the command is run without a shell. A command that is
  missing, failing or slow is noted in the journal and never breaks the run (a line that was
  not spoken is tried again next hour). `disk-guard --say "line"` speaks one line the same way,
  for a unit that reports a failure.
- **checks other machines' root disks** over ssh, when `disk_guard_remote_hosts` is set: a
  read-only `df -P /` per host (`BatchMode`, short `ConnectTimeout`, a fixed command), judged by
  the same threshold and spoken the same way, at most once per host every
  `disk_guard_alert_every_hours` ("Disk alert: the Example root disk is at 85 percent."; the
  label is what is spoken, never an address). An unreachable host is one journal line ("could not
  check the Example disk"), never spoken and never fatal. The key is whatever ssh already uses for
  the destination.

Docker's own build cache is capped separately, on build machines, by `build_host_build_cache_keep`.

## Usage

From the laptop, with the ntfy topic in the environment (it is never written to a tracked file):

```sh
export DISK_GUARD_NTFY_TOPIC=<your-topic>
export DISK_GUARD_ANNOUNCE_COMMAND="<path to a command that speaks a line>"  # optional
export DISK_GUARD_REMOTE_HOSTS="Example=user@example.com"  # optional: label=ssh-destination, space separated
make t3 EXTRA="-K --tags disk_guard"
```

See what it did: `journalctl --user -u disk-guard` on the machine.

## Specific Configuration

`disk_guard_root_lv_size` (e.g. `200g`) grows the root logical volume to that size when set,
for an install whose volume group has unallocated space (Ubuntu's installer often leaves much
of the disk free); it needs sudo and never shrinks the volume. Check first with `sudo vgs`:

```sh
make t3 EXTRA="-K --tags disk_guard -e disk_guard_root_lv_size=200g --limit <host>"
```
