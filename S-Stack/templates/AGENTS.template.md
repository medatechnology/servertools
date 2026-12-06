# AGENTS.md

Read `S-STACK.md` first. It is binding for all new code and changes.
(If this folder was copied as-is and the standard stays at
`S-Stack/S-STACK.md`, read that path instead.)

Also read: `CONTEXT.md`, `DATA.md` (if present).

Stack: <language / framework / database / runtime>
Commands:
- build: `<command>`
- test: `<command>`
- lint/typecheck: `<command>`
- run: `<command>`

Rules:
- Non-trivial work: write `PLAN.md`, show it, implement only after "apply plan",
  then delete it and sync docs/state.
- Never break existing consumers (request/response/env/DB contracts).
- Check first, act atomically, verify the result; verify after every step.
- Prefer existing code/libraries; one source of truth; no duplicates.
- Ask when requirements are ambiguous; never assume silently.
- Report evidence for every "done" — do not claim what you did not run.

Project-specific rules:
- <add only what is unique to this repo>
