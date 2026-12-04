# pgv for scripts and CI: `--json` and exit codes (decision 67)

Put `--json` before the command: `pgv --json status`. The command then prints **one JSON document on stdout**
and nothing else there (progress and notes go to stderr). Errors are JSON too. Keys are sorted; extra keys may
be added in later versions, existing ones keep their meaning.

## Exit codes

| code | meaning |
|---|---|
| 0 | done |
| 1 | refused or failed (a precondition, a configuration problem, nothing to commit, a permission...) |
| 2 | damaged stored data (a missing or altered object; `verify`, `restore`) |
| 3 | merge conflicts (`merge`, including `merge --dry-run`): nothing was published |

## Documents

**Any error** (exit 1 or 2): `{"error": "...", "error_type": "RepositoryError", "exit_code": 1}`. A refusal
(`error_type` `UnsupportedSchemaError`) also has `problems`: every problem one by one (the `error` text folds
problems with the same reason into one line).

**`status`**: `branch`, `database`, `base`, `head`, `behind` (the branch is ahead of this database), `clean`,
`schema_changed`, `tables_added`, `tables_removed`, `tables` (`{"public.t": {"inserted", "updated", "deleted"}}`),
`sequences_changed`, `warnings`.

**`log [REF]`**: a list, newest first, of `{"id", "parents", "author", "time", "message", "pg_major"}`.

**`commit`**: `commit`, `parent`, `branch`, `tables` (`{"public.t": {"rows", "inserted", "updated", "deleted",
"chunks", "chunks_written", "reused_unread"}}`), `objects_written`, `bytes_written`, `warnings`.

**`verify [REF]`**: `commit`, `ok`, `problems` (texts naming objects and tables, never row values),
`chunks_checked`, `rows_checked`. Exit 2 when not ok.

**`diff ...`**: `old`, `new`, `schema` (`[{"what", "name", "change", "detail"}]`), `tables`
(`{"public.t": {"counts": {"added", "removed", "changed", "key_changed"}, "added": [...], "removed": [...],
"changed": [...], "key_changed": [...]}}`; a row is `{"record", "key", "values"}`, a change `{"record",
"columns", "old_key", "new_key", "values": {"col": {"old", "new"}}}`), `tables_added`, `tables_removed`,
`sequences`, `view_data` (always true locally).

**`merge SOURCE [--dry-run]`**: `kind` (`merge`, `fast-forward`, `up to date`, `dry run`, or `conflicts` when the
merge stopped), `published`, `commit`, `base`, `conflicts` (`[{"kind", "table", "record", "columns",
"message"}]`; `record` is what `--resolutions` needs), `remaps` (`[{"table", "theirs_key", "new_key"}]`),
`worktree_updated`, `note`. Exit 3 when there are conflicts.

**`push [BRANCH]`**: `branch`, `remote`, `commit`, `commits`, `objects`, `bytes`, `skipped_chunks`, `notes`.

**`fetch [REMOTE]`**: `remote`, `commits`, `objects`, `bytes`, `skipped_chunks`, `notes`, `refs`
(`{"origin/main": "<commit>"}`).
