# DATA — <repo name>

## Schema
<Tables, columns, types, nullability, defaults, relationships, indexes. Or write
"not applicable" for a pure library.>

| Table | Key columns | Relationships | Notes |
|---|---|---|---|
| | | | |

## API
| Method | Path | Purpose | Auth |
|---|---|---|---|
| | | | |

> For a library/SDK with no DB/HTTP: replace both sections with an
> **Exported interface** table (function/method, signature, purpose).

## Migrations
- Naming: `YYYYMMDD_HHMMSS_description`; new file per change; never edit applied.
- Reversible/expand-contract: <...>.
- Applied at: <boot/CI/manual>.
