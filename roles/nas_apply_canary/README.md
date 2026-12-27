# nas_apply_canary

The positive control of the scheduled runner (`nas_apply`): one text file,
`{{ docker_home }}/nas-apply-canary/canary.txt` (`/mnt/docker/nas-apply-canary/canary.txt` by
default), kept exactly as the role writes it. It is classified `auto` in `auto-apply.yml`, so the
runner restores it by itself. It is outside `/home` so the runner's service can see it.

No port, no container. Edit the file by hand on the NAS and the next run says "fixed 1 drifted
thing" and puts it back; `chattr +i` on it makes the apply fail, which proves the stop-and-latch.

## Variables

| Variable | Default | What it sets |
| --- | --- | --- |
| `nas_apply_canary_enabled` | `true` | `true` keeps the file; `false` removes it and its folder. |
| `nas_apply_canary_directory` | `"{{ docker_home }}/nas-apply-canary"` | The folder. |
| `nas_apply_canary_path` | `"{{ nas_apply_canary_directory }}/canary.txt"` | The file. |
| `nas_apply_canary_text` | one plain line | What the file holds. |
