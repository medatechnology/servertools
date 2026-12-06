# S-STACK — the Super-Smart Coding Standard (v2)

> **Prime directive: ACCURACY >>> EFFICIENCY >>> SIMPLICITY.**
> **Simplest first, scale later. Never break a consumer. Verify after every step.**
>
> **Binding once a repo references it** (see Appendix A). Read top-to-bottom
> before a task.
> **Precedence:** explicit user instruction → the repo's own security, release,
> and contract docs (authoritative for their domains) → this file → local
> convenience. Repo docs may be stricter; they must not weaken the §4 security,
> §10 compatibility, or §13 verification floors. A repo contract
> (`CONTRACTS.md`, `RELEASE-POLICY.md`, …) wins on shapes/defaults; if it would
> weaken those floors, stop and ask.
>
> **v2 adds:** verify-after-every-step, runtime check-first execution, caching /
> queueing / clustering ladders, race and conflict safety, "cannot fail"
> resilience, and strict non-breaking backward compatibility.
>
> **Map:** §1 loop · §2 runtime check-first · §3–§12 laws · §13 verification
> ladder · §14–§15 delivery/autonomy · §16 checklists · §17 banned.

---

## 0. The S-Stack in one breath

1. **S**tart with truth — understand, ask, check the docs/code/consumers, then verify your understanding.
2. **T**hink 360 — entity, failure modes, scale, concurrency, compatibility, security, cost; unanswered ⇒ configurable + safe default.
3. **A**rchitect once — reuse first, one source of truth, sense defaults, simplest mechanism that meets the need.
4. **C**heck every step — precheck → act → postcheck at runtime; verify plan, each increment, integration, and final result.
5. **K**eep it — secure, fast, scalable, observable, backward compatible, documented, recoverable.

**If it is not reused, configured, secured, verified, and non-breaking, it is not done.**

**One screen:** UNDERSTAND → CHECK → PLAN → REUSE → IMPLEMENT → INTEGRATE →
GATE → PRESENT → SYNC (verify at every arrow); every action follows
PRECHECK → DECIDE → ACT → POSTCHECK → RECORD.

---

## 1. The Loop — Verify After Every Step

**Rules:** (1) every step ends with a pass/fail verification gate; a failed gate
sends you back, never forward; (2) verify after each increment, not at the end;
(3) there is no separate "re-verify" phase — verification is built into every
step.

**Ask-vs-default:** ask only questions that change design, security, data, or
scope; batch ≤5 with options + recommended default (format §15). If unanswered
and reversible **inside an approved plan**: pick the safest configurable default,
implement both modes where cheap, and document it; never guess irreversibly.

| # | Step | Do | Verify before the next step |
|---|------|----|-----------------------------|
| 1 | **UNDERSTAND** | Restate goal + acceptance criteria; ground in repo/docs; ask what is ambiguous; never assume. | Understanding is correct: criteria restated, assumptions explicit, open questions answered or safe-default declared. |
| 2 | **CHECK** | Search docs (`AGENTS`, ecosystem, `_INDEX`, `CONTEXT/DATA/INTERNALS/OPS`), existing code/components, reuse registry, sibling libs, **and the consumers of what you will change**. Use code-map tools, not memory. | Findings stated: files found, how reused, consumer inventory, behavior contracts, duplicate check. |
| 3 | **PLAN** | Write a change packet (see §1.1) or a short `PLAN.md`: what/why, how, files, DB/API/config/UI impact, security, scale/concurrency, compatibility, failure modes, tests. | Plan self-checked against §2/§4/§7/§8/§9/§10 and independently reviewed/approved. |
| 4 | **DESIGN/REUSE** | Choose the simplest architecture that meets current + near-term scale (§5.1); reuse/extend before creating; define interfaces and seams. | No duplicate implementation; no premature Redis/Kafka/cluster; interfaces stable; library changes additive. |
| 5 | **IMPLEMENT** | One task at a time, smallest correct change; no opportunistic rewrites; follow conventions. | After **each** task: build/type/lint/unit pass, behavior matches acceptance, diff reviewed. |
| 6 | **INTEGRATE** | Migrations, config, contracts, UI, queues/cache wiring, feature flags. | Migration up/down, config defaults, contract tests, staging/real payload, canary check. |
| 7 | **FULL GATE** | Run the §13 ladder: static, unit, integration, contract/compat, security, performance, resilience/chaos, scale/load, E2E/UX, manual. This is the consolidated pre-present gate, not a second verify phase. | All gates green; evidence captured. |
| 8 | **PRESENT** | Report result, evidence, assumptions, risks, unproven items, rollback. | Every claim maps to evidence; no "should work". |
| 9 | **SYNC/ARCHIVE** | Update docs/state/decisions/specs; delete transient plan; follow release policy. | Docs current, no stale text, plan removed, consumers/changelog updated. |

### 1.1 Change packet (non-trivial work)
- **Explore** (no code): understand, map consumers, find constraints; ask questions.
- **Proposal:** why + what changes + what explicitly will NOT change (compat contract).
- **Design:** chosen approach, alternatives rejected, trade-offs, failure/scale/compat analysis.
- **Spec delta:** requirements/scenarios/edge cases (what "done" means).
- **Tasks:** ordered, atomic, each with its own acceptance + verification command.
- **Apply:** implement task-by-task, verify each task before the next; pause on ambiguity or design discovery, update artifacts instead of silently deviating.
- **Archive:** sync specs/docs, record decisions, close the loop.

Small work collapses this into one `PLAN.md`, but the verify gates never disappear.

---

## 2. Runtime Check-First Law (behavior, not just code reuse)

**Never act blind.** Every endpoint, command, button, job, and automation follows:

```
PRECHECK → DECIDE → ACT → POSTCHECK → RECORD
```

### 2.1 Precheck (all of it, before any side effect)
| Check | Question |
|---|---|
| Input | Valid, normalized, in range, within size/type limits? |
| Actor | Authenticated? Authorized for **this** resource and tenant? Server-side, not UI-only? |
| Target | Exists? Correct state/version? Not deleted/frozen/already done? |
| Dependency | Required package/service/network/config/migration present? |
| Limits | Quota, balance, rate, concurrency, payload, queue capacity available? |
| Replay | Duplicate request/idempotency key already processed? |
| Race | Can this be claimed atomically (constraint/transaction/CAS/lock)? |

### 2.2 Decide (explicit outcome, never implied)
| Situation | Decision |
|---|---|
| Already satisfied | **No-op success** (idempotent), log it. |
| Missing but safely remediable | If config allows auto-remediation → do it, then continue; else **ask/confirm**, else fail with actionable message. |
| Conflict / concurrent change | **409/retry** with backoff; never overwrite silently. |
| Unsafe / insufficient / forbidden | **Refuse** with reason and next step; no partial write. |

**Remediation is configurable, never assumed:** `AUTO_INSTALL_MISSING`,
`AUTO_REMEDIATE`, `REMEDIATION_MODE=auto|ask|deny`, `REQUIRE_CONFIRMATION_FOR=install,upgrade,delete,rotate`.
Safe defaults: auto for harmless/idempotent checks; **ask** for environment-changing,
destructive, or costly actions; always log the decision.

### 2.3 Act
Smallest possible side effect; one transaction/atomic operation where possible;
idempotency key; preserve order; no hidden extra writes.

### 2.4 Postcheck
Verify affected rows/state, re-read what should now exist, assert invariants, and
roll back/compensate on mismatch. **Only then return success, and only then emit
events/notifications.** Record who/what/why/pre-state/post-state in the audit log.

### 2.5 Race safety (mandatory)
- **Never** do check-then-act across a gap (TOCTOU). Make it atomic: unique
  constraint, conditional `UPDATE ... WHERE status=...`, transaction + row lock,
  compare-and-swap, or idempotency key.
- UI checks are UX only; the server/DB enforces the invariant.
- Concurrent double-submit, double-claim, double-spend, and duplicate insert must
  be impossible by construction, not by timing luck.

### 2.6 Examples
| Action | Wrong | S-Stack |
|---|---|---|
| **Billing transfer** | Deduct, then return success/error. | Check source/target exist, active, not frozen, currency, idempotency key; the balance read is advisory → in one transaction, debit with conditional `UPDATE ... WHERE balance >= amount` (or row lock) + double-entry ledger + audit → postcheck balances → receipt. Never trust client arithmetic. |
| **Enable UFW** | Call `ufw enable` blindly. | Check installed/enabled. If missing: install only when `AUTO_INSTALL_MISSING` allows, else ask/confirm/refuse. Enabling an inactive firewall is environment-changing: require `REQUIRE_CONFIRMATION_FOR=install,enable` or `--yes` unless explicitly configured auto. Always allow SSH first, enable, verify status, audit; already enabled = no-op success. |
| **Create member** | Insert and hope. | Check tenant/permission/plan quota/unique identity/relation targets → insert → postcheck row → emit event; idempotent on retry. |
| **Payment webhook** | Update status on any POST. | Verify signature, amount/currency, provider/status, idempotency/replay window → atomic status transition → ledger → notify. |
| **Queue job** | Enqueue and forget. | Bounded queue, idempotent handler, retry/backoff, DLQ, drain on shutdown, metrics. |

**This is the "smart check" rule:** *check first, remediate safely if configured,
act atomically, verify the result, and record it.*

---

## 3. Reuse Law (library first)

- **Check the reuse registry before writing any function.** If a capability is
  owned by a shared library, use it. Never partially reimplement "just this once".
- **Search order:** current file → repo shared code/components → sibling
  libraries → platform/standard library → new dependency (last resort).
- **One source of truth:** one query/service per data need, one component per UI
  concern, one validation schema, one formatter, one error/logging wrapper. The
  same member list on two pages is the **same component** with variants — never
  a second copy.
- **Rule of two:** duplicated logic in 2+ places ⇒ extract. Used by 2+ repos ⇒
  library. Single-repo only ⇒ local + record why extraction was not worth it.
- **Variants by parameter, not fork:** `variant`, `size`, `mode`, `actions`,
  `columns`, `view`. `ButtonPrimary`/`ButtonSecondary` duplicates are banned.
- **Extend libraries carefully:** additive only; preserve existing defaults and
  semantics; **never repurpose a field/default**; deprecate don't delete; a
  behavior/security change is a compatibility event; if a non-breaking change is
  impossible, **stop and ask**; never force a sibling upgrade.
- **Edit the library, don't fork it.** Generic capability → extract, register,
  document.
- **Shared-library design:** interface-first; no framework types in public API;
  pass context as a parameter, never store it; name middleware; prefix env keys.
- **Before deleting/depending:** check consumers, examples, tests, docs.
- **No unnecessary dependencies:** prefer platform/existing libs; justify every
  new package (maintenance, security, bundle/ops cost).

---

## 4. Security Law (must-have)

**Threat model first:** assets, actors, trust boundaries, entry points. **Default
deny. Fail closed for security; fail safe for availability** (decide explicitly).

| Area | Rule |
|---|---|
| SQL | Parameterized/ORM only; never concatenate; interpolate only parsed integers/validated identifiers (LIMIT/OFFSET, allowlisted table names). |
| Shell/OS | Argv arrays, never shell-string interpolation; validate usernames/paths; block traversal; size caps. |
| Outbound/SSRF | Allowlist destinations; block internal/metadata IPs; never fetch a user URL unchecked; timeout every call. |
| XSS | Context-aware output encoding; never render user HTML; CSP `default-src 'self'` + explicit sources; sanitize as defense-in-depth. |
| CSRF | SameSite cookies + CSRF token for cookie-auth mutations; never GET for writes. |
| CORS | Deny-by-default; explicit origin allowlist; no `*` in production; no ACAO on non-match; credentials only with explicit origins. |
| AuthN | Identity from verified session/JWT, never client-supplied IDs; short-lived access + rotating refresh; hash tokens/sessions at rest; constant-time comparisons. |
| AuthZ | Middleware authenticates, service authorizes; private by default; tenant scope server-side; test the role matrix; UI checks are not enforcement. |
| MFA | Only offer deliverable channels; never silently drop; verify-before-activate; recovery path. |
| Sessions | Revoke on password/role change; token-version/global revocation where needed; idle timeout. |
| Secrets | Env/secret manager only; never code/git/logs/client bundles; hash API keys; argon2id passwords; encrypt sensitive at rest; secret-scan; rotate on exposure. |
| Money/identity | **Server is the source of truth** for balances, prices, permissions, status. Never trust client arithmetic, flags, `user_id`, `company_id`, prices, or "already paid". |
| Single-use claims | Voucher/OTP/reset/claim = atomic conditional update (`WHERE used=0`); check affected rows; concurrent second attempt loses cleanly. |
| Webhooks | Verify provider signature (per header set); reject amount/currency mismatch; provider from config, not caller; replay window + idempotency. |
| Uploads | Auth required; extension/content-type/size allowlist; random stored name; store outside webroot; scan where available. |
| Transport | TLS everywhere; HSTS; secure cookie flags; trusted-proxy-only client IP. |
| Errors | Generic to clients; detailed only in logs; never leak stacks/SQL/paths/secrets. |
| Dependencies | Pinned/locked; `govulncheck`/`npm audit`; patch cadence; no abandoned packages; SBOM/supply-chain awareness. |
| Metering | Where metered: every authenticated call usage-logged, quota-checked, blocked with a clear code. |
| Data | Minimize PII; mask in UI/logs; retention documented; deletion supported; audit sensitive access. |
| Audit | Immutable audit row: who, what, when, from where, before/after, result. |

### 4.1 Rate limiting + **fail-to-ban schema** (mandatory)
Progressive: **throttle → lockout → temporary ban → escalation**. Reuse the
repo's existing limiter/ban/audit store first; the schema below is the normalized
view, not a parallel system.

| Component | Contents |
|---|---|
| `security_events` | id, ts, kind, scope (ip/account/identifier/route), key_hash, ip, user_id, route, outcome, meta |
| `ban_list` | id, scope, key_hash, reason, strike_count, first_seen, last_seen, banned_until, active, created_by |
| `rate_limit_policy` | window_seconds, max_failures, lock_seconds, ban_seconds, escalation_factor, captcha_after, allowlist, per-route overrides |

Rules: count failures; lockout after N/window; ban after M strikes; exponential
backoff; success clears strikes; auto-expiry; audited unban; `Retry-After` /
`X-RateLimit-*`; fail closed if the store is down; apply to login, OTP, reset,
webhooks, public writes, expensive endpoints. Edge fail2ban/WAF mirrors the same
knobs for SSH/HTTP.

### 4.2 Security review questions
Who controls each input? Which route is public? What on replay, tampering,
oversized input, missing auth, wrong tenant, revoked token, provider outage?
Is the default safe? Are secrets out of code/logs/client? Is abuse rate-limited
and ban-able? Can a concurrent second request double-spend/double-claim?
**A security fix that changes behavior is a compatibility event (§10).**

---

## 5. Flexibility, Defaults & Simplest-First

**Every behavior has a sane default; every real tunable is configurable.**
Zero-config must work; configuration makes it fit.

- **Precedence (follow the repo):** default env > config file > DB/settings >
  code default; env-first is common. Validate at startup; fail fast on
  missing/invalid; `.env.example` documents every key.
- **Config entry:** name, type, default, prod/dev recommendation, description,
  impact of wrong value, reload semantics. Never rename existing env vars; new
  vars always have fallback defaults.
- **Where:** operator/tenant tunables → settings DB + UI; secrets/deploy → env;
  structural → code defaults. Per-tenant overrides, feature flags, audited changes.
- **If the user did not answer:** implement as a setting with a documented
  default; support both modes when cheap (`single|multiple`, `hard|soft delete`,
  `auto_remediate|ask|deny`). Never silently ship one arbitrary mode.
- **Settings page:** every operator/tenant tunable appears on one consistent page
  — grouped, current + default shown, validated inline, reset-to-default, audited.

### 5.1 Simplest-first escalation ladder (for architecture choices)
| Need | Start (default) | Escalate only with evidence |
|---|---|---|
| Cache | request-scoped memo | bounded in-process TTL map → Redis/memcached → CDN/edge |
| Queue | synchronous (under request budget) | bounded in-process queue + workers → DB queue/outbox or Redis/NATS/SQS → Kafka/stream |
| Lock | DB unique constraint / conditional update | transaction row lock → distributed lock **with fencing token** |
| Rate limit | per-process token bucket | Redis/edge limiter |
| Cluster | single instance | stateless replicas + LB → read replicas, partition/shard |
| Search | indexed SQL | full-text index → search engine |

**Rule:** choose the first stage that meets current + near-term scale **safely**;
leave a clean seam; measure before escalating; document why the bigger thing is
needed. Adding Redis/NATS/Kafka/clustering without evidence is a failure.

### 5.2 Entity 360 (run for every new entity — example: Member)
| Dimension | Questions | Default if unanswered |
|---|---|---|
| Cardinality | One or many? Belong to many orgs/projects? | Configurable, default single |
| Identity | Unique keys, normalization, case, rename/merge? | Unique normalized key |
| Lifecycle | CRUD/archive/restore/deactivate? Hard or soft delete? Retention? | Hard delete unless DB doc records soft; **deactivate vs delete** configurable |
| Relations | Which tables? Required/optional? Cascade/restrict/set-null? | Explicit FK + `ON DELETE` |
| Permissions | Who sees/edits what? Owner/support/client/self? | Least privilege, server-enforced |
| States | Status machine, transitions, idempotency | Explicit enum + validation |
| Validation | Format/range/required/unique/size | Strict + field errors |
| Views | List/table/cards/grid, filters, sort, search, pagination, bulk, export | Table + cards, server-side |
| Defaults/UX | Prefill, empty/loading/error, mobile ~360px, a11y, i18n | Sensible defaults + all states |
| Config | Per-tenant/operator tunables? | Settings + env + defaults |
| Security | Abuse path, rate/ban, audit, PII | §4 baseline |
| Scale | Expected volume, hot keys, concurrency, cache/queue needs | Measure, index, paginate |
| Ops | Migration/backfill/rollback/observability | Reversible + logs/metrics |

---

## 6. UX & Views Law

**A page is just data.** One data source/query; presentation is a mode.

- **Standard views** for every collection: list, table, cards/grid (compact/
  board/calendar only if the domain needs it). Same data/filters; switch without
  refetch where possible; persisted view preference; sensible default.
- **One reusable `DataView`-style component** per collection: columns, filters,
  actions, selection, view mode, empty state, page size — not a new list
  implementation per page.
- **Server-side** pagination/filter/sort/search; default page size; hard max;
  total count; stable keys; never unbounded arrays.
- **Every state designed:** loading/skeleton, empty (with action), error (retry),
  success, partial/degraded, unauthorized, not-found, offline/optimistic.
- **Defaults everywhere:** prefill, sort/filter, timezone/currency/locale, page/
  view, visibility, actions. Useful with zero setup.
- **One settings home** and **schema/metadata-driven UI** where variants repeat
  (forms, filters, columns, plugin settings) — adding a field should not require
  a new page or a second mechanism.
- **Facts, not blind actions:** show live state/eligibility; only offer
  applicable actions; confirm destructive/long ones; progress + cancel.
- **UX quality:** responsive ~360px (no page horizontal scroll; wide tables
  scroll in their card), keyboard, labels, semantic HTML, contrast, dark mode,
  i18n, reduced motion. Errors inline; destructive confirmed.
- **Efficiency:** one query feeds all views; virtualize large lists; cache/
  normalize; no duplicate fetch per view.

---

## 7. Performance & Caching Law (aim 100×, prove it)

### 7.1 Performance
- **Measure first:** baseline, budget, profile, `EXPLAIN`. Optimize the measured
  hot path.
- **Queries:** no N+1 (eager-load/join/batch); index FKs/filters/sort; composite
  indexes; no `SELECT *`; bounded lists + keyset pagination; prepared queries;
  short transactions; pool limits; read replicas for reads. Replace
  check-then-insert with idempotent upserts where appropriate.
- **App:** parallelize independent I/O; batch; background slow work; stream
  large payloads; timeouts, size limits, backpressure, bounded queues.
- **Frontend:** code-split/lazy, virtualize >200 rows, image optimization,
  specific imports, bundle budget, memoize only when measured.
- **100× rule:** remove the algorithmic cause (N+1, full scan, per-row query,
  redundant work), then index/batch/cache; state before/after numbers.
- **Load test** at expected peak (+ headroom); measure p95/p99, error rate,
  memory, pool/queue depth.

### 7.2 Caching (correctness first)
- **A cache is never the source of truth.** Miss falls back to the source; write
  goes through the source; stale data has a documented bound.
- **Ladder:** §5.1 (request memo → bounded TTL map → Redis/memcached → CDN);
  choose the first row that meets hit-rate/latency/multi-instance needs.
- **Keys:** tenant + entity + version + params; never secrets/PII; never cache
  authorization decisions across users; namespace by deploy/version.
- **Lifetime:** TTL + jitter; max entries + eviction; bounded memory.
- **Invalidation:** delete/set on write; event bus for multi-instance; versioned
  keys for deploys; document what may be stale and for how long.
- **Stampede:** single-flight/lock/soft-TTL; negative caching short.
- **Observability:** hit/miss/eviction/stale-latency; measure, don't assume.
- **Do not cache** money balances, one-time tokens, or anything whose stale read
  can cause a wrong action, unless versioned/validated.

---

## 8. Scale, Queueing & Concurrency Law

### 8.1 Scale & clustering (design so clustering is easy)
- **Stateless services:** state in DB/cache/object store, not process memory;
  sessions shared; files in object storage; no local disk for critical state.
- **Horizontally scalable:** config externalized, health/readiness, graceful
  shutdown, rolling deploy with **N-1 compatibility**, idempotent startup.
- **Shared-nothing:** partition by tenant/key; read replicas for reads; primary
  for writes; connection pool per instance × instances < DB capacity.
- **Singleton work** (cron, migrations, leader jobs): leader election or DB
  lock/lease, not "every instance runs it".
- **IDs:** UUID/ULID/segment/sequence service; never expose guessable sequential
  IDs; cluster-safe generation.
- **Hot keys/partitions:** salt/shard; avoid one row/tenant taking all traffic.
- **Cache coherence:** invalidate across instances (pub/sub/short TTL/version).

### 8.2 Concurrency & race safety
| Risk | Prevention |
|---|---|
| Lost update | optimistic `version` check / row lock / atomic increment |
| Double spend / double claim | transaction + row lock + unique constraint + idempotency key |
| Duplicate insert on retry | unique key + `INSERT ... ON CONFLICT/IGNORE` + dedupe |
| Check-then-act race | conditional update / CAS / transaction; never TOCTOU |
| Concurrent job duplication | queue partition/consumer group + dedupe + lease |
| Cache/DB divergence | invalidate on write; versioned keys |
| Clock/order issues | UTC/DB time; monotonic IDs; don't rely on wall clock |
| Distributed lock bug | TTL + fencing token; assume lock can expire |

**Invariant:** the database/queue must enforce the rule; application checks are
UX/early-exit, not the only guard.

### 8.3 Queueing (decouple, absorb, retry, survive)
**Ladder:** §5.1 — synchronous (under request budget) → bounded in-process queue
+ workers → durable DB queue/outbox → Redis/NATS/SQS → Kafka/managed stream
(only for high throughput/replay/streams). Choose the first row that survives
the load; document why.

Mandatory properties:
- **Bounded** size + backpressure (reject 429/503 or shed, never OOM); queue age
  warning.
- **Durability** when loss matters (DB/outbox/recovery file); no silent loss of
  acknowledged work.
- **Idempotent consumers** + dedupe key; **at-least-once** delivery; exactly-once
  is an illusion built on idempotency.
- **Retry** with exponential backoff + jitter, max attempts, **DLQ**, poison-
  message handling.
- **Visibility/lease** timeout; heartbeat for long jobs; reclaim stuck jobs.
- **Ordering** only per partition key unless global order is truly required.
- **Drain on shutdown**; persist/requeue pending; startup recovery; **no auto-
  replay unless idempotent**.
- **Metrics:** depth, oldest age, throughput, failures, retries, DLQ, worker
  saturation; alert on backlog/age.
- **Scale:** partition consumers, autoscale workers, load-shed before OOM.
- Queueing is also **resilience**: it absorbs bursts and enables retries, so the
  app keeps serving at millions of users without crashing.

### 8.4 Multi-instance correctness checklist
No in-memory authoritative state; all writes idempotent; locks/leases safe;
cache invalidated cross-instance; singleton jobs elected; DB constraints own
uniqueness; rate limits global or documented per-instance; rolling deploy keeps
old+new compatible.

---

## 9. Resilience & "Cannot Fail" Law

**"Cannot fail" means:** fails safely (no corruption, no silent loss), degrades
gracefully, recovers automatically or with an operator runbook, and is observable.
It does **not** mean "ignore errors".

- **Timeouts everywhere:** DB, HTTP, cache, queue, file, external APIs. No
  infinite waits. Configure defaults + per-call overrides.
- **Retries:** only idempotent/retryable operations; exponential backoff +
  jitter; max attempts; circuit breaker for failing dependencies; bulkhead
  isolation; no retry storms.
- **Backpressure:** bounded queues/pools/workers; reject early with 429/503;
  load-shed low priority; never accept work you cannot finish.
- **Graceful degradation:** cache fallback, read-only mode, disable non-critical
  features, queue for later; security stays fail-closed. Document the mode.
- **Graceful shutdown:** mark not-ready (503) → stop accepting → drain in-flight
  requests (deadline) → stop consumers → drain/persist queue (DB/outbox/recovery
  file) → close pools/clients → flush logs → exit. Test SIGTERM during a request
  and with queued jobs. Startup detects recovery files; replay only if idempotent.
- **Crash safety:** transactions, unique constraints, idempotency keys, outbox,
  saga/compensation, recovery journal; no partial write without a way back.
- **Memory safety:** bounded maps/queues/arrays with TTL/eviction; stream/
  paginate; body/file/pool limits; avoid unbounded logs; leak test; memory
  restart as a last resort.
- **Failure tests (do at least one):** DB down, dependency timeout, queue full,
  duplicate delivery, disk full, process kill mid-write, slow consumer, clock
  skew, provider 5xx.
- **Observability:** liveness vs readiness, dependency checks, queue/cache/pool
  stats, error rate, latency, saturation, alerts.
- **Honesty:** state what was not tested; staging/canary/rollback required for
  risky changes. Never claim "cannot fail" without failure evidence.

---

## 10. Backward Compatibility Law (non-breaking by default)

**Existing consumers are sacred.** You are often updating a service that other
services already call. Never selfishly change request/response/behavior.

### 10.1 Never break (without explicit approval + migration plan)
- Remove/rename/retype/renumber a field, header, status code, error code/shape,
  enum member, event/subject, queue name, cache key format, CLI flag, env var.
- Change a default, validation strictness, ordering, nullability, units,
  timezone, pagination shape, or auth scope.
- Change DB column type/name/nullability/default in place; drop a table/column;
  change a primary/public ID scheme.
- Silently tighten security/business rules (this *is* a behavior change).

### 10.2 Allowed by default
New optional request fields (old servers ignore), new response fields (old
clients ignore unknown), new endpoints, new enum values (consumers must tolerate
unknown), new tables/columns, new config with a safe fallback, new methods.
Additive, versioned, and documented.

### 10.3 Update protocol (for updates to an existing service)
1. **Inventory consumers** (code search, docs/contracts, metrics/logs, tests) and
   the exact behavior they depend on.
2. **Diff against the reference/previous version**; trace changed branches to
   callers; list **preserved behaviors** and **intentional changes** separately.
3. **Contract tests** (consumer-driven) + real staging payloads for integrations
   you cannot fully test locally.
4. **Expand → migrate:** add new field/table/endpoint; dual-write/backfill;
   switch reads; keep old path during transition; then contract/remove later.
5. **Rollout:** feature flag, canary/blue-green, N-1 compatibility, rollback knob/
   version; monitor errors/latency and old-vs-new usage.
6. **Deprecate with notice:** announce, timeline, version; remove only when no
   consumers remain.
7. **Honest compatibility review:** what is proven, what is unproven, what needs
   sign-off; rollback instructions; no "100% safe" claim without evidence.

**For fragile/opaque clients** (devices, partners): preserve the exact wire
behavior; keep the old path/comment with `OLD/NEW/REVIEW` markers until verified;
never remove in the same change.

---

## 11. Errors, Logging & Observability Law

- **Errors:** typed/domain errors; wrap with context; central handler maps to
  status/code; never swallow; never panic in normal flow; user message ≠ internal
  detail; retry only idempotent operations; compensate partial failures; per-
  target isolation with actionable summary.
- **Structured logging:** timestamp, level, service, request/trace ID, user/
  tenant, route/action, latency, outcome, error code, queue/cache/pool context.
- **Configurable logger (reuse shared):** sinks `console|file|db|api`, level,
  format, rotation, **retention by days and/or size**, sampling, redaction,
  buffer/drop policy if a sink is down. Document env keys/defaults.
- **Never log** secrets/tokens/OTPs/passwords/full PII; redact at the logger.
- **Libraries stay quiet:** no stdout printing; caller owns logging.
- **Audit vs debug** separate: audit immutable/security-relevant/per-category
  retention + purge; debug sampled/rotated.
- **Observability:** metrics (rate/errors/duration/saturation), queue depth/age,
  cache hit/miss, pool stats, slow query/request logs, health/readiness, alerts,
  correlation ID end-to-end.
- **360 log design:** what/where/who can read/how long/searchable/cost/sink-down
  behavior.

---

## 12. Consistency & Conventions Law

One way to do each thing; follow existing patterns; deviation needs a reason.

### 12.1 Layering
`route/handler` (validate, delegate, respond) → `service` (business, authz,
transactions, typed errors) → `data` (queries only). No business logic in
handlers/ORM/triggers; no HTTP in services; no raw SQL in handlers; no side
effects inside a DB transaction (emit after commit). **One layer owns the data**
— dashboards/BFFs never touch the DB directly. Fixed pipeline order: request-id →
logging → security headers → CORS → rate-limit/ban → parsing → timeout → handler.

### 12.2 API
REST nouns; correct methods; nested ≤1 level. Envelope `{success,data,error,meta}`;
error `{code,message}`; repo contract wins on casing/shape (default
`UPPER_SNAKE` codes incl. `VALIDATION_ERROR|UNAUTHORIZED|FORBIDDEN|NOT_FOUND|
CONFLICT|RATE_LIMITED|INTERNAL_ERROR|BILLING_DISABLED`). Status: 200/201/204
success; 400 validation; 401 authn; 403 authz; 404; 409 conflict; 422 business
rule; 500 unexpected (logged, generic). Lists bounded per repo shape (offset or
page), default 20/max 100 unless repo says otherwise; collections marshal `[]`,
never `null`. Money integer minor units (zero-decimal IDR whole units), never
float. RFC3339 UTC; real JSON booleans. Idempotency keys for create/pay/retryable
mutations; version before breaking. Validate at boundary; strip unknown fields;
never pass raw bodies to DB.

### 12.3 Database
UUID/ULID PKs (or consistent project choice); plural `snake_case` tables,
singular columns; FK `*_id` + explicit `REFERENCES`/`ON DELETE`; `NOT NULL
DEFAULT false` booleans; `TIMESTAMPTZ`; integer money; enum/CHECK for status.
Index FKs + predicates; don't over-index. Every schema change = new reversible,
single-concern migration (`YYYYMMDD_HHMMSS_description`); never edit applied;
idempotent + applied at boot where applicable; expand/backfill/contract; expose
non-sequential public IDs; soft delete is a documented project decision; tenant
filter server-side; no `SELECT *`, no unbounded queries, no N+1.

### 12.4 Frontend
Strict TS, no `any`/`@ts-ignore`/unsafe casts; one component per file; shared
components; server data in a query library, not `useState`; local state only UI;
derived values computed; `useEffect` last resort + cleanup; schema forms; typed
props with safe defaults; variants over duplicates; one styling system/tokens;
mobile-first; a11y; error boundaries; async errors visible; form errors inline;
virtualize/lazy-load.

### 12.5 Naming, docs, CLI
Names describe intent; no magic values; functions one thing (~40 lines); guard
clauses. Exported symbols documented. CLI help is part of the feature (`Short`,
`Long`, copy-paste example); web action ⇄ CLI parity on the same core code.

---

## 13. Verification Ladder (after each step, full pass before presenting)

| Gate | Check |
|---|---|
| Static | Build, vet/typecheck, lint/format; no new warnings. |
| Unit | Pure logic, validation, security helpers, scope predicates, edge cases. |
| Integration | Handlers/services with fake DB/servers; no live keys; migrations apply. |
| Contract/compat | Old client payloads still pass; new fields additive; consumer tests. |
| Security | Injection payloads, authz/tenant isolation, CORS matrix, rate/ban, webhook ±, oversized input, traversal, secret redaction, concurrent double-claim. |
| Performance | No N+1, index/EXPLAIN, pagination, p95/p99, cached hit rate, benchmark. |
| Resilience | Timeout/retry/circuit/backpressure; kill mid-write; queue full; graceful shutdown; recovery. |
| Scale/concurrency | Load test at peak, concurrency race test, multi-instance duplicate test, pool/queue depth. |
| E2E/UX | Critical flows; ~360px + desktop; empty/loading/error/partial states. |
| Manual | Run it; inspect logs for noise/leaks; verify the actual behavior. |
| Diff | Minimal, consistent, no debug leftovers, docs updated. |

**Definition of Done:** code + tests + docs/state + all gates green + evidence.
A bug fix adds a regression test. Tests assert outcomes, are deterministic and
isolated, and never use real secrets. **If you did not run it, do not claim it.**

---

## 14. Docs, Release & Change Management

- **Docs are code:** update the nearest authoritative doc in the same change;
  single source of truth; remove stale/contradictory text; record decisions with
  rationale; no leftover `PLAN.md`.
- **State sync:** schema/endpoint → data doc; feature/status → history; non-
  obvious choice → decisions/internals; deploy/env → ops; shared interface →
  reuse registry; cross-repo contract → ecosystem; spec delta → spec archive.
- **Compatibility:** additive/deprecate/version (§10); consumers of shared libs
  keep compiling/behaving.
- **Release policy** (`RELEASE-POLICY.md` authoritative): tag push releases (not
  merge); `vMAJOR.MINOR.BUILD` patch-bump default; minor/major only when asked;
  never tag unless asked; one-command script; keep the 5 newest releases (tags
  kept); fix-release overwrites uninstalled tag; don't poll CI.
- **Local/production parity:** same code paths; config (not branches) changes
  behavior; no second implementation for demo/test.
- **Deploy safety:** pinned/immutable versions (documented latest-tracking
  exception), repeatable build, health check, backup before destructive
  migration, canary/rollback, no auto-rotate/auto-upgrade/auto-delete user data.
- **Honest reporting:** list unproven items, required staging checks, rollback
  knobs, and residual risks.

---

## 15. Autonomy & Asking Law

| Tier | Scope | Protocol |
|---|---|---|
| 1 — silent | reading, analysis, search, tests, docs, reversible internal refactors inside an approved plan | do it, log it |
| 2 — act + inform | reversible changes inside an approved plan, explicit one-off/one-line fixes, verification, applying an approved plan | act, then report |
| 3 — ask first | destructive/irreversible (delete data, reset, force-push, rotate secrets, release tag), schema/API breaks, security-model change, risky auto-remediation, dependency with license/security impact, scope/budget change, ambiguity, confidence <70% | evidence + options + recommendation; wait |

**Never fabricate.** Say "I don't know" or verify; never claim tests you did not
run; never assume a requirement; never widen scope silently.

**Question format:** one batch, ≤5 questions, each with options + recommended
default + consequence. Non-blocking answers follow §1's ask-vs-default rule
inside an approved plan.

---

## 16. Checklists (evidence gates)

### A. Before coding
- [ ] Goal/acceptance restated; ambiguities asked or safe default stated.
- [ ] Docs/code/reuse registry checked; existing implementation + consumers found.
- [ ] Entity 360, failure 360, scale/concurrency/compat 360 answered.
- [ ] Plan packet self-checked (§2/§4/§7/§8/§9/§10) and approved.
- [ ] Simplest mechanism chosen (§5.1); no premature Redis/queue/cluster.
- [ ] Threat model + fail-to-ban path + auto-remediation mode/config identified.
- [ ] Consumer inventory + preserved-behavior list written.

### B. Each increment
- [ ] Smallest change; one task; convention followed.
- [ ] Build/type/lint/unit pass after this increment.
- [ ] Behavior matches acceptance; runtime prechecks/postchecks present.
- [ ] Diff reviewed; no debug/secret/TODO leftovers.

### C. Pre-present (full)
- [ ] Static + unit + integration + contract/compat gates green.
- [ ] Security: injection, XSS, CORS, authz/tenant, rate/ban, webhook, secrets,
      concurrent double-claim.
- [ ] Perf: no N+1, bounded lists, indexes, measured numbers.
- [ ] Resilience: timeouts, retries, backpressure, shutdown, recovery, memory.
- [ ] Scale/concurrency: load test, race test, multi-instance test, pool/queue.
- [ ] Compat: old payloads pass, additive only, deprecation/rollback documented.
- [ ] UX: views/defaults/states, ~360px, a11y, i18n, settings page.
- [ ] Logs: typed errors, central handler, trace ID, redaction, retention.
- [ ] Docs/state synced; plan removed; no tag unless asked; evidence captured.

### D. Closeout
- [ ] Release/version/keep-5 policy followed; consumers checked.
- [ ] Migration reversible/backed up; deploy + rollback verified; canary plan.
- [ ] Monitoring/alerts/retention/queue depth in place; no surprise cost/noise.
- [ ] History/decision log updated; knowledge captured for the next agent.

---

## 17. Banned (instant fail)

- Blind actions; acting before checking; returning success without postcheck;
  check-then-act races; trusting client money/IDs/prices/permissions.
- Duplicate/near-duplicate implementations, copy-paste, reimplementing a
  registered library capability.
- String-built SQL/shell; `*` CORS; secrets in code/logs/client; debug on by
  default; unbounded uploads.
- Unbounded queries/lists/queues/caches/maps; `SELECT *`; N+1; missing indexes;
  no timeout; no backpressure; serial awaits for independent I/O.
- Queue without idempotency/DLQ/bounded size; auto-replay of non-idempotent
  work; cache as source of truth; caching authz/secrets; no invalidation.
- Adding Redis/NATS/Kafka/clustering before measuring; distributed lock without
  fencing; in-memory state that must be authoritative across instances.
- Breaking request/response/env/DB contracts without approval; removing fields;
  silently tightening validation; changing behavior without a compat review.
- Swallowed errors, `console.log`/`fmt.Println` as logging, no retention/redaction.
- `any`/`@ts-ignore`, business logic in components, index-as-key, effects for
  data fetching, state synced with state.
- Claiming done/cannot-fail without running verification or failure tests;
  silent assumptions; stale docs; release tags/destructive actions without ask.
- Over-engineering: a setting for everything, a dependency for one function,
  premature abstraction/cluster, a new pattern where an existing one fits.

---

## Appendix A — Workspace integration & sources

> **The authoritative work protocol is root `AGENTS.md`.** This appendix is a
> pointer, not a replacement; when they differ, root `AGENTS.md` wins.

- **Entry:** root `AGENTS.md` → project family ecosystem → repo `_INDEX.md` and
  its trigger docs; generate missing doc sets from `TEMPLATES.md`; harvest
  `LEGACY-*` instead of deleting; check `REUSE.md` before code.
- **Library fast path:** task names a shared library → `REUSE.md` Path column.
- **Structure:** Graft (`ask`/`skeleton`/`callers`/`map`), not sequential reads;
  batch reads.
- **Contracts:** `CONTRACTS.md` for API, `RELEASE-POLICY.md` for releases,
  `GUIDELINES/*` for detailed conventions, `TEMPLATES.md` for docs.
- **Plan gate:** beyond a one-line fix, `PLAN.md` at the target repo, show,
  "apply plan", delete, State Sync.
- **State sync:** update nearest data/history/internals/ops/ecosystem/reuse docs
  in the same change.
- **Binding:** S-Stack binds a repo once its agent instructions reference it.
  Root `AGENTS.md` is under a self-edit guardrail — ask the user to approve that
  one-line reference; do not self-edit. Until then repo docs stay authoritative.
- **Sources:** consolidated from internal agent-programming notes and public
  tooling references; duplicates, vendored/generated files, backups, and
  project-specific identifiers were removed. The rules above are self-contained.
- **Adoption line** (user-approved):
  > Follow `S-STACK.md` for all new code. It is binding; repo-specific docs may
  > be stricter but may not weaken its §4 security, §10 compatibility, or §13
  > verification guarantees. Evidence is required before any "done".

---

## Appendix B — When in doubt

Choose the safer default, the shared implementation, the simplest mechanism, the
additive change — then check, act, and verify.
