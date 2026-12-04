# Decision log

Status key: **Decided** (in context.md/plan.md), **Approved** (agreed in review),
**Validated** (proved by an experiment), **Open**.

| # | Decision | Status |
|---|----------|--------|
| 1 | Complete logical snapshot per commit, content-addressed objects | Decided |
| 2 | Record identity separate from physical primary key | Decided, Validated (E3) |
| 3 | Row identity map stored INSIDE the data chunks, not only in the metadata DB (keeps commits self-contained; no per-commit copy) | Approved, chunk format built (step A) |
| 4 | Drop single-valued created_in/deleted_in columns (meaningless in a commit DAG); derive from manifests | Approved, not yet built |
| 5 | Bucket chunks by record UUID, not physical key | Superseded by 13 for single integer keys |
| 6 | PK-change detection is a warning heuristic, not a guarantee | Approved, Validated (E3) |
| 7 | Text-format values under pinned session settings, sorted by encoded bytes | Validated (E1) |
| 8 | Merge in identity space, assign real numbers afterwards | Validated (E3) |
| 9 | Numbering policy: ours keeps numbers; colliding theirs-only get new sequence values; sequences end at GREATEST | Validated (E3) |
| 10 | Chunk size: about max(16 KB, table size / 8192) (E2/E7) | Approved |
| 11 | Cyclic and self-referencing tables, deferrable constraints: drop only the circular FKs, load, re-add (re-validates), one transaction | Validated (E4) |
| 12 | Capture ALL sequences with exact state; one running counter per sequence; merged value = GREATEST; identity columns restore via COPY | Validated (E5) |
| 13 | **Change to 5:** single-column integer keys -> fixed-width KEY RANGES (width chosen once, never needs a re-split); other keys -> record-UUID prefix (not built: refused in milestone 1, open question). Reason: uuid-bucketing rewrote nearly every piece on appends (140x vs 1x) | Approved (E2) |
| 14 | Store PostgreSQL's own COPY text lines unchanged in each piece (identity + key blocks kept separately); keep parsed form only for changed rows. Same information as E1 format (tested), restore ~3x faster, no decode code | Approved (E7), built (step A) |
| 15 | Restore = create tables bare, COPY, then add keys, indexes, foreign keys and triggers (4.4x faster; re-validates; handles cycles naturally) | Approved (E6) |
| 16 | Stream pieces to disk instead of building whole tables in memory (about 0.4 KB of Python memory per row) | Approved, required for Phase 1 (E7) |
| 17 | Stamp the PostgreSQL major version in each commit; verify the fingerprint after every restore | Approved, version stamp built (step A) |
| 18 | Optional fast path: keep a template database per commit, `CREATE DATABASE ... TEMPLATE` (0.13-0.30 s per 119 MB) | Open, Phase 4 |
| 19 | Commit parent = the working database's BASE commit; publish only if the branch is still at that base (fixes a lost update when two databases commit to one branch) | Approved (Phase 2) (Phase 2 spec section 0) |
| 20 | One PostgreSQL database per branch; checkout switches databases, never re-restores over one | Approved (Phase 2) |
| 21 | pgv creates working databases on a configured server, default name `<repo>_<branch>` | Approved (Phase 2) |
| 22 | A worktree is bound to its database's OID; a re-created database is refused | Approved (Phase 2) |
| 23 | Uncommitted-work protection for checkout, worktree remove and branch delete | Approved (Phase 2) |
| 24 | Schema diff is a readable report only; no SQL migration generation in Phase 2 | Approved (Phase 2) |
| 25 | Data diff matches rows by record UUID, reads only chunks that differ, limit 1M changed rows | Approved (Phase 2) |
| 26 | `commit --branch` removed: a worktree commits only to its own branch | Approved (Phase 2) |
| 27 | Merge base = best common ancestor from commit objects; criss-cross histories refused | Approved (Phase 3) |
| 28 | Phase 0 merge rules (8, 9) applied streamed per key range; FK values compared and carried by record identity | Approved (Phase 3) |
| 29 | Merge result built and validated in an isolated scratch database; SQL checks turn constraint violations into readable conflicts | Approved (Phase 3) |
| 30 | Object-level three-way schema merge; rows lacking a new column get its DEFAULT; no ALTER scripts | Approved (Phase 3) |
| 31 | Conflicts stop the merge with a full report; `--prefer ours/theirs` resolves row conflicts only | Approved (Phase 3) |
| 32 | After publishing, the working database is updated in place (TRUNCATE+reload, or rebuild if the schema changed); not atomic with publishing | Approved (Phase 3) |
| 33 | `pgv update` fast-forwards a stale working database to its branch head | Approved (Phase 3) |
| 34 | Fast-forward when ours is an ancestor of theirs; `--no-ff` forces a merge commit | Approved (Phase 3) |
| 35 | Merge refuses FKs to non-primary-key columns, and dirty or stale working databases | Approved (Phase 3) |
| 36 | Phase 0 in-memory merge code retired only after Phase 3 reproduces its scenarios (user asked then) | Done: retired 2026-11-28 after the user's go-ahead (pgv/identity, merge/data_merge.py, postgres/restore.py and their tests); scenarios covered by Phase 3 tests |
| 37 | Phase 4 split into sub-phases 4a reliability, 4b measurement and scale, 4c breadth, 4d identity tracking, 4e remote; each approved separately; 4a and 4b first | Approved (Phase 4) |
| 38 | GC: mark from branches and worktree bases; sweep unreachable objects older than 24 h; GC lock (shared for writers, exclusive for gc); reused objects refresh their file time; `gc` reports, `gc --apply` deletes | Approved (Phase 4) |
| 39 | `pgv doctor` reports crash leftovers; `--repair` only marks abandoned operations, deletes old temp files and drops recorded scratch databases | Approved (Phase 4) |
| 40 | Long captures: progress output, optional `--timeout`, warning after 10 minutes, Ctrl-C safe | Approved (Phase 4) |
| 41 | Tests run as a non-superuser role (LOGIN, CREATEDB); an admin connection only for setup that needs it | Approved (Phase 4) |
| 42 | Benchmarks at 1M and 10M rows for every command; optimisations proposed one by one from the numbers | Approved (Phase 4) |
| 43 | `pgv rechunk TABLE` (explicit one-table rewrite with a new width) only if 4b shows the need | Approved (Phase 4) |
| 44 | Native UUID keys: the key is the record identity. **Amended 2026-11-29 (user approved):** chunked by KEY RANGES on the UUID's 128-bit value (width fixed at the first commit, like integers), not by its first 32 bits, which put every time-ordered (v7) UUID of several years into one chunk | Approved (Phase 4c-e), amended |
| 45 | Other and composite keys: record UUIDs as for integers; buckets by MD5 of the key's COPY text (PostgreSQL computes it for streaming, Python for lookups); in-chunk order by key bytes; chunk format PGC2 (PGC1 still read) | Approved (Phase 4c-e) |
| 46 | Merge: only integer keys with a sequence are renumbered; UUID keys compared as the same record; other keys created on both branches are a conflict (`--prefer` resolves) | Approved (Phase 4c-e) |
| 47 | Tables without a primary key stay refused | Approved (Phase 4c-e); amended by 55 |
| 48 | New types (network, bit strings, xml, ranges/multiranges, money with lc_monetary pinned, domains, arrays of these), each after an exact round-trip test | Approved (Phase 4c-e) |
| 49 | New schema objects: views, materialized views (data recomputed), SQL/PL/pgSQL functions and procedures, triggers (created after loading), RLS policies, comments; merged as whole objects | Approved (Phase 4c-e) |
| 50 | 4d: opt-in trigger-based identity tracking in a `pgv_track` schema, read in the capture snapshot; logical decoding not used | Approved (Phase 4c-e) |
| 51 | 4e: remotes = object store (folder or S3-compatible) + metadata DB; push publishes last; fetch with remote-tracking names; clone and partial clone; S3 as an optional extra; ~~MinIO~~ **SeaweedFS** for tests | Approved (Phase 4c-e); built. Accepted 2026-11-29 without the S3 run (the MinIO image could not be pulled). **Amended 2026-12-02 (user approved):** MinIO's free edition was archived (April 2026), so the tests use SeaweedFS 4.56 (Apache 2.0, `scripts/setup_test_s3.ps1`); the S3 tests now RUN and pass, and 7 planted S3 bugs are caught. Still not run against Amazon S3 itself |
| 52 | Order 4c keys, 4c types, 4c objects, 4d, 4e; each part with its own acceptance tests and approval gate | Approved (Phase 4c-e) |
| 53 | 4f speed-ups: A row fingerprints per chunk in the manifest (format 3) so unchanged chunks are reused without opening them; B doctor verifies each object once; C in-place reload drops and re-creates indexes and keys around the load | Approved (Phase 4f) |
| 54 | Remote objects encrypted with AES-256-GCM at push (decrypted at fetch and by the lazy store); remote object names are HMACs of the content hash; key only from PGV_ENCRYPTION_KEY_FILE / PGV_ENCRYPTION_KEY, never stored; key check value on the remote; local store unencrypted; `cryptography` as optional extra pgv[encryption] | Approved (Phase 4f) |
| 55 | A table without a primary key can be versioned by a chosen UNIQUE constraint over NOT NULL columns, recorded in the schema object. AMENDED by the user: if that constraint is later removed or changed, the user must be WARNED (every commit and status). pgv then keeps keying by the recorded columns only while the data is still unique and NOT NULL on them (checked at each commit) and refuses the commit otherwise (never guess) | Approved with amendment (Phase 4f) |
| 56 | Composite types, user-defined range types, SQL/PL/pgSQL aggregates as versioned schema objects, each after a round-trip and a merge test | Approved (Phase 4f) |
| 57 | Retention by rewriting history is deferred (gc already removes what no branch reaches) | Approved (Phase 4f) |
| 58 | Table exclusion and column masking | Recommendation was "only if needed now": NOT built in 4f; revisit when needed |
| 59 | Team server = hub: FastAPI app reusing pgv core; server metadata DB + object store + scratch PostgreSQL; jobs for long operations | Approved (Phase 5) |
| 60 | Local users (Argon2id), API tokens (hashed, shown once), browser sessions with CSRF protection; roles read/write/admin per repository; audit log without row values; plain HTTP refused off localhost | Approved (Phase 5) |
| 61 | Server object store encrypted at rest with the server's own key; client end-to-end encryption stays for folder/S3 remotes | Approved (Phase 5) |
| 62 | HTTPS remote transport; the server is the only writer of its store and metadata; branch protection enforced on push | Approved (Phase 5) |
| 63 | Versioned JSON REST API with OpenAPI; React + TypeScript + Vite + Mantine UI served by the same server | Approved (Phase 5) |
| 64 | Row values only with the `view_data` permission, enforced by the server; without it changed rows appear by record identity, not by key | Approved (Phase 5) |
| 65 | Merge requests with server-side previews and merges; branch protection; default 0 approvals; comments | Approved (Phase 5) |
| 66 | Per-conflict resolutions (ours / theirs / edit), validated in the scratch database, stored on the merge request, also usable from the CLI | Approved (Phase 5) |
| 67 | `--json` output + documented exit codes; GitHub Action tested locally | Approved (Phase 5) |
| 68 | Order 5a-5f, each with tests (API on real PostgreSQL, Vitest, Playwright Chromium) and a gate; overnight 2026-11-30 the user allowed continuing through gates, pushing feature branches only, and safest-choice decisions marked for confirmation | Approved (Phase 5) |
| 69 | PostgreSQL 18 (Pagila trial T2, T3): ignore the internal `pg_attver` column option (user options still refused); accept NOT NULL constraints (contype `n`) when the restore recreates them exactly (default name, validated, inheritable); refuse custom-named (incl. after a rename), NOT VALID and NO INHERIT ones with a clear message. Tests in test_pg18.py run on 16 and 18; their planted bugs run only against a PostgreSQL 18 server | Approved 2026-12-03 (custom names: refuse) |
| 70 | Pagila trial T6, T7: `tsvector` and `tsquery` are supported types (canonical text, exact round trip). Generated columns (STORED, and VIRTUAL on PostgreSQL 18+) are versioned by FORMULA and position, never by value: they are kept out of `Table.columns` (the data columns), stored in `Table.generated` (written only when present, so other schemas keep their bytes), recreated at their position, diffed and merged by name ignoring position. Refused: a primary/chosen key or a foreign key using a generated column; a VIRTUAL column on a server older than 18 (before anything is created). Limits: data diffs and the web UI do not show generated values; pgv relies on PostgreSQL's rule that the formula is immutable | Approved 2026-12-03 |
| 71 | Phase 6b, Pagila T4 (user's answers E1-E4): an extension is ONE schema item (name, version, schema, the extensions it requires, a SHA-256 of its member objects' identities); its own objects (pg_depend 'e') are never captured one by one. Column and domain types made by an extension only from a tested allowlist (vector, halfvec, sparsevec, citext, hstore, ltree, cube), each proven by an exact round trip; any other is refused by name. Restore creates the extension itself when it can (trusted, or a superuser), at the SAME version and schema, else refuses before creating anything and says what to ask a superuser to run; branch and merge databases are copied from template1 when only a superuser can create the extension and template1 has it. An extension in another schema is accepted as a requirement. Refused: configuration tables, extensions in pg_catalog. Limits: objects added with ALTER EXTENSION ADD are caught at restore (members fingerprint), not at commit; pgv never changes an extension's version | Approved 2026-12-04 (E1-E4 recommended) |
| 72 | Phase 6c, Pagila T5 (user's answers P1-P3): a declaratively partitioned table (RANGE, LIST, HASH, DEFAULT, sub-partitions) is ONE logical table: rows are read and loaded through the root, PostgreSQL routes them. Its partitions are schema items of that table: bound, sub-partition key, their own keys/indexes/CHECKs/foreign keys, the names of what they got from the parent (PostgreSQL 18 NOT NULL names, attached keys and indexes). Restore creates each partition as a table and ATTACHes it, then builds keys like pg_dump (root ONLY, each partition under its own name, ALTER INDEX ... ATTACH). A foreign key on EVERY leaf partition counts as the table's for merge renumbering; one on only some is refused. Refused: INHERITS, a partition in another schema, identity columns in partitioned tables, partition columns that differ from the root's, a parent foreign key copied under another name. A merged row that no partition accepts is a conflict. Limits: a key change that moves a row to another partition is a delete + insert for tracking (PostgreSQL fires no UPDATE trigger); truncating one partition makes tracking fall back to comparison | Approved 2026-12-04 (P1-P3 recommended) |
| 73 | Pagila trial T14 (user chose "support it", 2026-12-04): a table whose integer primary key is exactly one single-column foreign key to another table's integer key (a one-to-one table, e.g. film_embedding.film_id -> film) is merged with a FOLLOWING key: it gets no number of its own; its key is the final number of the record it points at, found like every other reference (so it follows a renumbered parent, also through chains). Two different records for the same parent are a key collision (resolvable ours/theirs); the very same row on both sides is kept once. Still refused: a key referencing its own table, a key column inside a larger foreign key. Replaces part of the Phase 3 refusal ("could be renumbered twice") | Approved 2026-12-04 |
