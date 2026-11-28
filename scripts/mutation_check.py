r"""Mutation check: plant one known bug at a time, run the test that is meant to
catch it, and expect that test to FAIL.  The file is always restored.

A test that still passes with the bug planted is not protecting anything.

    .venv\Scripts\python.exe scripts/mutation_check.py
"""
import subprocess
import sys
from pathlib import Path

ROOT = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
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
]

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
