---
title: "SearXNG"
---

Homepage: [https://github.com/searxng/searxng](https://github.com/searxng/searxng)

A metasearch engine. This role runs it as a private, keyless web-lookup backend for other services on the
NAS: it answers JSON queries on loopback only, searches DuckDuckGo and Qwant News (plus Wikipedia when `searxng_contact_url` is set), and keeps no state.

## Usage

1. Put `vault_searxng_secret_key` (32 characters or more) in your vault.
2. Set `searxng_enabled: true` in your `inventories/<your_inventory>/group_vars/nas.yml` file.
3. Run the playbook with the `searxng` tag.

The service listens on `127.0.0.1:8890` (`searxng_bind_address`, `searxng_port`). It is not reachable from the
LAN, Tailscale or Traefik. Query it with `POST /search` (`q=<text>&format=json`); the HTML page and other formats are off.

## Specific configuration

- Queries arrive only in POST bodies, so no URL carries them; Docker's `local` log driver is capped at 5 MB x 2 files.
- Search traffic leaves the NAS over HTTPS from the house address (the VPN path is not used).
- Hardening: read-only root, memory-only `/tmp`, all capabilities dropped, `no-new-privileges`, 512 MB, 1 CPU, 128 processes, its own Docker network.
- The image is pinned by digest and Watchtower is switched off for it; to update, read a new digest and set `searxng_image_digest`.
- To remove it: set `searxng_enabled: false` and run the same tag. Nothing is lost, as it holds no state.
