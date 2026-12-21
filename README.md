# servertools

Collections of tools for servers — mostly shell scripts and small apps.

## Contents

- `caddy/` — run Caddy as a reverse proxy (compose + site templates).
- `docker/` — Docker daemon config and small helper scripts.
- `check-*.sh` — read-only checks: cron/timers, Caddy sites, disk, Docker/OS space.
- `cloudflare-tool.sh` — Cloudflare DNS/tunnel helper (token from `CLOUDFLARE_API_TOKEN`).
- `generate-random.sh`, `remove-teleport.sh`, `reset-git.sh` — one-shot maintenance helpers.
- `vps/` — Docker/Caddy **inventory, drift detector and safe migrator** (Python stdlib;
  optional Textual TUI). `export`/`import` can also re-point an app's domains
  at the new VPS through Cloudflare using `$CLOUDFLARE_API_TOKEN` or a
  `chmod 600` `~/.cloudflarekey`. The TUI shows its last cached snapshot
  immediately while refreshing in the background. Start at
  `vps/deploy-tools-spec.md`.
- `S-Stack/` — portable **coding standard** + copy-ready templates for new projects.
  Start at `S-Stack/README.md`.

## Safety

- No credentials, tokens, or private keys are stored in this repository. Tools read
  them from environment variables or the host's credential store.
- Examples use placeholder domains and documentation-only IP ranges.
- Review any script before running it as root. Mutating tools default to dry-run and
  ask before changing anything.
