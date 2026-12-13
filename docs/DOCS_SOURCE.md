# Documentation Source & Sync Record

This `docs/` directory contains the full architecture specification for the
J.A.R.V.I.S AI Operating System, copied here so the repository is
self-contained per DIRECTORY_STRUCTURE.md §5.

## Provenance

- **36 of 39 files** were copied directly from the live project knowledge
  mount (`/mnt/project`) on the date of this sync.
- **3 files — `INTERFACES.md`, `MODEL_PROVIDER.md`, `PROMPTING_GUIDE.md` —
  were reconstructed verbatim from the specification content originally
  provided at the start of this implementation conversation**, because they
  are not present in the live project mount as of this sync. This is a real
  discrepancy between the conversation's original document set and the
  current state of the project's knowledge base, not an implementation
  decision. If these 3 files were intentionally removed or superseded
  upstream, re-sync this directory from the live source; if they were
  dropped unintentionally, re-add them to the project's knowledge base so
  future syncs stay accurate.

## Correction to a prior claim

During Phase 1 roadmap planning, this project (Claude) stated that
`INTERFACES.md`, `MODEL_PROVIDER.md`, and `PROMPTING_GUIDE.md` each existed
in **two conflicting versions**, and asked which to treat as canonical.
That claim was incorrect. On copying the actual source content, each file
exists in exactly **one version**, and that single version already matches
what was described as "Version B" at the time (e.g. `IConfiguration` with
`get()`, `IEventBus` with `dispatch()`, `ILogger` with `audit()`,
`IManager`-equivalent with `initialize()/shutdown()/health()/reload()/
status()`). No interface redesign was needed as a result of this
correction — the resolution already adopted happens to match the one real
document — but the earlier claim of a genuine conflict was a mistake and is
recorded here for the sake of an accurate history, not repeated as fact
going forward.

## Re-sync process

To refresh this directory from the canonical source in the future:

```bash
cp /mnt/project/*.md docs/
```

Then diff against the previous copies before committing, since this
directory is meant to mirror the canonical source exactly, not diverge
from it.
