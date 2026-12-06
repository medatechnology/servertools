# OPS — <repo name>

## Deployment
- Env/keys: <...> (never real secrets).
- Steps/gates: <build → migrate → deploy → health check>.
- Profiles/environments: <local/staging/prod>.
- Rollback: <...>.
- Backup before destructive migrations: <yes/no + how>.

## Releasing
- Binding policy: `RELEASE-POLICY.md` (if present) + S-Stack §14.
- Tag push is the release signal, never a merge; never tag unless asked.
- One command: `<script>`. CI: `<workflow>`. Keep 5 newest releases.
- Fix-release: overwrite uninstalled tag, never bump/re-tag installed.

## Observability
- Logs: <sinks, retention days/size, redaction>.
- Metrics/alerts: <rate/errors/duration/saturation, queue depth, cache hit>.
- Health: liveness/readiness endpoints; graceful shutdown/drain verified.

## Runbook
- <start/stop/restart, common failures, dependency-down behavior>.
