# CONTRACTS — cross-service API

> Authoritative for the endpoints/shapes below. If this file is absent, S-Stack
> §10 + §12.2 are the default. Fill only what actually exists; do not invent.

## Envelope
Every response: `{ "success": bool, "data": ..., "error": ..., "meta": ... }`.
Errors: `{ "success": false, "error": { "code": "...", "message": "..." } }`.
Default codes: `VALIDATION_ERROR | UNAUTHORIZED | FORBIDDEN | NOT_FOUND |
CONFLICT | RATE_LIMITED | INTERNAL_ERROR | BILLING_DISABLED` (repo may add).

## Conventions
- Dates: RFC3339 UTC for new endpoints; legacy formats documented per endpoint.
- Money: integer minor units; zero-decimal currencies (e.g. IDR) in whole units.
- Booleans: real JSON bool. Lists: bounded; `[]` never `null`.
- Pagination: `{ items, total, limit, offset }` (or declared `page` shape).
- Idempotency: key required for create/pay/retryable mutations.
- Versioning: additive changes only; breaking changes need a version + approval.

## Endpoints
| Method | Path | Request | Response | Auth / scope | Notes |
|---|---|---|---|---|---|
| <GET> | </path> | <body/query> | <shape> | <role> | |

## Authorization matrix
| Capability | <role A> | <role B> | <role C> |
|---|---|---|---|
| <read own/all> | | | |
| <write> | | | |

## Compatibility
- Existing consumers are sacred; never rename/remove/retype fields, statuses,
  error codes, defaults, or behavior without an approved migration.
- New optional fields/endpoints/enum values only; consumers must tolerate
  unknown fields/enums.
- Deprecate with notice; remove only when no consumers remain.
- Contract tests + staging payloads required before changing a live contract.
