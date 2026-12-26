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
