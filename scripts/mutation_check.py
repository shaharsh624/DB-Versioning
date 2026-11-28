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
    ("non-canonical bytes accepted", "pgv/core/manifest.py",
     "if canonical_json(value) != blob:", "if False:",
     "tests/unit/test_manifest.py::test_non_canonical_or_invalid_json_is_refused"),
    ("commit time not normalised to UTC", "pgv/core/manifest.py",
     "c.time.astimezone(timezone.utc).strftime", "c.time.strftime",
     "tests/unit/test_manifest.py::test_commit_round_trip_and_utc_normalisation"),
    ("chunk rows not summed", "pgv/core/manifest.py",
     "if sum(c.rows for c in self.chunks) != self.rows:", "if False:",
     "tests/unit/test_manifest.py::test_table_entry_validation"),
]

failed = 0
for name, rel, old, new, test in MUTANTS:
    path = ROOT / rel
    original = path.read_bytes()
    text = original.decode("utf-8")
    if text.count(old) != 1:
        print(f"SETUP ERROR  {name}: pattern found {text.count(old)} times")
        failed += 1
        continue
    path.write_bytes(text.replace(old, new).encode("utf-8"))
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
