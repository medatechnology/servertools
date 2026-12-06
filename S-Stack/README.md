# S-Stack — portable coding standard

This folder is self-contained. It holds the S-Stack standard and copy-ready
starters. Copy it (or its contents) into a new project and the agent has the
rules, the entry point, and the optional governance files.

```
S-Stack/
├── README.md                 ← this file
├── S-STACK.md                ← the standard (single source of truth)
└── templates/
    ├── AGENTS.template.md    ← required entry point (copy as `AGENTS.md`)
    ├── REUSE.md              ← optional: shared capability registry
    ├── RELEASE-POLICY.md     ← optional: release rules
    ├── CONTRACTS.md          ← optional: cross-service API contract
    └── docs/
        ├── _INDEX.md         ← optional doc map
        ├── CONTEXT.md        ← what it is / stack / architecture / conventions
        ├── DATA.md           ← schema + API (or exported interface)
        ├── HISTORY.md        ← decisions, features, superseded
        ├── INTERNALS.md      ← design choices and why
        └── OPS.md            ← deploy / release / env
```

## Copy it into a project

### Option A — recommended (standalone project)
Copy the two required files to the project root:

```powershell
Copy-Item .\S-Stack\S-STACK.md C:\path\to\new-project\
Copy-Item .\S-Stack\templates\AGENTS.template.md C:\path\to\new-project\AGENTS.md
```

Then edit `AGENTS.md`: fill the stack and the build/test/lint/run commands.
That is enough. Add the optional files only when they become true:

> The template is named `AGENTS.template.md` on purpose so it is not auto-read
> as live instructions while it sits in this folder. Copy/rename it to
> `AGENTS.md` in the target project root.

| Copy later | When |
|---|---|
| `templates/REUSE.md` | You own shared libraries or have 2+ repos |
| `templates/RELEASE-POLICY.md` | The project actually ships tagged releases |
| `templates/CONTRACTS.md` | Another service depends on your request/response shapes |
| `templates/docs/*` | You want the standard doc set (`CONTEXT`, `DATA`, …) |

### Option B — keep the folder as-is
Copy the whole `S-Stack/` folder into the project. Then add a **root**
`AGENTS.md` (agents auto-read the root file, not files inside subfolders):

```md
# AGENTS.md
Read `S-Stack/S-STACK.md` first. It is binding for all new code.
Stack: <...>. Commands: <...>.
```

Option A is simpler; Option B keeps the standard isolated from app code.

### Inside an existing multi-repo workspace
Do not copy the workspace root `AGENTS.md`, `REUSE.md`, `TEMPLATES.md`, or
`RELEASE-POLICY.md` into a new repo. Reference them, and copy/link S-Stack:

- Keep the standard at `<workspace>/S-Stack/S-STACK.md` and add one line to the
  new repo's `AGENTS.md` or `_INDEX.md`: `Follow ../S-Stack/S-STACK.md`.
- Or copy `S-STACK.md` + `templates/AGENTS.template.md` (renamed to `AGENTS.md`)
  into the repo if it must be standalone.
- Generate `_INDEX/CONTEXT/DATA/HISTORY/INTERNALS/OPS` from the workspace
  `TEMPLATES.md` — do not copy another repo's facts.

## What is binding, and when

`S-STACK.md` binds a repo once its agent instructions reference it. The
reference normally lives in the root `AGENTS.md` (or `CLAUDE.md`/equivalent for
other agent tools). Without that one-line pointer, an agent may never read the
standard.

- The standard is a **floor**: repo docs may be stricter, not weaker.
- Repo contracts (API/release/security) win on their facts; they may not weaken
  the security, compatibility, or verification floors.
- If the workspace root `AGENTS.md` is protected by a self-edit guardrail, ask
  the user to approve the reference line; do not edit it silently.

## Keeping it current

This folder is the single source of truth. To update a project, copy the new
`S-STACK.md` over the old one (or point the project at this folder). Do not
fork the standard into project-specific variants — put project-specific rules
in that project's `AGENTS.md`/docs instead.

## Minimal checklist after copying

- [ ] `S-STACK.md` is at the project root (or referenced with the right path).
- [ ] `AGENTS.md` exists at the project root and says “read S-STACK.md first”.
- [ ] `AGENTS.md` lists the real build/test/lint/run commands.
- [ ] `.env.example` exists with no real secrets.
- [ ] Non-trivial work uses the plan gate (`PLAN.md` → “apply plan”).
- [ ] Every change ends with the verification gate; docs/state are synced.
