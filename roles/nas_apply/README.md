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

## What the runner stands on (installed by the role, root-owned, so the runner cannot change it)

- **Its own ansible**: a venv at `/usr/local/lib/nas-apply/venv` with `ansible-core` pinned exactly
  (`nas_apply_ansible_core_version`, equal to `requirements-ansible.txt`; a test keeps them equal).
  ansible-core's own dependencies are not pinned (as with `make venv`). The runner checks the
  version and stops, saying so, if it differs.
- **Collections and roles**: the pinned ones of `requirements.yml`, installed **offline** from a
  local, hash-pinned cache; the runner never reaches the internet when it applies. `collections.lock`
  (committed; names, versions and the sha256 of each tarball, no code) lists every item. By hand, as
  the normal user, `make collection-cache ENDORA_REPO=<local Endora clone>` fills the cache folder
  (`nas_apply_cache_dir`, default `/mnt/archive/ansible-cache`): Galaxy when it answers, else each
  project's own tag; the private Endora collection is built from the local clone at the pinned
  commit. The role copies the tarballs into the root-owned `/usr/local/lib/nas-apply/cache`, checks
  every hash against the lock before and after the copy and installs with `--offline --no-deps`
  into `/usr/local/lib/nas-apply/ansible/` (empty folders first, `--force` never). A missing tarball,
  a wrong hash, or a lock that does not cover `requirements.yml` exactly stops the role with one plain
  line and installs nothing. The role runs the install only when the lock or `requirements.yml`
  changed; it records the installed lock, and the runner stops at "the collections check" (nothing
  changes) unless the installed set equals the approved commit's lock. A change of a pin means:
  `make collection-cache`, commit the lock, approve, then `make run TAGS=nas_apply`.
- **Inventory**: `/etc/nas-apply/inventory.ini`, this machine over a local connection, no other host.
  The runner stops if it is missing (ansible would otherwise "run" on no hosts).
- **known_hosts**: `/etc/nas-apply/known_hosts` holds the pinned host key of the deploy remote
  (`nas_apply_known_hosts`, GitHub's ed25519 key; a test checks its published fingerprint). The
  runner's git ssh trusts only that file (`StrictHostKeyChecking=yes`, no global known_hosts), and
  the role refuses a `nas_apply_remote` whose host is not listed.
- **Approving** is on the owner's Mac: `make approve KEY=<public key file>` (`misc/approve.sh`)
  signs `approved/<UTC stamp>` on the tip of `origin/develop` and pushes only that tag. It refuses an
  unprotected key file (set `APPROVE_ALLOW_UNENCRYPTED=yes` to accept that), refuses a commit that
  is not on `develop`, and checks that the signed name equals the ref name before it pushes.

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
