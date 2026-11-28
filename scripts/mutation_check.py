r"""Mutation check: plant one known bug at a time, run the test that is meant to
catch it, and expect that test to FAIL.  The file is always restored.

A test that still passes with the bug planted is not protecting anything.

    .venv\Scripts\python.exe scripts/mutation_check.py              # all mutants (several minutes)
    .venv\Scripts\python.exe scripts/mutation_check.py -k cli       # only mutants whose name or file matches
"""
import argparse
import subprocess
import sys
from pathlib import Path

_args = argparse.ArgumentParser()
_args.add_argument("root", nargs="?", default=str(Path(__file__).resolve().parent.parent))
_args.add_argument("-k", dest="only", default="", help="run only mutants whose name or file contains this text")
ARGS = _args.parse_args()
ROOT = Path(ARGS.root)
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")

MUTANTS = [
    ("no hash check on read", "pgv/storage/local.py",
     "if object_hash_of_framed(obj) != hash:", "if False:",
     "tests/unit/test_object_store.py::test_forged_but_well_formed_object_is_detected"),
    ("temp file not cleaned up", "pgv/storage/local.py",
     "                tmp.unlink()", "                pass",
     "tests/unit/test_object_store.py::test_failed_write_leaves_no_object_and_no_temp_file"),
    ("existing object trusted blindly", "pgv/storage/local.py",
     "                self.get(h, kind)\n", "",
     "tests/unit/test_object_store.py::test_put_repairs_a_damaged_existing_object"),
    ("kind not checked on read", "pgv/storage/local.py",
     "if actual_kind != kind.value:", "if False:",
     "tests/unit/test_object_store.py::test_wrong_kind_is_refused"),
    ("truncating bucket division", "pgv/core/chunks.py",
     "return key // width", "return int(key / width)",
     "tests/unit/test_chunks.py::test_bucket_of_uses_floor_division"),
    ("duplicate keys allowed", "pgv/core/chunks.py",
     "if prev is not None and k <= prev:", "if prev is not None and k < prev:",
     "tests/unit/test_chunks.py::test_encoder_refuses_malformed_chunks"),
    ("line count not checked", "pgv/core/chunks.py",
     "if newlines != n or not data.endswith(b\"\\n\"):", "if not data.endswith(b\"\\n\"):",
     "tests/unit/test_chunks.py::test_decoder_refuses_row_count_mismatch"),
    ("splitlines on any line break", "pgv/core/chunks.py",
     "return [p + b\"\\n\" for p in self.data.split(b\"\\n\")[:-1]]", "return self.data.splitlines(keepends=True)",
     "tests/unit/test_chunks.py::test_lines_split_only_on_newline"),
    ("gaps ignored in width", "pgv/core/chunks.py",
     "return max(1, rows_per_chunk * span // rows)", "return max(1, rows_per_chunk)",
     "tests/unit/test_chunks.py::test_width_widens_for_sparse_keys"),
    ("non-canonical bytes accepted", "pgv/core/canonical.py",
     "if canonical_json(value) != blob:", "if False:",
     "tests/unit/test_manifest.py::test_non_canonical_or_invalid_json_is_refused"),
    ("commit time not normalised to UTC", "pgv/core/manifest.py",
     "c.time.astimezone(timezone.utc).strftime", "c.time.strftime",
     "tests/unit/test_manifest.py::test_commit_round_trip_and_utc_normalisation"),
    ("chunk rows not summed", "pgv/core/manifest.py",
     "if sum(c.rows for c in self.chunks) != self.rows:", "if False:",
     "tests/unit/test_manifest.py::test_table_entry_validation"),
    # --- step B: schema capture and DDL ---
    ("search_path not pinned", "pgv/postgres/schema.py",
     "    pin_search_path(conn, schema)\n    problems", "    problems",
     "tests/integration/test_schema_capture.py::test_capture_does_not_depend_on_session_search_path"),
    ("quoted schema names compared unquoted", "pgv/postgres/schema.py",
     "NOT IN ('pg_catalog', quote_ident(%(schema)s))", "NOT IN ('pg_catalog', %(schema)s)",
     "tests/integration/test_schema_capture.py::test_non_public_schema_round_trip"),
    ("enum labels in alphabetical order", "pgv/postgres/schema.py",
     "ORDER BY e.enumsortorder", "ORDER BY e.enumlabel",
     "tests/integration/test_schema_capture.py::test_capture_contents"),
    # a dropped column has type 0, so the inner JOIN on pg_type also hides it: remove both guards
    ("dropped columns captured", "pgv/postgres/schema.py",
     ["AND NOT a.attisdropped ORDER BY a.attnum", "        JOIN pg_type t ON t.oid = a.atttypid\n        LEFT JOIN pg_type et"],
     ["ORDER BY a.attnum", "        LEFT JOIN pg_type t ON t.oid = a.atttypid\n        LEFT JOIN pg_type et"],
     "tests/integration/test_schema_capture.py::test_capture_contents"),
    ("constraint indexes created twice", "pgv/postgres/schema.py",
     "        if owned_by_constraint:\n            continue", "        pass",
     "tests/integration/test_schema_capture.py::test_capture_contents"),
    ("generated columns accepted", "pgv/postgres/schema.py",
     "        if generated:", "        if False:",
     "tests/integration/test_schema_capture.py::test_unsupported_objects_are_refused"),
    ("NOT VALID constraints accepted", "pgv/postgres/schema.py",
     "        if not validated:", "        if False:",
     "tests/integration/test_schema_capture.py::test_unsupported_objects_are_refused"),
    ("only the first problem reported", "pgv/postgres/schema.py",
     "    _check_other_objects(conn, ns, problems, warnings)\n",
     "    if problems: raise UnsupportedSchemaError(schema, problems)\n"
     "    _check_other_objects(conn, ns, problems, warnings)\n",
     "tests/integration/test_schema_capture.py::test_every_problem_is_reported_at_once"),
    ("CHECK constraints not restored", "pgv/postgres/ddl.py",
     '            if c.kind == "c":', "            if False:",
     "tests/integration/test_schema_capture.py::test_round_trip_through_ddl_is_exact"),
    ("identity options dropped", "pgv/postgres/ddl.py",
     ') + _sequence_options(seq, with_type=False) + sql.SQL(")")', ') + sql.SQL(")")',
     "tests/integration/test_schema_capture.py::test_round_trip_through_ddl_is_exact"),
    ("sequence ownership not restored", "pgv/postgres/ddl.py",
     "        if seq.owned_by and not seq.identity:", "        if False:",
     "tests/integration/test_schema_capture.py::test_round_trip_through_ddl_is_exact"),
    ("foreign keys added before keys", "pgv/postgres/ddl.py",
     ["    for t in tables:                                  # 1. primary keys, unique, exclusion",
      '            if c.kind == "f":\n                out.append(add(t.name, c.name, c.definition))\n    return out'],
     ["    for t in tables:\n"
      "        out.extend(add(t.name, c.name, c.definition) for c in t.constraints if c.kind == 'f')\n"
      "    for t in tables:",
      "            pass\n    return out"],
     "tests/integration/test_schema_capture.py::test_round_trip_through_ddl_is_exact"),
    # --- step C: snapshotter, restorer, verify ---
    ("capture not one consistent snapshot", "pgv/core/snapshotter.py",
     "    with consistent_read(conn):", "    with conn.transaction():",
     "tests/integration/test_snapshot_restore.py::test_capture_is_one_consistent_moment"),
    ("identities not carried over", "pgv/core/snapshotter.py",
     "            u = old_ids.get(k)", "            u = None",
     "tests/integration/test_snapshot_restore.py::test_one_row_change_rewrites_exactly_one_chunk_and_keeps_identities"),
    ("rows not read in key order", "pgv/core/snapshotter.py",
     '"COPY (SELECT {cols} FROM {t} ORDER BY {pk}) TO STDOUT"', '"COPY (SELECT {cols} FROM {t}) TO STDOUT"',
     "tests/integration/test_snapshot_restore.py::test_one_row_change_rewrites_exactly_one_chunk_and_keeps_identities"),
    ("width re-chosen every commit", "pgv/core/snapshotter.py",
     "    width = prev.width if same_table and prev.width else None",
     "    width = None",
     "tests/integration/test_snapshot_restore.py::test_empty_table_gets_its_width_when_rows_first_appear"),
    ("whole-bucket deletions not seen", "pgv/core/snapshotter.py",
     "        if b not in seen_buckets:", "        if False:",
     "tests/integration/test_snapshot_restore.py::test_deletes_including_a_whole_bucket"),
    ("no chunk size limit", "pgv/core/snapshotter.py",
     "                if size > max_chunk_bytes:", "                if False:",
     "tests/integration/test_snapshot_restore.py::test_chunk_size_limit_is_enforced"),
    ("restore over a non-empty target", "pgv/core/restorer.py",
     "            assert_empty(conn)\n", "",
     "tests/integration/test_snapshot_restore.py::test_restore_refuses_a_non_empty_target"),
    ("sequences not restored", "pgv/core/restorer.py",
     '                conn.execute("SELECT setval(', '                if False: conn.execute("SELECT setval(',
     "tests/integration/test_snapshot_restore.py::test_restore_reproduces_source_exactly"),
    ("chunk key range not checked on restore", "pgv/core/restorer.py",
     "            if chunk.keys[0] < lo or chunk.keys[-1] > hi:", "            if False:",
     "tests/integration/test_snapshot_restore.py::test_restore_checks_key_ranges_against_the_manifest"),
    ("fingerprint not checked while loading", "pgv/core/restorer.py",
     "    if digest.rows != entry.rows or digest.hexdigest() != entry.digest:\n        raise DataIntegrityError(f\"{qname}: stored",
     "    if False:\n        raise DataIntegrityError(f\"{qname}: stored",
     "tests/integration/test_snapshot_restore.py::test_restore_checks_the_fingerprint_before_loading_constraints"),
    ("verify ignores key block", "pgv/core/verify.py",
     "                if printed != key:", "                if False:",
     "tests/integration/test_snapshot_restore.py::test_verify_reports_key_block_that_disagrees_with_lines"),
    # --- step C: metadata database and commit protocol ---
    ("branch moved without compare-and-swap", "pgv/core/metadata.py",
     "\"WHERE repository_id = %s AND kind = 'branch' AND name = %s AND commit_id = %s\",\n"
     "                                (commit_id, repo, branch, expected))",
     "\"WHERE repository_id = %s AND kind = 'branch' AND name = %s\",\n"
     "                                (commit_id, repo, branch))",
     "tests/integration/test_repository.py::test_two_writers_racing_for_the_same_branch"),
    ("first commit overwrites a racing first commit", "pgv/core/metadata.py",
     "VALUES (%s, 'branch', %s, %s) ON CONFLICT DO NOTHING\", (repo, branch, commit_id))",
     "VALUES (%s, 'branch', %s, %s) ON CONFLICT (repository_id, kind, name) DO UPDATE SET commit_id = "
     "EXCLUDED.commit_id\", (repo, branch, commit_id))",
     "tests/integration/test_repository.py::test_two_writers_racing_for_the_same_branch"),
    # TRUNCATE commits must cascade to commit_parents (foreign key), whose trigger also refuses: remove both
    ("TRUNCATE of history allowed", "pgv/core/metadata.py",
     ["CREATE TRIGGER commits_no_truncate BEFORE TRUNCATE ON pgv_meta.commits\n"
      "    FOR EACH STATEMENT EXECUTE FUNCTION pgv_meta.refuse_change();",
      "CREATE TRIGGER commit_parents_no_truncate BEFORE TRUNCATE ON pgv_meta.commit_parents\n"
      "    FOR EACH STATEMENT EXECUTE FUNCTION pgv_meta.refuse_change();"], ["", ""],
     "tests/integration/test_repository.py::test_commit_history_is_append_only"),
    ("published although an object is missing", "pgv/core/repository.py",
     "        if missing:", "        if False:",
     "tests/integration/test_repository.py::test_commit_is_not_published_if_an_object_is_missing"),
    ("unchanged database committed anyway", "pgv/core/repository.py",
     "manifest_blob == encode_manifest(parent_manifest) and not allow_empty:",
     "manifest_blob == encode_manifest(parent_manifest) and False:",
     "tests/integration/test_repository.py::test_nothing_to_commit"),
    ("init creates the repository before checking", "pgv/core/repository.py",
     "            warnings = capture_schema(conn, schema).warnings     # raises UnsupportedSchemaError",
     "            warnings = []",
     "tests/integration/test_repository.py::test_init_refuses_unsupported_database_and_leaves_nothing_behind"),
    ("failed commit not journaled", "pgv/core/repository.py",
     "        except BaseException as exc:\n            self._finish(op, \"failed\", error=safe_error(exc))\n            raise\n"
     "        self._finish(op, \"done\", f\"branch=",
     "        except BaseException as exc:\n            raise\n        self._finish(op, \"done\", f\"branch=",
     "tests/integration/test_repository.py::test_failure_right_before_publish_moves_nothing"),
    ("journal records error messages", "pgv/core/repository.py",
     '    return f"{name} [{sqlstate}]" if sqlstate else name', '    return f"{name}: {exc}"',
     "tests/integration/test_repository.py::test_safe_error_never_includes_the_message"),
    # --- step D: acceptance tests judged by the independent oracle ---
    # Each mutant ALSO disables pgv's own post-restore check for the same thing, to prove the
    # acceptance tests catch the bug on their own, not only through pgv's self-verification.
    ("sequences not restored, self-check off", "pgv/core/restorer.py",
     ['                conn.execute("SELECT setval(', "    for qname, want in manifest.sequences.items():"],
     ['                if False: conn.execute("SELECT setval(', "    for qname, want in {}.items():"],
     "tests/integration/test_milestone1_acceptance.py::test_1_restore_equals_source_and_behaves_the_same"),
    ("indexes not restored, self-check off", "pgv/core/restorer.py",
     ["            for stmt in post_data(schema):\n                conn.execute(stmt)",
      "    if encode_schema(capture_schema(conn, schema.name).schema) != loaded.schema_blob:"],
     # index statements are plain sql.SQL (verbatim pg_get_indexdef text); all others are sql.Composed
     ["            for stmt in post_data(schema):\n                if not isinstance(stmt, sql.SQL): conn.execute(stmt)",
      "    if False:"],
     "tests/integration/test_milestone1_acceptance.py::test_1_restore_equals_source_and_behaves_the_same"),
    ("data not verified and a chunk skipped", "pgv/core/restorer.py",
     ["            copy.write(chunk.data)", "    if digest.rows != entry.rows or digest.hexdigest() != entry.digest:\n"
      "        raise DataIntegrityError(f\"{qname}: stored",
      "        if digest.rows != entry.rows or digest.hexdigest() != entry.digest:\n"
      "            raise DataIntegrityError(f\"{qname}: data read back"],
     # only from invoice: no foreign key points at it, so PostgreSQL's own re-check cannot notice
     ["            copy.write(chunk.data) if (ref.bucket % 7 or 'invoice' not in qname) else None",
      "    if False:\n        raise DataIntegrityError(f\"{qname}: stored",
      "        if False:\n            raise DataIntegrityError(f\"{qname}: data read back"],
     "tests/integration/test_milestone1_acceptance.py::test_3_every_historical_commit_restores_exactly_from_its_own_objects"),
    ("identities reassigned every commit", "pgv/core/snapshotter.py",
     "            u = old_ids.get(k)", "            u = None",
     "tests/integration/test_milestone1_acceptance.py::test_2_storage_is_shared_and_only_touched_chunks_are_written"),
    ("racing writers both win", "pgv/core/metadata.py",
     "\"WHERE repository_id = %s AND kind = 'branch' AND name = %s AND commit_id = %s\",\n"
     "                                (commit_id, repo, branch, expected))",
     "\"WHERE repository_id = %s AND kind = 'branch' AND name = %s\",\n"
     "                                (commit_id, repo, branch))",
     "tests/integration/test_milestone1_acceptance.py::test_4c_two_writers_really_racing"),
    # --- CLI and status ---
    ("status writes objects", "pgv/core/status.py",
     "        return PutResult(h, not self.inner.exists(h), 0)", "        return self.inner.put(kind, payload)",
     "tests/integration/test_cli.py::test_status_writes_nothing"),
    ("updated rows not counted", "pgv/core/snapshotter.py",
     "            elif old_lines[k] != line:", "            elif False:",
     "tests/integration/test_cli.py::test_full_workflow"),
    ("damaged data reported as a refusal", "pgv/cli/main.py",
     "    return EXIT_DAMAGED if isinstance(exc, _DAMAGED) else EXIT_REFUSED", "    return EXIT_REFUSED",
     "tests/integration/test_cli.py::test_damaged_objects_exit_with_code_2"),
    ("verify problems exit 0", "pgv/cli/main.py",
     "        raise typer.Exit(EXIT_DAMAGED)\n    _guard(run)", "        return\n    _guard(run)",
     "tests/integration/test_cli.py::test_damaged_objects_exit_with_code_2"),
    ("password-bearing DSN saved to config", "pgv/cli/config.py",
     '        return bool(conninfo_to_dict(dsn).get("password"))', "        return False",
     "tests/integration/test_cli.py::test_passwords_are_never_written_or_printed"),
    ("restore prints the raw DSN", "pgv/cli/main.py",
     "into {mask_dsn(target)}:", "into {target}:",
     "tests/integration/test_cli.py::test_passwords_are_never_written_or_printed"),
    # --- Phase 2 step A: diff ---
    ("diff reads unchanged chunks", "pgv/core/diff.py",
     ["    da = [c for c in ea.chunks if c.hash not in hb]", "    db = [c for c in eb.chunks if c.hash not in ha]"],
     ["    da = list(ea.chunks)", "    db = list(eb.chunks)"],
     "tests/integration/test_diff.py::test_data_diff_matches_rows_by_identity_and_reads_only_changed_chunks"),
    ("diff: shared keys not detected", "pgv/core/diff.py",
     "for r in td.added if r.key in removed_by_key]", "for r in td.added if False]",
     "tests/integration/test_diff.py::test_two_branches_creating_the_same_key_are_different_records"),
    ("diff: key changes shown as remove + add", "pgv/core/diff.py",
     "    for u in pending_a.keys() & pending_b.keys():", "    for u in set():",
     "tests/integration/test_diff.py::test_same_record_with_a_new_key_is_reported_as_key_changed"),
    ("diff: new-column-only rows reported as changed", "pgv/core/diff.py",
     "        if not cols and ka == kb:\n            return None", "        pass",
     "tests/integration/test_diff.py::test_added_column_is_a_schema_change_not_a_row_change"),
    ("diff: row limit not enforced", "pgv/core/diff.py",
     "            if budget[0] < 0:", "            if False:",
     "tests/integration/test_diff.py::test_row_limit_and_stat_mode"),
    ("diff: working database written to the repository", "pgv/core/diff.py",
     "            return PutResult(h, False, 0)\n        return self.temp.put(kind, payload)",
     "            return PutResult(h, False, 0)\n        return self.base.put(kind, payload)",
     "tests/integration/test_diff.py::test_diff_of_an_uncommitted_working_database_writes_nothing"),
    ("schema diff ignores changed definitions", "pgv/core/schema_diff.py",
     "        if detail:\n            out.append(SchemaChange(what, prefix + name, \"changed\", detail))", "        pass",
     "tests/integration/test_diff.py::test_schema_diff_reports_exactly_the_changes_made"),
    # --- Phase 2 step B: worktrees ---
    ("worktree commit uses branch head as parent (the lost update)", "pgv/core/repository.py",
     ["        if base is not HEAD and base != head:", "        head = head if base is HEAD else base"],
     ["        if False:", "        head = head"],
     "tests/integration/test_worktrees.py::test_a_stale_working_database_cannot_overwrite_newer_commits"),
    ("worktree base not moved on commit", "pgv/core/metadata.py",
     "            if worktree is not None:\n                cur = c.execute(\"UPDATE pgv_meta.worktrees",
     "            if False:\n                cur = c.execute(\"UPDATE pgv_meta.worktrees",
     "tests/integration/test_worktrees.py::test_init_registers_the_database_as_worktree_main"),
    ("worktree OID binding ignored", "pgv/core/worktrees.py",
     "        if (server, name, oid) != (w.server_id, w.database, w.database_oid):", "        if False:",
     "tests/integration/test_worktrees.py::test_a_recreated_database_is_not_mistaken_for_the_worktree"),
    ("worktree remove drops the user's own database", "pgv/core/worktrees.py",
     "        if reachable and w.created_by_pgv:", "        if reachable:",
     "tests/integration/test_worktrees.py::test_remove_protects_uncommitted_work_and_foreign_databases"),
    ("worktree remove ignores uncommitted work", "pgv/core/worktrees.py",
     "        if reachable and not force and not self.status(branch).clean:", "        if False:",
     "tests/integration/test_worktrees.py::test_remove_protects_uncommitted_work_and_foreign_databases"),
    ("worktree: branch delete loses unreachable commits", "pgv/core/worktrees.py",
     "            if head not in reachable:", "            if False:",
     "tests/integration/test_worktrees.py::test_branch_rules"),
    ("worktree: failed checkout leaves its database", "pgv/core/worktrees.py",
     "            self._drop(name)                          # never leave", "            pass  # never leave",
     "tests/integration/test_worktrees.py::test_failed_checkout_leaves_no_database_and_no_branch"),
    # --- Phase 2 step C: CLI ---
    ("cli2: checkout does not remember the branch", "pgv/cli/main.py",
     "        cfgmod.save(ctx.cfg)\n        made =", "        made =",
     "tests/integration/test_cli_phase2.py::test_branch_checkout_diff_show_workflow"),
    ("cli2: working diff ignores the base's identities", "pgv/cli/main.py",
     "            parent = load_commit(ctx.repo.store, w.base_commit).manifest if w.base_commit else None",
     "            parent = None",
     "tests/integration/test_cli_phase2.py::test_branch_checkout_diff_show_workflow"),
    ("cli2: no reminder about uncommitted work", "pgv/cli/main.py",
     "        if not no_check and leaving != target", "        if False and leaving != target",
     "tests/integration/test_cli_phase2.py::test_uncommitted_work_is_kept_and_protected"),
    ("cli2: Phase 1 folders not upgraded", "pgv/cli/main.py",
     "        if self.branch == \"main\" and not ws.worktrees():", "        if False:",
     "tests/integration/test_cli_phase2.py::test_phase1_folder_is_upgraded_on_first_use"),
    # --- Phase 2 step D: acceptance tests (independent SQL oracle) ---
    ("p2 acceptance: diff ignores all but the first columns", "pgv/core/diff.py",
     "        cols = tuple((c, va[c], vb[c]) for c in common if va[c] != vb[c])",
     "        cols = tuple((c, va[c], vb[c]) for c in common[:3] if va[c] != vb[c])",
     "tests/integration/test_phase2_acceptance.py::test_2_data_diff_equals_an_sql_oracle"),
    ("p2 acceptance: records matched by key instead of identity", "pgv/core/diff.py",
     "            out[u] = (k, line)", "            out[UUID(int=k + 1)] = (k, line)",
     "tests/integration/test_phase2_acceptance.py::test_3_two_branches_creating_staff_8_are_reported_as_different_records"),
    # Two guards stop it: the early base check AND publish's compare-and-swap on the worktree's base.
    # Removing only one is not a regression (the other still refuses), so this mutant removes both.
    ("p2 acceptance: lost update", "pgv/core/repository.py",
     ["        if base is not HEAD and base != head:", "        head = head if base is HEAD else base",
      "expected=head, worktree=worktree)"],
     ["        if False:", "        head = head", "expected=head)"],
     "tests/integration/test_phase2_acceptance.py::test_5_a_lost_update_is_impossible"),
    # --- Phase 3 step A: ancestry, reset, update ---
    ("p3a: every common ancestor counted as a merge base", "pgv/core/ancestry.py",
     "            dominated |= self.ancestors(c) - {c}", "            pass",
     "tests/unit/test_ancestry.py::test_linear_and_branching_history"),
    ("p3a: reload keeps foreign keys while loading", "pgv/core/reset.py",
     "                for table, c in fks:\n                    conn.execute(sql.SQL(\"ALTER TABLE {} DROP CONSTRAINT {}\")",
     "                for table, c in []:\n                    conn.execute(sql.SQL(\"ALTER TABLE {} DROP CONSTRAINT {}\")",
     "tests/integration/test_update.py::test_update_fast_forwards_by_reloading_and_keeps_grants"),
    ("p3a: rebuild drops dependants with CASCADE", "pgv/core/reset.py",
     "                    conn.execute(sql.SQL(\"DROP TABLE {}\")", "                    conn.execute(sql.SQL(\"DROP TABLE {} CASCADE\")",
     "tests/integration/test_update.py::test_rebuild_refuses_when_objects_outside_the_schema_depend_on_it"),
    ("p3a: update overwrites uncommitted work", "pgv/core/worktrees.py",
     "        if not self.repo.status(dsn, branch, base=w.base_commit).clean:", "        if False:",
     "tests/integration/test_update.py::test_update_refuses_uncommitted_work_and_diverged_history"),
    ("p3a: update ignores diverged history", "pgv/core/worktrees.py",
     "        if w.base_commit is None or not Ancestry(self.repo.store).is_ancestor(w.base_commit, head):",
     "        if w.base_commit is None:",
     "tests/integration/test_update.py::test_update_refuses_uncommitted_work_and_diverged_history"),
    ("p3a: interrupted update cannot be finished", "pgv/core/worktrees.py",
     "            if self.repo.status(dsn, branch, base=head).clean:", "            if False:",
     "tests/integration/test_update.py::test_interrupted_update_is_finished_by_running_it_again"),
    # --- Phase 3 step B: schema merge ---
    ("p3b: theirs-only schema changes dropped", "pgv/core/schema_merge.py",
     "    if ours == base:\n        return theirs, False", "    if ours == base:\n        return ours, False",
     "tests/unit/test_schema_merge.py::test_no_changes_and_one_sided_changes"),
    ("p3b: conflicting schema changes ignored", "pgv/core/schema_merge.py",
     "        if clash:\n            conflicts.append(SchemaConflict(what,", "        if False:\n            conflicts.append(SchemaConflict(what,",
     "tests/unit/test_schema_merge.py::test_conflicting_changes"),
    ("p3b: columns added by theirs lost", "pgv/core/schema_merge.py",
     "            [c.name for c in t.columns if c.name in cols and c.name not in {x.name for x in o.columns}]",
     "            []",
     "tests/unit/test_schema_merge.py::test_both_add_columns_to_the_same_table"),
    # --- Phase 3 step C: data merge ---
    ("p3c: foreign keys compared by integer, not identity", "pgv/merge/three_way.py",
     "        return isinstance(other, Ref) and (self.table, self.uuid) == (other.table, other.uuid) \\\n"
     "            and (self.uuid is not None or self.hint == other.hint)",
     "        return isinstance(other, Ref) and (self.table, self.hint) == (other.table, other.hint)",
     "tests/integration/test_three_way.py::test_foreign_keys_are_compared_by_identity"),
    ("p3c: blind replace of references", "pgv/merge/three_way.py",
     "                    fields[col] = str(k).encode()", "                    fields[col] = str(v.hint).encode()",
     "tests/integration/test_three_way.py::test_staff_8_scenario_and_a_second_merge"),
    ("p3c: colliding theirs keys kept", "pgv/merge/three_way.py",
     "            if used_by_ours or k in taken:", "            if k in taken:",
     "tests/integration/test_three_way.py::test_staff_8_scenario_and_a_second_merge"),
    ("p3c: shared sequence checked per table only", "pgv/merge/three_way.py",
     "            for q2 in tables:\n                other =", "            for q2 in [q]:\n                other =",
     "tests/integration/test_three_way.py::test_shared_sequence_hands_out_each_number_once"),
    ("p3c: no column-level merge", "pgv/merge/three_way.py",
     "    if clash:\n        return None, \"modify/modify\", tuple(sorted(clash))",
     "    if True:\n        return None, \"modify/modify\", tuple(sorted(clash))",
     "tests/integration/test_three_way.py::test_column_level_merge_and_conflicts"),
    ("p3c: delete/modify silently resolved", "pgv/merge/three_way.py",
     "    if o is None or t is None:\n        return None, \"delete/modify\", ()",
     "    if o is None or t is None:\n        return (o or t), None, ()",
     "tests/integration/test_three_way.py::test_column_level_merge_and_conflicts"),
    ("p3c: dangling references not reported", "pgv/merge/three_way.py",
     "            if dangling:", "            if False:",
     "tests/integration/test_three_way.py::test_dangling_reference_is_a_conflict"),
    ("p3c: sequences not merged with GREATEST", "pgv/merge/three_way.py",
     "        high = max(seq_high.get(n, 0), _high(o), _high(t))", "        high = _high(o)",
     "tests/integration/test_three_way.py::test_staff_8_scenario_and_a_second_merge"),
    # --- Phase 3 step D: scratch build and merge orchestration ---
    ("p3d: no readable constraint checks", "pgv/merge/scratch.py",
     "            conflicts = check_constraints(plan, conn)", "            conflicts = []",
     "tests/integration/test_merger.py::test_two_carols_are_a_readable_conflict"),
    ("p3d: CHECK violations not looked for", "pgv/merge/scratch.py",
     "                if rows:\n                    out.append(MergeConflict(\"check failed\"",
     "                if False:\n                    out.append(MergeConflict(\"check failed\"",
     "tests/integration/test_merger.py::test_a_check_broken_only_by_the_combination_of_both_sides"),
    ("p3d: worktree base moved before the database", "pgv/merge/merger.py",
     "        repo.meta.publish(repo.id, c.hash, commit, branch, expected=head)        # the branch only",
     "        repo.meta.publish(repo.id, c.hash, commit, branch, expected=head, worktree=branch)",
     "tests/integration/test_merger.py::test_a_failed_database_update_after_publishing_is_finished_by_update"),
    ("p3d: merge result captured with new identities", "pgv/merge/merger.py",
     "identity_hints=plan.new_records)", "identity_hints=None)",
     "tests/integration/test_merger.py::test_a_merge_publishes_a_two_parent_commit_and_updates_the_database"),
    ("p3d: scratch database left behind", "pgv/merge/merger.py",
     "    finally:\n        ws._drop(scratch)", "    finally:\n        pass",
     "tests/integration/test_merger.py::test_two_carols_are_a_readable_conflict"),
    ("p3d: merge over uncommitted work", "pgv/merge/merger.py",
     "    if not repo.status(dsn, branch, base=head).clean:", "    if False:",
     "tests/integration/test_merger.py::test_preconditions"),
    # --- Phase 3 step E: CLI and acceptance tests ---
    ("p3e: merge conflicts exit 0", "pgv/cli/main.py",
     "                typer.echo(f\"  - {c}\", err=True)\n            if any(",
     "                typer.echo(f\"  - {c}\", err=True)\n            return\n            if any(",
     "tests/integration/test_cli_merge.py::test_merge_conflicts_dry_run_and_prefer_on_the_command_line"),
    ("p3e acceptance: blind replace of references", "pgv/merge/three_way.py",
     "                    fields[col] = str(k).encode()", "                    fields[col] = str(v.hint).encode()",
     "tests/integration/test_phase3_acceptance.py::test_1_staff_8_scenario_through_the_command_line_two_rounds"),
    ("p3e acceptance: shared sequence per table only", "pgv/merge/three_way.py",
     "            for q2 in tables:\n                other =", "            for q2 in [q]:\n                other =",
     "tests/integration/test_phase3_acceptance.py::test_3_sequences_shared_standalone_gaps_and_identity"),
    ("p3e acceptance: criss-cross merged with an arbitrary base", "pgv/core/ancestry.py",
     "        if len(bases) > 1:", "        if False:",
     "tests/integration/test_phase3_acceptance.py::test_7_database_equals_the_merge_commit_fast_forward_update_and_criss_cross"),
    # --- Phase 4a: non-superuser ---
    ("p4a: drop database without the non-superuser fallback", "pgv/postgres/connection.py",
     "            except errors.InsufficientPrivilege:\n                pass",
     "            except errors.InsufficientPrivilege:\n                raise",
     "tests/integration/test_drop_database.py::test_drop_succeeds_once_another_roles_session_goes_away"),
]

if ARGS.only:
    MUTANTS = [m for m in MUTANTS if ARGS.only in m[0] or ARGS.only in m[1]]
    print(f"running {len(MUTANTS)} mutant(s) matching {ARGS.only!r}")

failed = 0
for name, rel, old, new, test in MUTANTS:
    path = ROOT / rel
    original = path.read_bytes()
    text = original.decode("utf-8")
    olds, news = ([old], [new]) if isinstance(old, str) else (old, new)   # a mutant may need several edits
    bad = [o for o in olds if text.count(o) != 1]
    if bad:
        print(f"SETUP ERROR  {name}: pattern found {text.count(bad[0])} times")
        failed += 1
        continue
    for o, n in zip(olds, news):
        text = text.replace(o, n)
    path.write_bytes(text.encode("utf-8"))
    try:
        r = subprocess.run([PY, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", test],
                           cwd=ROOT, capture_output=True, text=True)
    finally:
        path.write_bytes(original)
    caught = r.returncode == 1
    failed += not caught
    print(f"{'caught ' if caught else 'MISSED '}  {name}  (exit {r.returncode})")
print("all mutants caught" if not failed else f"{failed} mutant(s) NOT caught")
sys.exit(1 if failed else 0)
