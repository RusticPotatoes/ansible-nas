# searxng

Runs SearXNG, a metasearch engine, as the keyless web-lookup backend for Endora's core. It answers JSON queries on
loopback only, searches DuckDuckGo and Qwant News (plus Wikipedia when `searxng_contact_url` is set) and keeps no state.

- Enable: `searxng_enabled` (default `false`). Needs `vault_searxng_secret_key` (32+ characters) in vault.yml.
- Address: `searxng_bind_address` (`127.0.0.1`) and `searxng_port` (`8890`). Not behind Traefik, not on Tailscale, not on the LAN.
- Image: `searxng_image_name` pinned by `searxng_image_digest` (multi-arch index digest).
- Limits: memory `512m`, `1.0` CPU, `128` processes, read-only root, `/tmp` and `/var/cache/searxng` in memory, no capabilities, `no-new-privileges`.
- Logs: Docker `local` driver, `5m` x 2 files.
- Rollback: `searxng_enabled: false` and the same tag removes the container, network and settings file.

Application page: `website/docs/applications/other/searxng.md`.
