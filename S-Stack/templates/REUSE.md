# REUSE — capability registry

> Check this before writing any function. If a capability is listed, use the
> owning library. Do not reimplement, not even "just this once".

| Capability | Owning library | Path / package | Entry point | Notes |
|---|---|---|---|---|
| <env/config> | <lib> | <path> | <function> | |
| <logging> | <lib> | <path> | <function> | |
| <errors> | <lib> | <path> | <type> | |
| <validation> | <lib> | <path> | <schema> | |
| <cache/TTL> | <lib> | <path> | <type> | |
| <queue> | <lib> | <path> | <type> | |
| <auth/crypto> | <lib> | <path> | <function> | |

## Compatibility rule (binding)

Libraries are shared by other repos. Changes are **additive by default** unless
the user explicitly approves a break:

1. New fields/methods/types/files only; existing signatures/defaults/semantics
   keep working.
2. Never repurpose an existing field or default. A behavioral/security fix that
   changes observable results is a compatibility event — announce it and ask
   before shipping if consumers can be affected.
3. Optional extensions use type assertions/interface upgrades so old adapters
   keep compiling.
4. Deprecate, don't delete; keep old exports until a major version is approved.
5. A new consumer must never force a sibling upgrade.

## When nothing matches

1. Search this repo for an existing local helper first.
2. Used (or clearly will be used) by more than one repo → extract to the
   closest existing library; otherwise propose a new library (name, one-line
   scope, consumers) as part of the plan.
3. Genuinely single-repo and unlikely to be reused → write it locally and record
   why it was not extracted.
4. Never skip steps 1–3 "to save time".

## New-library checklist

- [ ] No existing library owns the domain.
- [ ] Name + one-line purpose + consuming repos.
- [ ] Wired locally (`replace`/workspace package) for editable dev.
- [ ] Row added to this registry.
- [ ] Consumers' ecosystem/docs updated.
- [ ] Minimal docs created once it has real content.
