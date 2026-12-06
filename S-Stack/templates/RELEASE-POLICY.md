# RELEASE-POLICY

> Binding for this repo if it ships releases. Replace placeholders with the
> repo's actual script, CI, and platform. S-Stack §14 carries the default rules;
> this file is the repo-specific source of truth.

## 0. Version scheme
- Format: **`vMAJOR.MINOR.BUILD`** (e.g. `v1.8.1`).
- "build"/"new build"/"next build" → increment only the last digit.
- Bump MINOR only when the user explicitly says minor/feature release.
- Bump MAJOR only when the user explicitly says major.
- When unsure, patch-bump.

## 1. Release signal and safety
- A **tag push** is the release signal; merging/pushing `main` must not release.
- Never create or push a release tag unless the user explicitly asks.
- The tag pusher/CI needs the minimum credentials; do not print secrets.
- A release must be built from a clean, tested tree.

## 2. One command
- Repo script: `<./scripts/release.sh vX.Y.Z "message">` (replace).
- It runs build/type-check/tests, commits, pushes `main`, creates and pushes the
  tag; CI builds/upload assets. Do not hand-run the steps or poll CI after the
  script prints success.
- Optional push-only (docs/policy, no release): `<command>`.

## 3. Retention
- Keep the **5 most recent releases** (GitHub Releases/assets). Run the prune as
  the final workflow step, after the new release uploads.
- **Tags are kept on purpose**; prune tags only manually if ever required.

## 4. Fix-release rule
A fix to a release **nobody has installed yet** overwrites the existing tag
(force-move + delete/re-push). Never bump in that case. Bump only when the
previous tag may be installed. Never re-tag an installed release.

## 5. Repo-specific details
- Release script: `<path>`
- Workflow/CI: `<path>`
- Platforms/artifacts: `<...>`
- Secrets/permissions: `<...>`
- Rollback procedure: `<...>`
