# more-lint

A checker for [More Protocol](https://github.com/krsboone/more-protocol) memory
stores. It reads a store and reports where the files have drifted from the
spec, where the lifecycle rules have not been applied, and where upkeep is due.
It follows spec v0.9; v0.7 and v0.8 stores use the same format.

[`more-map`](https://github.com/krsboone/more-map) shows you the shape of a
store. `more-lint` tells you what needs fixing.

## Usage

```bash
pip install pyyaml
python3 more_lint.py                 # lints the store at $MORE_PATH
python3 more_lint.py ~/my-store      # or a path
python3 more_lint.py --strict        # warnings fail too (for CI or a pre-commit hook)
python3 more_lint.py --quiet         # errors and warnings only
```

Exit status is 0 when clean, 1 on any error (or any warning with `--strict`).

## What it checks

**Errors** — the store or a memory is malformed against the spec:
- `MORE.md` or `MEMORY.md` missing, or `MORE.md` without `protocol`/`version`
- required frontmatter fields missing (`id`, `type`, `trust`, `status`, `created`, `author`, `subject`; journal entries need only `type`, `created`, `subject`)
- unknown `type`, `trust`, `author`, or a `status` that is not valid for the type
- duplicate ids, journal entries included: one without `id:` gets `journal-{created}`, so two entries on the same day need an explicit `id:` on one of them; dates that are not `YYYY-MM-DD`; `updated` before `created`
- `deprecated` or `expired` without a `deprecated_reason`
- constraints without `scope`, or project-scoped without `project`
- index links that point at files that do not exist

**Warnings** — drift the spec says to correct:
- legacy field names (`expires_after`, `mirrored_to`, `mirrored_from`, `mirror_policy`, journal `date`/`session`)
- in-flight handoffs past their `expires` date, or untouched longer than `--stale-days`
- `resolved` handoffs older than `--resolved-days` that should be deprecated
- `superseded` handoffs that do not point at their successor
- `mirror_of` / `mirrors` values that are not `more://` URIs
- active memories not listed in `MEMORY.md`; an index over 200 lines, or an entry over `--entry-chars`
- in the index's focus table: a focus no memory is tagged with, one whose starting point lacks its tag, or a word that belongs to two
- a newest journal entry over `--journal-words`, since it loads at every start
- a look back over the journal that is due, counted from the `Last look: YYYY-MM-DD` line in `MEMORY.md`
- uncommitted changes or unpushed commits in the store's git repo
- an `assessment/` directory whose newest snapshot is older than `--assessment-days`

**Info** — worth knowing, not wrong:
- files with no frontmatter (narrative or procedural files outside the spec)
- extra frontmatter fields the spec does not define
- a nested store or git repository inside the store (skipped)
- in-flight handoffs missing the recommended body sections, or without an `expires` date
- a journal whose newest entry is older than `--journal-days`; how many older entries run long
- handoffs that belong to no focus, when the index has a focus table
- a handoff tagged `conversation` that has gone quiet. It's an invitation, not stale work

## Thresholds

| Flag | Default | Meaning |
|---|---|---|
| `--stale-days` | 45 | an `active`/`partial` handoff untouched this long is flagged |
| `--resolved-days` | 14 | a `resolved` handoff older than this should be deprecated |
| `--assessment-days` | 45 | warn when the latest assessment snapshot is older than this |
| `--journal-days` | 30 | note when the latest journal entry is older than this |
| `--entry-chars` | 300 | an index entry longer than this is flagged; the spec aims for about 200 |
| `--journal-words` | 300 | a journal entry longer than this is flagged |
| `--look-entries` | 10 | a look back is due after this many new journal entries |
| `--look-days` | 45 | or after this many days, if there are any new entries |

## Tests

```bash
python3 test_more_lint.py
```

## Why

Six months into daily use of the reference store, a review found eighteen
"active" handoffs of which none were in flight, an expiry rule measured in a
unit nobody tracked, a journal format that had drifted away from the spec,
and two months of memory that had never been committed. Every one of those
is a rule that already existed. This tool makes them fire.

## License

MIT
