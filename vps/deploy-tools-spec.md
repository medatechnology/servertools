# inventory — Docker/Caddy Project Inventory & Migrator

**One file. Stdlib only. Runs from anywhere. Safe by default.**

## 1. Purpose

Inventory every Docker Compose–based project on a VPS, whether or not it
follows the standard layout, show it in a form a human can read in one
screen (containers → compose → caddy → data), and provide a **safe,
reversible** way to normalize it:

- **Standard layout** (the target):
  - `/opt/docker/<app>/compose.yml` (+ `.env`)
  - `/opt/dockdata/<app>/<container>/...` bind mounts (no docker volumes)
  - All services on external network `caddy_net`
  - `/opt/dockdata/caddy/Caddyfile` imports `./sites-enabled/*`
  - `/opt/dockdata/caddy/sites-enabled/<app>.caddy` → `reverse_proxy <app>_<type>_<env>:<port>`
- **Non-standard** (discovered and offered migration): `/opt/deploy`,
  `/home/*/deploy`, compose file named `docker-compose.yml`, per-service
  networks, named volumes (esp. DBs), monolithic Caddyfile, data inside
  project dir.

## 2. Non-goals

- Not a deployment tool.
- Does not manage the caddy binary or its config format beyond simple site
  blocks (`<host> { reverse_proxy upstream:port }`).

## 3. Conventions

### 3.1 Naming
- `<app>_<type>_<env>` — e.g. `myapp1_fe_dev`, `myapp1_db_prod`.
- `type ∈ {fe, be, db, cache, worker, mq, api, web, mobile}`.
- `env ∈ {dev, prod, staging}`. Omitted env is **never renamed silently**.
- Service name == container_name. This is what Caddy upstream resolves.

### 3.2 Standard paths
- `STD_SERVICE_ROOT=/opt/docker`
- `STD_DATA_ROOT=/opt/dockdata`
- `DEFAULT_NET=caddy_net`
- `DOCK_DATA` env var in `.env` points at `STD_DATA_ROOT`.

## 4. Data model

`AppInfo` per app:
- `name`, `label` (human name; orphan pseudo-apps drop the `__orphan__`
  prefix), `state` (`RUNNING|STOPPED|DISABLED|ORPHAN|BROKEN|UNKNOWN`),
  `group` (board section: `RUNNING|NOT RUNNING|BROKEN|DISABLED|UNMANAGED`),
  `service_root`, `compose_file`, `project_name`, `networks`
- `compose_services` (normalized `services:` map from `compose config`)
- `containers: [ContainerInfo]`
- `domains`, `caddy_site_files`, `caddy_inline`
- `data_paths` (host dirs from docker inspect; `/etc/*`, `/dev/*`,
  `/proc/*` binds excluded as noise)
- `flags` (see §9) — kept for scripts; the board renders `issues` instead

`ContainerInfo` per container:
- `name`, `service`, `image`, `state`, `ports`, `networks`
- `bind_mounts: [(host, target)]`
- `named_volumes: [(volname, target)]`
- `is_db`, `db_engine ∈ {postgres, mysql, mariadb, mongo, sqlite}`
- `sqlite_files` (host paths, if applicable)
- `domains` — caddy domains whose upstream resolves to THIS container
- runtime/health, all one `docker inspect` field each: `started`, `finished`,
  `exit_code`, `health`, `restarts`, `restart_policy`, `log_driver`,
  `log_opts`, `user`

`Issue` per finding: `sev ∈ {err, warn}`, `code`, `app`, `msg`, `hint`.
Produced by `run_checks()` (§10a), rendered in the board, `doctor` and
`--json` (`issues` array). `sev` drives the ✔/⚠/✘ marker on the app line.

## 5. Discovery pipeline (idempotent)

Every command re-reads truth. Order:

1. `docker compose ls --all --format json` → projects + working dirs.
2. `find` known `SERVICES_DIRS` for `COMPOSE_NAMES` (`MAX_DEPTH=6`, no hidden).
3. `docker ps -a` → `docker inspect` each → labels, mounts, volumes, networks.
4. `docker compose config --format json` per project → normalized services,
   networks, volumes; failure → `BROKEN`.
5. Caddy discovery chain:
   1. `--caddy-root` if given.
   2. Caddy container's `Caddyfile` host path via inspect.
   3. `CADDY_ROOT_DEFAULT=/opt/dockdata/caddy`.
   4. Bounded `find` in `SERVICES_DIRS`, `DATA_DIRS`, `/etc/caddy`.
   5. Monolithic Caddyfile (no `import sites-enabled/*`) → `CADDY_INLINE`.
   6. Nothing found → a `CADDY_NOT_FOUND` warning listing every path searched;
      read-only commands continue, `import` falls back to placing the site
      next to the compose dir and prints the exact path. Never guess.
6. Reconcile containers ↔ projects ↔ caddy sites ↔ data dirs.

## 6. CLI

```text
inventory [global-opts] <subcommand> [args]

Global (also accepted after the subcommand):
--json --verbose/-v --no-color --dry-run --yes/-y --debug --no-cache
--config=PATH --no-config --no-audit --data-root=PATH
--caddy-root=PATH --services-dir=PATH (repeatable)

list [--app=X] [--wide]
     [--stopped | --problems | --volumes | --networks | --domains]
     [--view=full|compact|orphans|drift|...]   # legacy aliases, still work
doctor [--app=X] [--check-git] [--explain] [--strict]
fix [--app=X] [--only=volumes,network,paths,renames] [--fix-all]
move <app> --to=PATH [--data-to=PATH] [--rename=NEW] [--stop] [--tar]
migrate-vol <app>/<container> [--data-target=PATH] [--vol=NAME] [--verify=hash|size]
migrate-db  <app>/<container>    # alias: same as migrate-vol
unmigrate <app>/<container>
prune [--force]
rename <app>/<old> <new> | rename <app> <new>
add-network <app> [--reuse=NAME] [--create]
search [roots...]
export <app> [-o DIR] [--no-env] [--stop] [--verify=hash|size|none] [--with-git]
import [bundle.tar.gz | folder] [--rename=NEW] [--service-root=PATH] [--data-root=PATH] [--start]
       # omit the bundle (or pass a folder) to pick from /opt/docker/backup,
       # ~/bundles, ~/backup and the cwd; newest first, app/date/size shown
help
```

Flag meanings (also in `--help`): `--wide` full paths inline; `--dry-run`
plan only; `--yes` no prompts (still checks before mutating); `--debug`
traceback behind an unexpected failure; `--no-cache` ignore the compose-config
cache and re-read docker; `--explain` doctor explains each issue code;
`--check-git` probe the app's git remote (10s, prompts disabled); `--strict`
make `doctor` exit 1 on an `err` issue; `--data-target` bind dir to copy into;
`--vol` restrict to one volume; `--verify` how the copy is proven equal;
`--force` prune ignores the age gate; `--no-env` export without `.env`;
`--stop` export from a frozen snapshot (restarted afterwards); `--with-git`
include `.git/` (default: excluded, because `.git/config` can contain a PAT);
`--reuse` / `--create` disambiguate a missing `caddy_net` when a similarly
named network exists.

## 7. Views (`list`)

Default is the **board**: apps grouped into sections (`RUNNING`, `NOT
RUNNING`, `BROKEN`, `DISABLED`, `UNMANAGED`), one row per container with
consistent columns across the whole board:

```text
  type      name           uptime   health  ports        networks   domains        volume
```

- `type` from the `<app>_<type>_<env>` name, else the compose service key.
- `uptime` `up 3h` / `exited 2d` / `restarting x7`; `health` `ok` /
  `unhealthy` / `exit 1`.
- `networks` green when on `caddy_net`, yellow otherwise.
- `domains` per container (not per app) — this is the compose→caddy mapping.
- `volume` `VOL ⚠` when a named volume is in use (size with `-v`).
- App line: verdict marker (`✘`/`⚠`/`·`) + name + service root.
- Below each container: `↳ <why not running>` and up to 3 issues with hints.

Filters: `--stopped` (nothing running), `--problems` (has an err/warn),
`--wide` (full paths). `--json` emits the same data plus `group`, `issues`,
and the new container runtime fields — additive, nothing removed.

Other tables:
- **`--volumes`** — app / container / volume / size / engine / READY /
  bind-to. `READY` is preflight: `SHARED` (volume used by >1 container),
  `TARGET_NOT_EMPTY`, `LOW_DISK`.
- **`--networks`** — available docker networks (name/driver, caddy marker),
  then the networks apps declare (`external`/project, effective `name:`,
  apps/services that need them), `MISSING` for absent external networks, then
  members and "reachable from caddy" vs "NOT reachable". Declared-but-missing
  networks are shown even when no container is running.
- **`--domains`** — domain / app / container / state, warn when the
  container is not on the caddy network.

Legacy `--view=full|compact` → board; `orphans` → `--stopped`;
`drift` → `--problems`.

## 8. State vocabulary

| State | Meaning |
|---|---|
| RUNNING | any container in the app is running |
| STOPPED | containers exist but none running |
| DISABLED | compose file exists, no containers ever created |
| ORPHAN | running container whose project working_dir no longer exists |
| BROKEN | `docker compose config` fails |
| UNKNOWN | dir exists, no compose, no containers |

## 9. Flags

Legacy app flags (kept, `--json` still emits them):
- `NONSTD_DIR`, `NONSTD_NET`, `NO_COMPOSE`, `NO_DOMAIN`, `BROKEN`
- `DATA_OUTSIDE_DOCKDATA`, `DATA_INSIDE_PROJECT`
- `NAMED_VOLUME:<ctr>:<vol>` — one per named volume
- `SQLITE_UNKNOWN:<ctr>` — sqlite container, file location unknown
- `SQLITE_IN_VOLUME:<ctr>` — sqlite file lives in a named volume

## 10a. Checks (`run_checks`) — read-only, no mutation

Feeds the board, `doctor`, `--json`. Every check is one small independent
condition so it can be disabled or promoted to `err` without touching the
rest.

| code | sev | condition |
|---|---|---|
| `DANGLING_UPSTREAM` | err | caddy upstream names no container/compose service (→ 502) |
| `UPSTREAM_NOT_ON_CADDY_NET` | err | upstream container shares no network with the caddy container |
| `CADDY_NOT_ON_NET` | err | caddy container is not on `DEFAULT_NET` |
| `NET_MISSING` | err | config expects `DEFAULT_NET`, docker network does not exist |
| `EXT_NET_MISSING` | err | any external compose network is absent; names the app/services, lists available networks, and offers reuse-vs-create |
| `APP_NOT_ON_CADDY_NET` | err | app declares `caddy_net` but its running containers are attached to something else |
| `COMPOSE_INVALID` | err | `docker compose config` failed; carries docker's stderr + a classified cause |
| `CADDY_NOT_FOUND` | warn | no Caddyfile; lists every path searched and the `--caddy-root` fix |
| `PORT_CONFLICT` | err | two running containers publish the same host port |
| `UNHEALTHY` | err | container health `unhealthy` |
| `RESTART_LOOP` | err | state `restarting`, or restarts>0 within 5 min of start |
| `LOW_DISK` | err | data root less than `LOW_DISK_PCT` (15%) free |
| `CADDY_DATA_VOLATILE` | warn | caddy has no `/data` mount (certs lost on recreate) |
| `PORT_MISMATCH` | warn | upstream port not among the container's ports |
| `DUP_DOMAIN` | warn | same domain declared more than once (inline + site file) |
| `NO_SITE` | warn | running with a published port, no caddy site |
| `NO_CONTAINER_NAME` | warn | compose service lacks `container_name` while caddy targets it |
| `NO_RESTART_POLICY` | warn | `restart: no` — will not survive a reboot |
| `LOG_NO_ROTATE` | warn | json-file without `max-size` and no daemon-wide rotation; one aggregated item per app, silenced when daemon.json (+ rootless config) already sets a `local`/rotating driver or `max-size` |
| `IMAGE_LATEST` | warn | unpinned `:latest`/untagged image |
| `NAMED_VOLUME` | warn | data in a named volume (→ `migrate-vol`) |

Reachability probing (`wget` from inside the caddy container) is **not**
done by default: it execs into a container on every run. Static checks are
enough to catch every misconfiguration listed above.

## 10. `fix` — interactive loop with fail-soft

Collects drift items; in interactive mode shows the **first** item and
re-scans after each action, so the next first-detected appears (your
"super script" loop). `--fix-all` runs them all non-interactively, continues
after a failure, prints a summary, and exits 1 if any item failed. `--app`
restricts the loop to one app. Interactive skip/quit is handled without
assuming consent; a non-TTY run requires `--yes`.

### Invariant (fail-soft)

For every item and every step, verify-after-write. On failure:

- **Before stopping containers:** abort, nothing changed.
- **After stop, before compose rewrite:** restart original, abort item.
- **After rewrite, before restart:** restore `*.bak`, restart, abort item.
- **After restart, before verification passes:** do **not** delete the
  old volume or dir; keep `.bak`; mark `FAILED_VERIFY`; continue to next
  item; never touch this app again this run.

Old data is never removed until post-migration health probe succeeds and
you confirm (or pass `--yes`).

## 11. `migrate-vol` — any named volume → bind mount

Works for every container, not just databases: postgres/postgis/timescale/
pgvector, mysql, mariadb, mongo, sqlite, redis/valkey, rustfs/minio, and
generic app volumes. `migrate-db` is an alias.

### Preflight (nothing is touched until all pass)

1. Resolve volume + target-inside from `docker inspect` — never from compose
   text.
2. Refuse if any *other* container mounts the same volume (list them).
3. Refuse if the bind dir exists and is not empty — **never merge** data.
4. Free space on the target FS ≥ volume size × 1.15.
5. Refuse if the helper image needed to read/verify the volume is unavailable
   (skipped only when `--verify=none` is explicit).

Interactive runs that hit a failed preflight explain the blocker in plain
language and offer to re-run with a different bind folder (all checks run
again); non-interactive/`--yes` runs refuse safely and print the exact flags
to resolve it. Mounts that are plumbing (`docker.sock`, `/etc`, `/dev`,
`/proc`, `/run`, read-only config dirs, single-file mounts) are never treated
as app data by `fix`/`move`/`export`/`import`.

### Steps

1. `compose stop <svc>` (chdir app dir).
2. Copy with `cp -a` in alpine (preserves uid/gid/mode/mtime), fallback
   `docker create` + `docker cp` for images without a shell.
   Preferred: `docker run --rm -v <vol>:/from:ro -v <target>:/to alpine \
   sh -c 'cp -a /from/. /to/ && sync'`
3. **Verify before switching** — this is what makes it safe:
   - one helper container mounts both trees and runs `diff -r /from /to`
     (order-independent; a raw tar hash used to give false mismatches when
     readdir order differed), with a host-side sorted tree fingerprint for
     the ledger;
   - equal → proceed; mismatch → delete the copy, restart the original
     service, mark `FAILED_VERIFY`, nothing lost;
   - `--verify=size` compares file count + exact byte total for volumes too
     big to hash comfortably;
   - `--verify=none` is explicit and skips verification (recorded as such).
4. Ownership: `cp -a` already preserved it. DB engines additionally get
   `chown -R` to `DB_UID_GID[engine]`.
5. Rewrite compose: `- <vol>:<target>` → `- <abs bind dir>:<target>`; drop
   the top-level `volumes:` entry when nothing else references it. Unified
   diff + confirm (unless `--yes`). An absolute host path is written, not
   `${DOCK_DATA}/...`, so the file is readable without .env context.
6. `compose up -d <svc>`; wait for `healthy`/`running`, then the engine
   probe (`pg_isready`, `mysqladmin ping`, `mongosh ... ping`) for DBs.
7. On success: mark `MIGRATED` in the ledger. **The old volume is kept —
   it is the backup.** Nothing is deleted by this command, ever.

### Ledger — `~/.inventory/migrations.json`

```json
{"migrations": [{"app":..., "container":..., "volume":...,
  "bind_dir":..., "target_inside":..., "compose_file":...,
  "compose_bak":..., "verify":"hash", "fingerprint":"<sha256>",
  "started":..., "finished":..., "state":"MIGRATED"}]}
```

`state ∈ STARTED|MIGRATED|FAILED_STOP|FAILED_COPY|FAILED_VERIFY|
FAILED_REWRITE|FAILED_PROBE|ROLLED_BACK|PRUNED`. An interrupted run is
resumable and auditable; `INVENTORY_LEDGER` overrides the path.

### `unmigrate <app>/<ctr>`

Stop, restore `compose_bak`, `compose up -d`, volume is still there → back
to the original state. The bind dir is kept (not deleted).

### `prune [--force]`

Deletes only volumes that are `MIGRATED`, no container mounts them, and the
migration is ≥ `PRUNE_MIN_AGE_DAYS` (7) old. Asks per volume unless `--yes`.

### Failure behaviour

- before stop → abort, nothing changed
- after stop/before rewrite → restart original, abort
- after rewrite/before healthy → restore `compose_bak`, restart, abort
- verify/probe failure → old volume and `.bak` are always kept

Sizes come from host `du` when the mountpoint is visible, else
`docker system df -v`; a read-only `list` never pulls an image. If the size is
unknown it prints `?` and skips the free-space estimate.

### Ledger safety

The ledger is the source of truth for `unmigrate`/`prune`. A corrupt or
unreadable file is copied to `migrations.json.corrupt-<timestamp>` and
reported; the tool continues with an empty ledger rather than silently
overwriting the only record. `ledger_add` keys on
`(kind, app, container, volume)` so import records are not collapsed into
each other.

## 12. `move`

1. Resolve app → service dir + data dirs (from inspect = truth). Plumbing
   mounts (sockets, config files, read-only binds) are not data and are never
   moved; project-internal data of a moving service travels with the service
   directory instead of being re-homed.
2. Preflight the data plan **before** stopping anything: destination folders
   are `<DATA_ROOT>/<app>/<original-basename>`; identical basenames from
   different containers are detected and resolved (container sub-folder) or
   the user is asked, in plain language, to choose a folder or stop. Existing
   destinations are never merged.
3. `compose down` (confirm or `--stop`).
4. Move service dir: same fs → `mv`; cross-fs → tar (or `--tar` forced).
5. Move each data dir, then rewrite compose sources (absolute, `./relative`
   and `${VAR}` via `.env`) plus `.env`/`.caddy` path mentions (diff +
   confirm). The rewrite is verified: every moved folder must be referenced by
   its new path and no old path may remain, otherwise everything is rolled
   back (files + folders).
6. `compose up -d`.
7. `--rename=NEW` additionally calls rename logic (service key,
   container_name, depends_on, aliases, caddy upstreams).

When nothing is referenced by the compose file the tool says so and leaves
that folder alone (interactive) or refuses safely (non-interactive).

## 13. `rename`

- `rename <app> <new>` — rewrites `services:` keys `old_*` → `new_*`,
  `container_name: old_*` → `new_*`, `depends_on`, aliases; rewrites
  `reverse_proxy old_*:port` in matching caddy site files.
- `rename <app>/<old> <new>` — targeted rename of one service/container.
- Always `--env=dev|prod` optional; not required.

## 14. `add-network`

Inspect → decide → mutate → verify. It never assumes the network is missing
and never creates one that already exists.

1. `docker network inspect <name>` exactly. `exists` (report id/driver/members,
   change nothing), `missing`, or `unknown` (daemon/permission — abort, do not
   create).
2. If missing, look for a likely caddy network: normalized name (`caddy-net`,
   `caddynet`), or the single non-built-in network the caddy container is
   actually on (usually `proxy`). Present both:
   - `--reuse=NAME` — write `caddy_net: { external: true, name: NAME }`
     (or `INVENTORY_NET=NAME`), so no second network is created;
   - `--create` — create `DEFAULT_NET`.
   In non-interactive mode without `--yes`, nothing is created.
3. Create only if missing and chosen; treat a race's "already exists" as
   success, then re-inspect. Attach the caddy container with
   `docker network connect` if it is running and not attached (and say to
   persist it in the caddy compose file).
4. Edit compose by inserting into an existing `networks:` block — never
   append a duplicate top-level key. Add `caddy_net` to each service that
   already declares `networks:` (inline or block form). Services with no
   `networks:` key are left alone and get an exact manual snippet
   (`networks: [default, caddy_net]`) because silently removing their
   project-default connectivity would break service-to-service DNS.
   `network_mode: host` services are reported, not edited.
5. Re-run `docker compose config -q` after the write; on failure restore the
   backup and print docker's own error.
6. A second run is a no-op ("already correct"). `--dry-run` prints the branch
   and the diff, and changes nothing.

## 15. Safety

- `--dry-run` default for mutating ops; `--yes` required for non-interactive
  mutation. Without a TTY and without `--yes`, `confirm()` returns **false**
  (it never assumes consent).
- Every mutation is preceded by an inspect/existence check and followed by a
  verification (`docker network inspect`, `docker compose config`, health
  probe, fingerprint). A check that cannot answer (`unknown`) aborts the
  mutation — it is never treated as "missing" or "exists".
- Every file rewrite prints a unified diff and asks (unless `--yes`).
- `*.bak.<timestamp>` created before every write; restore on failure. If the
  backup cannot be created, the rewrite is refused.
- `chdir(app_dir)` before every `docker compose` call; absolute paths
  otherwise.
- Never `docker volume rm` without successful post-migration verify + confirm.
- Never guess caddy root; report the paths searched and the `--caddy-root`
  fix.
- The tool never writes into the app's service directory during
  `export`/`import`: the bundle manifest lives at the tarball root and
  imports extract to a temp dir. An app's own `manifest.json` is preserved.
- Bundle payload paths are validated (no absolute, `..`, or escaping links)
  before extraction; a failed `import` removes only what that run created.
- Unexpected failures print a problem card; `--debug` adds the traceback.

## 16. Dependencies

- Required: `python3` ≥ 3.9, `docker`, `docker compose` v2 plugin.
- `export`/`import` additionally need GNU/BSD `cp` (`cp -a`); `tar` is Python's
  stdlib `tarfile`, not the binary. `move` uses `shutil`.
- Copy/verify use a pinned helper image `alpine:3.20` (override with
  `INVENTORY_ALPINE_IMAGE`). If it cannot be pulled the card explains the
  registry/login problem; volume verification refuses rather than guessing.
- Startup `docker_health()` distinguishes a missing CLI, a stopped daemon,
  socket permissions, a bad `DOCKER_HOST`/context, and a missing compose
  plugin, with distro-specific install/start commands. `ensure_deps` checks
  only what each command needs (`list` does not require `cp`; `search` needs
  no Docker at all).
- No `jq`, no `yq` — JSON via Python stdlib; compose normalized by
  `docker compose config --format json`.
- The optional TUI (`deploy-tools-tui.py`) additionally requires
  **Textual 8.2.8** (`requirements-tui.txt`). The CLI never imports Textual.

## 17. Config block (top of file)

```python
SERVICES_DIRS = ["/opt/docker", "/opt/deploy", "/home/*/deploy",
                 "/root/docker", "/srv"]
DATA_DIRS = ["/opt/dockdata", "/opt/deploy", "/home/*/deploy/data"]
DEFAULT_NET = "caddy_net"
BUILTIN_NETS = {"bridge", "host", "none"}   # never a reuse suggestion
COMPOSE_NAMES = ["compose.yml", "compose.yaml",
                 "docker-compose.yml", "docker-compose.yaml"]
DOCK_DATA_ENV = "DOCK_DATA"
STD_SERVICE_ROOT = "/opt/docker"
STD_DATA_ROOT = "/opt/dockdata"
CADDY_ROOT_DEFAULT = "/opt/dockdata/caddy"
CADDY_SITES_SUBDIRS = ["sites-enabled", "sites"]
BUNDLE_MANIFEST = "deploy-tools.bundle.json"
BUNDLE_MANIFEST_LEGACY = "manifest.json"
ALPINE_IMAGE = "alpine:3.20"        # INVENTORY_ALPINE_IMAGE overrides
APP_TYPES = ["fe","be","db","cache","worker","mq","api","web","mobile"]
ENV_TOKENS = ["dev","prod","staging"]
DB_UID_GID = {...}   # per engine
DB_ENGINE_PATHS = {...}
```

All override-able by env (`INVENTORY_NET=...`) or CLI
(`--services-dir`, `--caddy-root`).

## 18. Exit codes

- `0` success, no changes needed (or nothing to do).
- `1` error: dependency/daemon problem, compose broken, operation refused,
  verification failed, `doctor --strict` found an `err`.
- `2` reserved by argparse for command-line usage errors.
- `130` interrupted.

`list`/`doctor` never print a fake empty inventory: if Docker cannot be
reached they exit 1 with the daemon card. `search` works without Docker.

## 19. Example sessions

```text
$ ./deploy-tools.py list                      # the board
$ ./deploy-tools.py list --stopped            # what is not running
$ ./deploy-tools.py list --problems           # only apps with a ✘/⚠
$ ./deploy-tools.py list --volumes            # volume → bind readiness
$ ./deploy-tools.py list --networks -v        # network → members
$ ./deploy-tools.py list --domains            # domain → container
$ ./deploy-tools.py list --json               # machine
$ ./deploy-tools.py doctor --app=myapp1
$ ./deploy-tools.py fix                       # interactive loop
$ ./deploy-tools.py fix --fix-all --dry-run
$ ./deploy-tools.py migrate-vol myapp1/myapp1_cache_prod --dry-run
$ ./deploy-tools.py migrate-vol myapp1/myapp1_db_prod --verify=hash --yes
$ ./deploy-tools.py unmigrate myapp1/myapp1_db_prod
$ ./deploy-tools.py prune --dry-run
$ ./deploy-tools.py move myapp1 --rename=myapp2 --stop
$ ./deploy-tools.py add-network myapp3
$ ./deploy-tools.py rename myapp1 myapp2
$ ./deploy-tools.py search /opt /home
```

## 20. `export` / `import` — carry one app to another VPS

`move` relocates on the same host. This pair relocates across hosts, through
one file, and always lands on the standard layout.

### `export <app>` (source, read-only)

Nothing is stopped, rewritten or deleted unless `--stop` is passed (then the
app is stopped for a frozen snapshot and started again at the end).

Staging tree, then one `tar.gz` (manifest is the **first** member so a picker
can describe a multi-GB bundle without decompressing the payload):

```text
deploy-tools.bundle.json  manifest: app, layout 2, fingerprint "tree-v2",
                          compose_file, containers, domains, source_ips,
                          per-payload
                          checksums/sizes, env_included, skipped mounts, git
                          (remote/branch/commit/included; never a token)
service/                  the compose dir (.env included unless --no-env);
                          data dirs living inside it are excluded (they go to data/)
data/<container>/<dir>/   whole writable data directory; the container name
                          keeps two "data" dirs apart. Read-only config,
                          single-file/device and plumbing binds are NOT
                          bundled (see the exceptions bullet below).
data/<container>/<vol>/   named volume: alpine `cp -a` copy (same code as
                          migrate-vol), verified with an order-independent
                          `diff -r` inside one helper container; never migrated,
                          never deleted, the source volume is untouched. The
                          volume entry also records the compose top-level `key`
                          so import can rewrite the right `- key:/path` line.
caddy/<app>.caddy         the app's site file
caddy/Caddyfile.inline    the whole monolith when the app is defined inline
```

- Data layout is `data/<container>/<dir|volume>`; import maps it 1:1 to
  `/opt/dockdata/<app>/<container>/<dir|volume>`. Old v1 bundles with the flat
  `data/<name>` layout are still accepted (targets get a deterministic `-2`
  suffix if two entries would collide).
- Services that currently have **no container** (`docker compose down`, never
  started) are read from the normalized compose and their binds/named volumes
  are still copied. Mounts that cannot be bundled (plumbing paths, read-only
  config mounts, single-file/device mounts, missing sources, an anonymous
  volume with no container) are listed in the manifest's `skipped` array and
  printed, so "everything" is explicit.
- Bind exceptions are exactly the ones issue detection uses (`is_data_bind`):
  system prefixes (`/etc`, `/dev`, `/proc`, `/sys`, `/boot`, `/usr`, `/bin`,
  `/sbin`, `/lib*`, `/run`, `/var/run`, `/var/lib/docker`,
  `/var/lib/containerd`), `.sock` paths/targets, any read-only mount, and any
  single-file/device mount. The docker socket and timezone mounts
  (`/etc/localtime`, `/usr/share/zoneinfo`, etc.) therefore never leave the
  host, are never rewritten, and are reported in `skipped`. New manifests
  mark this as `special_binds: data-only`; import leaves such binds untouched
  (older v1 bundles keep their legacy behavior so they still deliver what
  they carried).
- Checksums are a sorted tree fingerprint (path + type + mode + size +
  content hash), so a faithful copy on another filesystem no longer looks
  "corrupted" because readdir order changed. v1's order-sensitive tar hash is
  still read for old bundles: if it differs, import warns and continues
  because the gzip archive itself is intact; re-export for a strict check.
- The manifest name is deliberately tool-specific. A generic
  `manifest.json` is a common app filename, so this tool never writes one
  into a service directory. Old bundles with `manifest.json` are still read
  (with a note); new bundles always use `deploy-tools.bundle.json`.
- Git: `export` reads `.git/config` and HEAD without touching the network,
  prints the remote (redacted), branch, commit and dirty count, and excludes
  `.git/` by default — `.git/config` can contain a PAT if the repo was
  cloned from a token URL. `--with-git` includes it. The bundle restores a
  clean directory; the printed instructions (`git init`, `remote add`,
  `fetch`, `reset --hard <commit>`) restore the checkout.
- Preflight: free space on the output dir ≥ payload × 2.2 (staging copy +
  archive). Verified-vs-source before packing: a mismatch aborts with
  "re-run with --stop" and the half-written bundle is removed.
- One copy per host path / volume, shared by every container mounting it.
- Docker images are **not** packed (they come from registry/build).
- Public IPs: export detects this host's public IPv4/IPv6 and stores them as
  `source_ips` (`--source-ipv4` / `--source-ipv6` override; `--no-source-ip`
  skips detection). They let import notice when a domain no longer points at
  the server the bundle came from. No Cloudflare credential is ever put in a
  bundle.
- Prints the bundle path, its size and sha256; chmod 600 because `.env` may
  be inside.

### `import <bundle>` (target, standard layout)

1. Reads `deploy-tools.bundle.json` (or the legacy `manifest.json`) out of
   the tar and refuses a bad/older/newer format or any unsafe payload path —
   nothing is written yet.
2. Targets (overridable): `/opt/docker/<name>/`,
   `/opt/dockdata/<name>/<container>/<dir|volume>/`,
   `/opt/dockdata/caddy/sites-enabled/<name>.caddy`.
3. Refuses if any target exists and is not empty — **never merge**.
4. Extracts to a temp dir (member-escape check first), verifies every payload
   dir against the manifest checksums, then `cp -a` into place. v2 checksums
   are strict; a v1 order-sensitive checksum that differs is a warning (the
   gzip archive is intact), never a false "corrupted" refusal.
5. Rewrites the source's absolute paths (compose, `.env`, top-level `.caddy`)
   to this host's paths. Relative spellings of data that lived in the project
   (`./data`, `../data`) are rewritten too. Binds that issue detection calls
   config/plumbing (docker socket, `/etc/localtime`/zoneinfo, other `/etc`,
   `/run`, `/dev`, `.sock`, read-only or single-file mounts) are never in a
   data-only bundle. Plumbing binds are left alone in every bundle; read-only
   and single-file binds are left alone for data-only bundles (older v1
   bundles keep their legacy delivery so files they carried are not lost).
   Named volumes become host bind mounts via `edit_compose_bindmount`,
   which understands the compose key, the effective Docker name, short/long
   syntax and anonymous volumes; the top-level `volumes:` entry is dropped
   when nothing references it.
6. Caddy: site file goes to `sites-enabled/` when the standard root exists;
   otherwise it stays next to the compose dir with the exact path printed.
   A monolithic Caddyfile is written as `Caddyfile.bundled` — **never**
   overwritten on the target; you merge the block by hand.
7. Records `state: IMPORTED` in the ledger, prints the next steps
   (`docker compose up -d`, caddy reload). `--start` runs the compose up;
   caddy is never reloaded automatically.
8. Optional Cloudflare DNS repointing (below) runs after the files are in
   place, and after a successful `--start` when requested. The single import
   confirmation covers all path rewrites and Caddy placement, so no per-file
   question appears once the import has started.

### Cloudflare DNS repointing (optional)

The manifest's `domains` are the service's Caddy hostnames. Import can point
them at this host. It only touches hostnames whose zone is visible to the
configured API token (needs `Zone:Read` + `DNS:Edit`); anything outside the
token is listed as skipped and never changed. The token comes from
`CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_API_TOKEN_FILE`, or a `chmod 600`
`~/.cloudflarekey` holding the bare token, `CLOUDFLARE_API_TOKEN=...`, or JSON.
The token is never written into a bundle.

Planning runs before the import confirmation, and all questions happen there:

- The new server's public IPv4/IPv6 are detected (`--dns-ipv4` /
  `--dns-ipv6` override). The old server's IPs come from the bundle.
- Each bundle domain is matched to the longest visible zone; its A, AAAA and
  CNAME records are read. A CNAME to `*.cfargotunnel.com` is left unchanged.
- Any hostname in a visible zone that resolves to the new server (A/AAAA
  content or a CNAME chain) is offered as a CNAME target, same-zone candidates
  first. Existing A/AAAA records are updated in place or can switch to a
  CNAME; switching between CNAME and A/AAAA deletes the conflicting record(s)
  first and then creates the new type, with rollback on failure. Proxy and
  TTL settings are kept from the existing record; a record created from
  scratch is proxy-off with TTL auto.
- If the current record does not point at the old server IP from the bundle,
  the plan says so and asks once whether to update it anyway. Without source
  IPs (older bundles) the record is updated with a note that it could not be
  verified.
- A missing record is offered for creation (A/AAAA, a CNAME target, or a new
  hostname for the new server). A new hostname can be A/AAAA to the new server
  or a CNAME to a name that already resolves there.
- In interactive mode these choices and the mismatch/missing confirmations
  come before the single "Import ... here?" confirmation. After that, the
  file restore, Caddy placement, optional start, and DNS changes run without
  another question. `--dry-run` prints the plan without prompting.
- With `--yes`, no TTY, or the TUI, the safe automatic plan is used: existing
  A/AAAA records update in place, an existing CNAME prefers the first
  candidate resolving to the new server, missing records are created directly,
  and a note is printed when several candidates existed. The TUI import dialog
  has an opt-out checkbox that passes `--no-dns`.

Flags: `--no-dns` skips DNS entirely; `--dns-target HOSTNAME` reuses an
existing hostname that resolves to the new server; `--dns-create-target
HOSTNAME` creates that hostname (A/AAAA) and CNAMEs the domains to it;
`--dns-direct` forces A/AAAA. The last three are mutually exclusive.

A DNS change that fails while applying is reported with the zone and reason
and makes the command exit non-zero, but never rolls back the imported app.
A plan that cannot run at all (no token, no visible zone, IP detection failed,
invalid target) is printed as a warning and the import still succeeds without
changing DNS. Fix the record in Cloudflare rather than re-importing the app.

`--rename=NEW` restores under a different app name: service keys,
`container_name`, `depends_on`/aliases, caddy upstreams and the
`/opt/dockdata/<app>/<container>/...` data dirs are rewritten
`<old>_*` → `<new>_*` after the restore.

```text
# on the old box
./deploy-tools.py export myapp1 -o /root/bundles --stop
# copy the one file over, then on the new box
./deploy-tools.py import bundle-myapp1-20240101-1200.tar.gz --dry-run
./deploy-tools.py import bundle-myapp1-20240101-1200.tar.gz --start
```

## 21. Diagnostics — the problem card

Every failure is printed as one card with the same fields (unknown fields are
omitted):

```text
✘ <what failed, in plain language>
  app      : shop  (/opt/docker/shop)
  command  : docker network inspect caddy_net
  checked  : missing (No such network)
  exit     : 1
  stderr   : Error: No such network: caddy_net
  cause    : the external network the compose file requires does not exist
  fix      : docker network create caddy_net
             docker compose -f /opt/docker/shop/compose.yml up -d
  verify   : docker network inspect caddy_net
  note     : no files were changed.
```

Rules:

- **Check first.** Network creation inspects `exists|missing|unknown` and
  reuses an existing/close-name network before creating anything. A network
  that already exists is never created again; a failed inspect is never
  treated as "missing".
- **Show the evidence.** The command, cwd, exit code and docker's own stderr
  are included; compose failures carry the reproducer
  (`docker compose -f <file> config`).
- **Classify the cause.** Daemon stopped, socket permissions, missing compose
  plugin, missing external network, missing env var, YAML line, port in use,
  bind source absent, helper-image pull failure, unhealthy container (with
  its last 30 log lines), git auth/DNS/TLS/SSH failure.
- **Every fix is copy-pasteable** and uses the name the tool was invoked with.
- **Never print a secret.** URLs are redacted (`https://***@host/...`) and
  PATs are removed from output. The tool reads `.git/config` but never
  echoes a token; `export` excludes `.git/` by default for the same reason.
- **Git is read-only.** `doctor` shows the remote/branch/commit/dirty state
  from `.git`; `doctor --check-git` runs `git ls-remote` (10s, prompts
  disabled) and, on failure, prints the repo address it tried, the exact git
  error, and where to put credentials:

  ```text
  GIT_TOKEN=...                                 # one-off, never commit
  git config --global credential.helper store   # then chmod 600 ~/.git-credentials
  git remote set-url origin git@github.com:org/repo.git   # or SSH
  verify: git -C <app-root> ls-remote --heads origin
  ```

- `--debug` adds the traceback; `--json` keeps stdout machine-readable and
  writes host-level issues to stderr as text.

## 22. Optional TUI (`deploy-tools-tui.py`)

Textual 8.2.8 UI over the same core; the CLI stays stdlib-only.

- Views: health bar, filterable app table, Overview / Containers / Issues /
  Networks / Volumes / Domains / Git, and a bounded log. The log pane is ~50%
  of the height by default; `Ctrl+↑`/`Ctrl+↓` resize it and persist
  `log_height`.
- Actions (footer uses plain labels): refresh, health check (doctor), git
  check, network, volume→folder, export, import, repair (fix), settings, help
  (`h` or `?`) and a command palette for every subcommand. The help page
  explains what each action is for, the safety model and where
  config/audit/cache live.
- Import shows a picker of the bundles found in `/opt/docker/backup`,
  `~/bundles`, `~/backup` and the cwd (newest first, app/date/size), plus a
  manifest summary; a path can still be typed.
- Repair items carry plain titles/descriptions and show planned data moves and
  blockers before Apply.
- Reads call the core directly. Mutations run the same CLI as a subprocess
  with streamed output; no migration/export logic is duplicated.
- **Preview-first:** every mutating modal defaults to Dry run. Apply adds
  `--yes` only after an explicit Apply; destructive apply asks again, and
  import apply requires typing the app name. The palette strips user-typed
  `--yes`.
- **Resilience:** stale-on-failure keeps the last good inventory; partial data
  stays visible (Caddy missing, broken compose, missing network, unknown
  volume size); tiny terminals show a resize warning; child timeout/cancel is
  reported and the UI recovers. When something cannot be found the TUI asks
  instead of silently quitting: Docker/inventory failure (Retry/Settings/Quit),
  no apps (locate folder/Settings/Retry/Continue), missing Caddyfile (locate
  it/Settings/Continue), an app marked `NO_COMPOSE` (locate folder/Settings/
  Continue). Locating a path validates it, saves it when possible and
  refreshes immediately. Textual missing/old shows an install card and, in an
  interactive terminal, offers to install and restart; non-interactive runs
  still exit 2. A missing `deploy-tools.py` asks for its path on a TTY.
- **No modal dead ends:** dialogs close with `Esc` (help also `q`/`h`/`Enter`),
  their buttons, or a click on the dimmed background. A last-resort app-level
  `Esc` handler closes a modal whose focused widget swallowed the key, and
  focus is restored to the app table after every dialog so key bindings keep
  working. The help Close button sits outside the scrolling text (always
  visible), and the modal safety paths are covered by the headless tests.
- **Settings:** Caddy root, extra service roots, data root, command timeout,
  log lines, log pane height, extra bundle folders, compose cache on/off,
  theme, dry-run default, audit toggle. Saving applies roots immediately and
  refreshes. No secrets.
- **Security:** argv arrays only (no shell), Rich `Text` rendering strips ANSI
  and control characters, logs/audit redact PATs and credential URLs.
- See `TUI.md` for keys, states, and operations.

## 23. Optional config and operation audit

Config file: `~/.config/deploy-tools/config.json` (or `$XDG_CONFIG_HOME`),
override with `--config` / `INVENTORY_CONFIG`; `--no-config` ignores it.
Precedence: **CLI > env > config > code default**. Fields: `caddy_root`,
`services_dirs`, `data_root`, `command_timeout`, `log_lines`, `log_height`,
`bundle_dirs`, `compose_cache`, `theme`, `dry_run_default`, `audit_log`.
Unknown keys are warned and ignored; malformed JSON falls back to defaults with
a warning; permissions are repaired to 0600. `--no-config` and `--config` are
additive; existing flags/defaults are unchanged.

### Performance

The read-only inventory is unchanged in output but much cheaper:

- successful `docker compose config` results are cached (memory +
  `~/.cache/deploy-tools/compose/`, keyed on the compose file, next to it
  `.env`, every referenced `env_file`, the `${VAR}` environment and the compose
  plugin version; only `include:`/`extends:` inputs disable the cache) and the
  per-app calls run in parallel (8 workers). `--no-cache` /
  `compose_cache: false` disables it.
- Volume sizes come from one `docker system df -v`; the exact
  `docker volume inspect` + `du` (and any helper-image pull) is used only where
  a number is required (migrate free-space, export payload). The TUI fills
  volume sizes in a background worker after the inventory is displayed.
- Compose discovery skips hidden and dependency folders (`node_modules`,
  venv/site-packages, `__pycache__`).
- Independent inventory reads run concurrently (containers, compose projects,
  networks, compose-file discovery, Caddy discovery). A healthy
  `docker_health` no longer runs `docker context inspect`; that endpoint is
  looked up only for the error card. The compose-plugin version is cached for
  60s so back-to-back refreshes skip that subprocess.
- The TUI writes the last successful inventory to
  `~/.cache/deploy-tools/tui-snapshot.json` (0600, scope-checked, git remote
  credentials redacted; `INVENTORY_NO_CACHE=1` disables it). Startup shows that
  cached snapshot immediately and refreshes in a worker, so the first visible
  data no longer waits for the full Docker walk. The cache is never a
  replacement for the fresh read: it is marked `CACHED`/`STALE`, refreshed in
  the background, and rewritten on success.
- The TUI shows the refresh duration and reuses the same caches across
  refreshes; the fix loop benefits from them too. Bundle-picker scans run in a
  worker (the dialog opens immediately), filter input is debounced, and detail
  renders are cached per snapshot/app/tab; hidden tabs render lazily.
- TUI snapshot data is indexed once (issues by app, err/warn counts, volumes
  by app, domain rows, search text), the app table updates only changed rows,
  and unchanged refreshes do no table work. Measured on 800 apps x 40k issues:
  populate 3.2s -> ~2ms, no-change refresh 2.7s -> ~20ms.

Audit: `~/.local/state/deploy-tools/audit.jsonl` (or `$XDG_STATE_HOME`,
`INVENTORY_AUDIT_LOG`), 0600, one redacted JSON line per action
(`ts, action, argv, cwd, rc, duration_ms, app, summary`), 5 × 1 MiB rotation.
`--no-audit` / `audit_log: false` disables it. A write failure warns and never
fails the command.

---

**Usage:**

```bash
chmod +x deploy-tools.py
./deploy-tools.py list                     # the board: running / not running / problems
./deploy-tools.py list --volumes           # what still uses a docker volume
./deploy-tools.py list --problems -v       # only issues, with mounts and sizes
./deploy-tools.py doctor
./deploy-tools.py fix --dry-run            # preview all fixes
./deploy-tools.py fix --fix-all --yes      # run all, fail-soft
./deploy-tools.py migrate-vol <app>/<ctr> --dry-run

# optional TUI
python3 -m pip install -r requirements-tui.txt
python3 deploy-tools-tui.py
python3 deploy-tools-tui-check.py
```
