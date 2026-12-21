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

If Textual is missing or not 8.2.x, the launcher prints a problem card and, in
an interactive terminal, asks whether to install the supported version and then
restarts itself. Declining (or a non-interactive run) exits 2. If
`deploy-tools.py` is not next to the TUI, it asks for its path. The CLI still
works normally without Textual.

## What it shows

- Health bar: Docker/compose versions, Caddyfile, app/error/warning counts.
- App table: app, state, container count, issue counts, service root.
- Detail tabs: Overview, Containers, Issues, Networks, Volumes, Domains, Git.
- Log pane: commands, streaming output, and the same problem cards as the CLI.
  It takes ~50% of the height by default; `Ctrl+↑` / `Ctrl+↓` resize it and the
  height is saved to the config (`log_height`).
- Settings: Caddy root, extra service roots, data root, command timeout, log
  lines, log pane height, extra bundle folders, compose cache on/off, theme,
  dry-run default, audit on/off. Saving applies the Caddy root and service
  roots immediately (no restart), then refreshes.

## Help on screen

Press `h` (or `?`) for the help page. It explains what each action is for in
plain language (health check vs. git check vs. network vs. repair), the safety
model, and where config/audit/cache live.

## Keys

| Key | Action |
|---|---|
| `r` | refresh truth |
| `d` | health check (doctor) for the selected app |
| `g` | git check (`doctor --check-git`, network, 10s) |
| `a` | network (add-network, preview first) |
| `m` | volume → folder (migrate-vol) |
| `e` | export |
| `i` | import a bundle (picker opens immediately) |
| `f` | repair (fix --fix-all, preview first) |
| `s` | settings |
| `p` / `u` / `o` | problems / running / stopped filter |
| `v` | cycle sort |
| `c` | copy selected fix |
| `y` | copy log |
| `t` | toggle theme |
| `/` | focus filter |
| `h` / `?` | help page |
| `Ctrl+↑` / `Ctrl+↓` | bigger / smaller log pane (saved) |
| `:` | command palette |
| `x` | cancel a running command |
| `q` | quit |

The footer uses plain labels (Health check, Git check, Network, Volume→folder,
Export, Import, Repair) so the actions are guessable before reading the help.
Keys that type a letter do not fire while a filter/input/select is focused.

## Closing dialogs (no keyboard traps)

- The help page closes with `Esc`, `q`, `h`, `Enter` (on the focused Close
  button), the **Close** button, or by clicking the dimmed area outside the
  dialog. Its Close button is pinned below the scrolling text, so it is always
  visible even on short terminals.
- Every other dialog closes with `Esc` (or its Cancel/Close button/background
  click); the app restores focus to the app table after a dialog closes, so key
  bindings keep working.
- If a widget ever swallows `Esc`, the app has a last-resort handler that closes
  the active dialog instead of leaving the UI stuck. A dialog with no close
  handling at all is covered by the same fallback (and by a test).
- If keys ever feel unresponsive, click the dimmed background once; focus is
  re-pointed at the app table.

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

- Textual missing or unsupported: install/upgrade card, then an install prompt
  when interactive; no silent exit on a TTY.
- Docker daemon/CLI/plugin missing: full problem card and a **Recovery dialog**
  with Retry / Open Settings / Quit, never a fake empty UI.
- No apps found: asks you to locate the folder, open Settings, retry, or
  continue; the same prompt is not repeated on every refresh.
- Caddyfile not found: asks you to locate it (or open Settings/continue) once;
  locating it applies immediately (no restart) and is saved to config.
- An app whose compose file/root inventory marked `NO_COMPOSE`: asks you to
  locate the folder, open Settings, or continue when it is selected.
- Docker socket, `/etc/localtime`, read-only and single-file config binds are
  never called broken or moved by export/import; see the Import section.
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

## Speed

- Startup is cache-first: the last successful inventory is written to
  `~/.cache/deploy-tools/tui-snapshot.json` (0600, git URLs redacted, disabled
  by `INVENTORY_NO_CACHE=1`) and read in a worker while a fresh scan runs. The
  table and status show the cached snapshot immediately with a `CACHED …`
  banner, then update in place when the refresh finishes. The cache is scoped
  to the config/roots so changing those never mixes inventories.
- The core inventory runs its independent reads concurrently (containers,
  compose projects, networks, compose-file discovery, Caddy search) instead of
  one after another. The Docker context/endpoint is looked up only when
  `docker info` fails, and the compose-plugin version is cached for 60s, so a
  healthy refresh costs fewer subprocesses.
- `i` opens the import picker immediately; the folder scan runs in a worker and
  fills the list when ready (it can never freeze the UI).
- The bundle manifest is read in a worker too. The summary line shows
  "Reading the bundle manifest…" first, then fills in app/containers/verify;
  a multi-GB bundle no longer blocks the dialog for ~15s. New exports put the
  manifest first in the archive, so the read stops after the first member.
- Volume sizes are **not** computed during a refresh. Rows show `?` first and a
  background worker fills the sizes in afterwards (the tab updates itself).
- Snapshot lookups (issue-by-app, err/warn counts, volumes-by-app, domains,
  search text) are built once per refresh. The app table is updated by row
  diff, so a refresh with no changes does no table work; the selected detail
  is cached per (snapshot, app, tab) and hidden tabs render lazily. Moving the
  cursor on Networks no longer rebuilds the same global view.
- The measured hot path on 800 apps x 40k issues went from ~3.2s for
  `_populate_apps` to ~2ms when nothing changed (~3ms for a filter), and a
  no-change refresh from ~2.7s to ~20ms. Navigation is effectively instant.
- Per-app git facts are read in parallel; log writes are batched (one widget
  write per card) and history is trimmed in batches.
- Only the visible detail tab is re-rendered when you move the app cursor or
  refresh; hidden tabs render when first opened. Filter typing is debounced.
- The core caches normalized `docker compose config` output (memory +
  `~/.cache/deploy-tools/compose/`, keyed on the compose file, `.env`,
  referenced `env_file` files, the `${VAR}` environment and the compose plugin
  version) and runs the per-app calls in parallel, so a refresh only re-reads
  apps that actually changed. `--no-cache` / Settings can disable it.
- Volume sizes in the core come from one `docker system df -v` instead of one
  `docker volume inspect` + `du` per volume.
- The log line shows the refresh duration.

## Recovery prompts

When something cannot be found, the TUI does not silently quit and does not
label it "BROKEN". It opens a scrollable dialog with the problem card and
choices such as **Locate folder**, **Open Settings**, **Retry**,
**Continue**, or **Quit** (only the relevant choices are shown):

- inventory/Docker failure at startup → Retry / Settings / Quit;
- no apps found → Locate folder / Settings / Retry / Continue;
- Caddyfile missing → Locate Caddyfile / Settings / Continue;
- app marked `NO_COMPOSE` → Locate folder / Settings / Continue.

Locating a service root or Caddy root validates it, adds it to the session,
saves it to config when possible, and refreshes immediately. Invalid paths
keep the dialog open and ask again.

## Import picker

`i` lists the bundles found in `/opt/docker/backup`, `~/bundles`, `~/backup`
and the current folder, newest first, with app/date/size and a manifest
summary (app, containers, verification). The summary is computed off the UI
thread (the list appears first). You can also type a path. The CLI `import`
accepts a file, a folder, or nothing (interactive picker).

The same dialog has an **update Cloudflare DNS** checkbox (on by default).
With it on, the CLI import preview shows the DNS plan in the log and Apply
re-points the bundle's domains at this host when a token is available
(`CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_API_TOKEN_FILE`, or a `chmod 600`
`~/.cloudflarekey`). Unticking it passes `--no-dns`. The TUI uses the
automatic DNS choices (`--yes`); the CLI without `--yes` asks the DNS
questions before the import starts.

Data imported from a bundle lands in
`/opt/dockdata/<app>/<container>/<dir|volume>`; import rewrites the compose
file (including `./data` / `../data` spellings and named-volume entries) to
that path. A plan that cannot be rewritten is refused before anything is
written; re-importing into a non-empty target is refused (never merge).
Binds that issue detection already treats as config/plumbing (docker socket,
`/etc/localtime`, other `/etc`/`/run`/`/dev` paths, `.sock`, read-only mounts,
single-file mounts) are not exported, not rewritten, and are listed in the
manifest's `skipped` list so you can see what stayed behind.

## Tests

```bash
python3 deploy-tools-tui-check.py
```

Headless tests use a fake loader and runner (no Docker, no writes):
boot/empty/error/stale states, table/filter/detail, every modal argv,
preview-vs-apply, typed import confirmation, cancellation, tiny terminal,
recovery dialogs (missing Docker inventory, no apps, missing Caddyfile, missing
app files), lazy tab rendering, a 600-app/24k-issue speed guard, screenshot
export, and one real `search` subprocess.
