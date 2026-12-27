# nas_apply

The NAS brings its settings to the owner's last signed tag by itself, every day. The runner
(`files/nas-apply`) only ever applies a tag `approved/<UTC>` signed by the owner's key (kept on
the owner's laptop, never on the NAS), pointing at a commit on `develop`, at or after what it
last applied. A change that touches anything outside `roles/<auto role>/`, `docs/`, `website/` or
`tests/` waits for the owner. Off by default (`nas_apply_enabled: false`).

Order of a run: lock, pause, latch, fetch, verify the newest tag (its signed name must equal its
ref name), hold check, syntax check, check, backstop, apply in a detached worktree, second check.

- **Pause** a run: `touch /var/lib/nas-apply/control/pause` (group `nas-apply-ctl`).
- **A stop in the apply phase** latches: runs stay paused until the owner runs
  `sudo -u nas-apply /usr/local/sbin/nas-apply clear --config /etc/nas-apply/config.ini`.
- **Status**: `/var/lib/nas-apply/status.txt`, one plain line.
- **Vault**: the owner copies `vault-pass` and `vault.yml` to `/etc/credstore/nas-apply.vault-pass`
  and `/etc/credstore/nas-apply.vault.yml` (root, 0600) by hand; the role only creates the folder.
- **First run of the role** (before `/run/nas-apply` exists): `make run-remote TAGS=nas_apply LOCKCMD=`.

## What may run by itself (`auto-apply.yml`)

`auto-apply.yml` at the repository root lists every role of `nas.yml` as `auto` or `hold`, with a
one-line reason; a role that is not listed is held. Only `auto` roles are selected, each by its own
unique role tag (`--tags`); each held role's own unique tag goes in `--skip-tags` (never a task's
tag, never a shared group tag such as `ai`, `gluetun`, `ansible-nas` or `skip_ansible_lint`, and
never the VPN stack's `vpn-download-stack`, whose read-only `always` tasks must keep running).
A change to `auto-apply.yml` waits for the owner like any other control file.
`tests/test_nas_apply_gap.py` checks that every role is classified, every tag is unique, the seed
hold list is held, every `auto` role selects at least one task, nothing held is selected, and that
each `auto` role passes the typed gap test (`tests/nas_apply_gap.py`: no host-changing module, no
write under `/etc`, `/usr`, `/boot` or `/run`, no privileged, host-network, docker-socket or
floating-image container). Today only `nas_apply_canary` is `auto`; the rest are classified after
the check-only baseline (slice S2).

## What a run may not hide

- **Backstop** (stricter only): after the check, the run stops, "nothing changed", on a `command`,
  `shell`, `raw` or `script` task that check mode skipped or reported changed; any changed task of
  a host-changing module (user, group, systemd, apt, mount, ufw, ...); any changed file under
  `/etc`, `/usr`, `/boot`, `/run` or `/var/lib/nas-apply`; any container image that moves to
  another major version (or cannot be compared). It runs before "all in step", so a skipped
  command can never pass as "nothing to do".
- **Logs**: the runner never passes `--diff`. Its stdout callback (`nas_apply_json`, installed under
  `/usr/local/lib/nas-apply/callback_plugins/`) prints only task, role, module, changed, failed,
  skipped, written paths and image changes: no invocation, module arguments, diff, environment,
  output or message. Before a log is written to `private/logs/` (0600) the runner checks that no
  string of 8 or more characters from the decrypted vault, and not the vault password, is in it;
  a hit (or a vault it cannot read) withholds the log and the status line says "log withheld".
- **The vault** reaches the runner only as the two systemd credentials (`LoadCredential=`). The
  role creates `/etc/credstore` (root, 0700) and never copies anything into it, least of all from a
  home folder: the owner places both files once by hand. The gluetun restart job reads the same
  `/etc/credstore/nas-apply.vault-pass`, so the old password file in a checkout can be deleted.
