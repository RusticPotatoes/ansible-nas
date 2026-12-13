---
title: "Scheduled jobs on the NAS"
---

Everything that runs on the NAS by itself is one of `nas_maintenance`'s scheduled jobs, listed in
`nas_scheduled_jobs` (`roles/nas_maintenance/defaults/main.yml`) with what it does and why. No
other role installs a systemd timer or a cron job: the fork's lint rule `nas-scheduled-job` fails
one that does, so nothing runs on a schedule without a reason written beside it.

| Job (systemd unit) | Switch | Schedule | Why |
| --- | --- | --- | --- |
| `ansible-nas-docker-prune` | `docker_prune_enabled` | `docker_prune_interval` (weekly) | Unused images, stopped containers and build cache fill the Docker disk; volumes are kept. |
| `ebook2audiobook-auto-convert` | `ebook2audiobook_auto_convert_enabled` (and the app on) | every `ebook2audiobook_auto_convert_interval` (30m) | New ebooks become audiobooks without anyone starting a conversion. |
| `gluetun-stack-restart` | `gluetun_periodic_restart_enabled` (and gluetun on) | every `gluetun_periodic_restart_interval` (2h) | A workaround for VPN stalls; whether it is still needed is being measured. |
| `nas-db-dump` | `nas_db_dumps_enabled` | `nas_db_dump_time` (01:30 nightly) | A consistent logical copy of each database for backups. |
| `healthchecks-ping` | `healthchecks_enabled` | every `healthchecks_ping_minutes` (15) | An outside service raises the alarm when the NAS stops pinging it. |
| `agent-config-update.timer` (user unit on each T3 remote, not the NAS) | `agent_workspace_enabled` | hourly | Keeps the agent configuration clones on the T3 remotes current, as the Mac's launchd job does; see [Agent workspace](../applications/development-tools/agent-workspace.md). |

The weekly Docker prune removes every image no container uses, so an image that is only
started on demand (for example one pinned by digest and run with `--pull never`) is removed
between runs. List such images in `docker_prune_keep_images` (default empty, in
`roles/ansible-nas-docker/defaults/main.yml`), for example `["python@sha256:<64 hex digits>"]`.
For the length of the image prune the job gives each a container that is created and never
started, then removes it; everything else is pruned as before. If a listed image is not on the
NAS, the image prune is skipped and the job fails, so the gap shows in `systemctl --failed`
instead of an image being lost. Only one prune runs at a time (an overlapping run exits at once),
and list an image once, by one reference: an image with several tags can lose a tag.

Each job keeps its app's switch: set it in your inventory as before. A job that is off has its
timer stopped and disabled. Running an app's tag (`make run TAGS=gluetun`) brings its job in line
too, as does `TAGS=nas_maintenance` for all of them.

The gluetun stack is out of Watchtower's nightly updates (its containers carry
`com.centurylinklabs.watchtower.enable: "false"`); its pinned images are updated by the playbook
with `make run TAGS=gluetun`, which recreates gluetun and then every container on its network. To
bump a tag, set the app's `<app>_image_version` and run that tag: see
[Gluetun's updates](../applications/download-tools/gluetun.md#updates).

To see them on the NAS: `systemctl list-timers 'ansible-nas-*' 'ebook2audiobook-*' 'gluetun-*' 'nas-*' 'healthchecks-*'`.

## Adding one

Add the job to `nas_scheduled_jobs` with its `name`, `description`, `why`, `enabled`, a schedule
(`on_calendar`, or `every` for an interval) and its script under
`roles/nas_maintenance/templates/jobs/`; add its row here.
