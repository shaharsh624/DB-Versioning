# Decision log

Status key: **Decided** (in context.md/plan.md), **Approved** (agreed in review),
**Validated** (proved by an experiment), **Open**.

| # | Decision | Status |
|---|----------|--------|
| 1 | Complete logical snapshot per commit, content-addressed objects | Decided |
| 2 | Record identity separate from physical primary key | Decided, Validated (E3) |
| 3 | Row identity map stored INSIDE the data chunks, not only in the metadata DB (keeps commits self-contained; no per-commit copy) | Approved, not yet built |
| 4 | Drop single-valued created_in/deleted_in columns (meaningless in a commit DAG); derive from manifests | Approved, not yet built |
| 5 | Bucket chunks by record UUID, not physical key | Approved earlier; **proposed to change** (see 13) |
| 6 | PK-change detection is a warning heuristic, not a guarantee | Approved, Validated (E3) |
| 7 | Text-format values under pinned session settings, sorted by encoded bytes | Validated (E1) |
| 8 | Merge in identity space, assign real numbers afterwards | Validated (E3) |
| 9 | Numbering policy: ours keeps numbers; colliding theirs-only get new sequence values; sequences end at GREATEST | Validated (E3) |
| 10 | Chunk size | Proposed: about max(16 KB, table size / 8192) (E2/E7) |
| 11 | Cyclic and self-referencing tables, deferrable constraints: drop only the circular FKs, load, re-add (re-validates), one transaction | Validated (E4) |
| 12 | Capture ALL sequences with exact state; one running counter per sequence; merged value = GREATEST; identity columns restore via COPY | Validated (E5) |
| 13 | **Proposed change:** single-column integer keys -> fixed-width KEY RANGES (width chosen once, never needs a re-split); other keys -> record-UUID prefix. Reason: uuid-bucketing rewrote nearly every piece on appends (140x vs 1x) | Needs your approval (E2) |
| 14 | **Proposed change:** store PostgreSQL's own COPY text lines unchanged in each piece (identity + key blocks kept separately); keep parsed form only for changed rows. Same information as E1 format (tested), restore ~3x faster, no decode code | Needs your approval (E7) |
| 15 | **Proposed change:** restore = create tables bare, COPY, then add keys, indexes, foreign keys and triggers (4.4x faster; re-validates; handles cycles naturally) | Needs your approval (E6) |
| 16 | Stream pieces to disk instead of building whole tables in memory (about 0.4 KB of Python memory per row) | Required for Phase 1 (E7) |
| 17 | Stamp the PostgreSQL version in each commit; verify the fingerprint after every restore | Proposed |
| 18 | Optional fast path: keep a template database per commit, `CREATE DATABASE ... TEMPLATE` (0.13-0.30 s per 119 MB) | Open, Phase 4 |
