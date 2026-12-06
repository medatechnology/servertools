# deploy-tools TUI

Optional Textual UI over the same core/CLI. The CLI remains one file and
stdlib-only; this UI is a separate, optional dependency.

## Install and run

```bash
python3 -m pip install -r requirements-tui.txt
python3 deploy-tools-tui.py
python3 deploy-tools-tui.py --caddy-root /opt/dockdata/caddy
python3 deploy-tools-tui.py --services-dir /srv/apps
```

The UI refuses to start with a problem card if Textual is missing or is not
8.2.x. The CLI still works normally without Textual.

## What it shows

- Health bar: Docker/compose versions, Caddyfile, app/error/warning counts.
- App table: app, state, container count, issue counts, service root.
- Detail tabs: Overview, Containers, Issues, Networks, Volumes, Domains, Git.
- Log pane: commands, streaming output, and the same problem cards as the CLI.
- Settings: Caddy root, extra service roots, data root, command timeout, log
  lines, theme, dry-run default, audit on/off.

## Keys

| Key | Action |
|---|---|
| `r` | refresh truth |
| `d` | doctor selected/all |
| `g` | doctor --check-git |
| `a` | add-network (preview first) |
| `m` | migrate volume |
| `e` | export |
| `i` | import |
| `f` | fix --fix-all |
| `s` | settings |
| `p` / `u` / `o` | problems / running / stopped filter |
| `v` | cycle sort |
| `c` | copy selected fix |
| `y` | copy log |
| `t` | toggle theme |
| `/` | focus filter |
| `?` | help |
| `:` | command palette |
| `x` | cancel a running command |
| `q` | quit |

Keys that type a letter do not fire while a filter/input/select is focused.

## Confirmation model

- Every mutating action opens as **Dry run** (the focused default).
- Apply is a separate button. `--yes` is appended only after Apply is chosen.
- Destructive actions (import, fix apply, migrate apply) show a second
  Confirm dialog; its default is Cancel.
- Import apply requires typing the app name before Apply works.
- Preview commands never contain `--yes`.
- The command palette strips any user-typed `--yes`/`-y` and applies the same
  preview/confirm policy.

## Missing / broken states

- Textual missing or unsupported: install/upgrade card, exit 2.
- Docker daemon/CLI/plugin missing: full problem card, Retry, no fake empty UI.
- A refresh failure after a good load keeps the last inventory and marks it
  `STALE <time>`; it does not blank the screen.
- No apps: roots scanned, Settings/Search actions.
- Caddy missing: apps still shown; a banner lists the paths searched.
- Broken compose: app is `BROKEN`, docker's stderr is in Overview/Issues.
- Missing external network: Issues row with available networks and reuse/create.
- Unknown volume size: `?`, no false low-disk blocker.
- No git / no remote / unreachable remote: explicit text, no crash.
- Bad bundle: refused before any write.
- Corrupt ledger/config: warning + defaults + preserved corrupt file.
- Terminal smaller than 80x24: resize warning, no broken layout.
- Child timeout/cancel: killed, recorded, UI recovers.
- Unwritable audit log: warning only; the command continues.

## Config and audit

Config (optional): `~/.config/deploy-tools/config.json` or `$XDG_CONFIG_HOME`,
override with `--config` / `INVENTORY_CONFIG`; `--no-config` ignores it.
Precedence: CLI > env > config > defaults. The Settings screen validates,
repairs permissions to 0600, and has reset-to-default (Cancel is the default).

Audit: `~/.local/state/deploy-tools/audit.jsonl`, 0600, one redacted JSON line
per CLI/TUI action, 5 × 1 MiB rotation. Disable with `--no-audit` or
`audit_log: false`.

## Safety properties

- Mutations call the same CLI, as an argv array; no `shell=True`.
- Paths/domains are rendered as Rich `Text`, stripped of ANSI/control chars.
- Tokens/PATs are redacted from logs and audit.
- Refresh and long actions run in worker threads; the UI stays responsive.
- No polling, no auto-remediation, no automatic `--yes`.

## Tests

```bash
python3 deploy-tools-tui-check.py
```

Headless tests use a fake loader and runner (no Docker, no writes):
boot/empty/error/stale states, table/filter/detail, every modal argv,
preview-vs-apply, typed import confirmation, cancellation, tiny terminal,
screenshot export, and one real `search` subprocess.
