"""Generated columns (Pagila trial T6, decision 70).

pgv saves a generated column's FORMULA and position, never its values; PostgreSQL recomputes them.
Oracle, independent of pgv: full_state reads every column with plain SQL (generated values included) and the
column list from information_schema (order, is_generated, generation_expression).  STORED columns are tested
on every server; VIRTUAL ones (PostgreSQL 18+) only where the server has them."""
from __future__ import annotations

from decimal import Decimal

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import restore
from pgv.core.schema_diff import schema_diff
from pgv.core.verify import verify_commit
from pgv.core.worktrees import Workspace, database_name_for
from pgv.errors import UnsupportedSchemaError
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.postgres.connection import connect
from pgv.postgres.ddl import require_server_features
from pgv.postgres.schema import GeneratedColumn, Schema, Table, Column, capture_schema
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import publish, run, take


def major(dsn: str) -> int:
    with connect(dsn) as c:
        return int(c.execute("SHOW server_version_num").fetchone()[0]) // 10000


def schema_sql(kind: str) -> str:
    # PostgreSQL 18 does not allow user-defined functions in VIRTUAL columns: those use Pagila's own formula
    hours = "hours(length)" if kind == "STORED" else "round(length / 60.0, 2)"
    return f"""
CREATE FUNCTION hours(m int) RETURNS numeric LANGUAGE sql IMMUTABLE AS $$ SELECT round(m / 60.0, 2) $$;
CREATE TABLE film (
  id serial PRIMARY KEY,
  title text NOT NULL,
  length_hours numeric GENERATED ALWAYS AS ({hours}) {kind},   -- BEFORE the column it uses
  length int,
  label text GENERATED ALWAYS AS (upper(title) || ' (' || coalesce(length, 0) || ' min)') {kind} NOT NULL,
  price numeric(5,2) NOT NULL DEFAULT 4.99,
  price_with_tax numeric GENERATED ALWAYS AS (price * 1.2) {kind});
INSERT INTO film (title, length, price) SELECT 'film ' || i, 40 + i % 150, 0.99 + i % 5 FROM generate_series(1, 400) i;
INSERT INTO film (title) VALUES ('no length');
"""


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


@pytest.fixture(params=["STORED", "VIRTUAL"])
def kind(request, create_database):
    if request.param == "VIRTUAL" and major(create_database("pgv_gen_probe")) < 18:
        pytest.skip("VIRTUAL generated columns exist only on PostgreSQL 18+")
    return request.param


def test_generated_columns_commit_restore_and_verify_formula_order_and_values(create_database, store, kind):
    src = create_database("pgv_gen")
    run(src, schema_sql(kind))
    r1 = take(src, store)
    entry, table = r1.manifest.tables["public.film"], r1.schema.tables["film"]
    assert entry.columns == ("id", "title", "length", "price")          # the values of generated ones: never saved
    assert [(g.name, g.position, g.kind) for g in table.generated] == [
        ("length_hours", 2, kind.lower()), ("label", 4, kind.lower()), ("price_with_tax", 6, kind.lower())]
    c1 = publish(store, r1)
    target = create_database("pgv_gen_t")
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(src)          # formula, position and every computed value
    assert verify_commit(store, c1).ok
    again = take(target, store, parent=r1.manifest)
    assert again.objects_written == 0 and again.manifest == r1.manifest
    run(src, "UPDATE film SET length = length + 60 WHERE id <= 10")      # a change to a column a formula uses
    r2 = take(src, store, parent=r1.manifest)
    assert r2.tables["public.film"].updated == 10                       # counted once, as a change to `length`


def test_a_schema_without_generated_columns_keeps_its_exact_bytes(create_database, store):
    from pgv.postgres.schema import encode_schema
    src = create_database("pgv_gen_bytes")
    run(src, "CREATE TABLE t (id int PRIMARY KEY, n int)")
    with connect(src) as c:
        blob = encode_schema(capture_schema(c).schema)
    assert b"generated" not in blob                       # old commits and new ones of the same schema: same hash


def test_keys_and_foreign_keys_on_generated_columns_are_refused(create_database):
    src = create_database("pgv_gen_keys")
    run(src, "CREATE TABLE a (n int, k int GENERATED ALWAYS AS (n * 2) STORED PRIMARY KEY)")
    with connect(src) as c, pytest.raises(UnsupportedSchemaError, match=r"its primary key uses generated column"):
        capture_schema(c)
    run(src, "DROP TABLE a; CREATE TABLE a (id int PRIMARY KEY, n int, k int GENERATED ALWAYS AS (n * 2) STORED"
             " UNIQUE); CREATE TABLE b (id int PRIMARY KEY, ak int REFERENCES a (k))")
    with connect(src) as c, pytest.raises(UnsupportedSchemaError) as exc:
        capture_schema(c)
    assert any("foreign key b_ak_fkey (on b) uses a generated column" in p for p in exc.value.problems)


def test_a_virtual_column_is_refused_before_anything_is_created_on_an_older_server(create_database):
    src = create_database("pgv_gen_old")
    schema = Schema("public", tables={"t": Table("t", (Column("id", "integer", True, None, None),), ("id",), (), (),
                                                 generated=(GeneratedColumn("v", "integer", "id * 2", "virtual", 1),))})
    with connect(src) as c:
        if major(src) >= 18:
            require_server_features(c, schema)            # fine here
        else:
            with pytest.raises(UnsupportedSchemaError, match=r"column t.v: a VIRTUAL generated column needs "
                                                             r"PostgreSQL 18 or later"):
                require_server_features(c, schema)


def test_schema_diff_reports_formula_changes_and_new_generated_columns(create_database):
    src = create_database("pgv_gen_diff")
    run(src, schema_sql("STORED"))
    with connect(src) as c:
        before = capture_schema(c).schema
    run(src, "ALTER TABLE film DROP COLUMN price_with_tax;"
             "ALTER TABLE film ADD COLUMN price_with_tax numeric GENERATED ALWAYS AS (price * 1.25) STORED;"
             "ALTER TABLE film ADD COLUMN short boolean GENERATED ALWAYS AS (length < 60) STORED")
    with connect(src) as c:
        after = capture_schema(c).schema
    changes = [str(x) for x in schema_diff(before, after)]
    assert "~ generated column film.price_with_tax: expression '(price * 1.2)' -> '(price * 1.25)'" in changes
    assert "+ generated column film.short" in changes


# -- merges ---------------------------------------------------------------------------------------------

@pytest.fixture
def ws(create_database, databases, tmp_path, kind):
    source = create_database("pgv_genm")
    run(source, schema_sql(kind))
    repo = Repository.init(MetadataStore(create_database("pgv_genm_meta")), LocalObjectStore(tmp_path / "o"),
                           "genm", source)[0]
    databases.created.append(database_name_for("genm", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'genm\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def test_data_and_generated_column_changes_on_two_branches_merge(ws, create_database, kind):
    main, feature = ws.dsn(ws.worktree("main")), ws.dsn(ws.worktree("feature"))
    # main: drops `title` (and with it `label`, which uses it) and changes data: price_with_tax moves 6 -> 4
    run(main, "ALTER TABLE film DROP COLUMN title CASCADE; UPDATE film SET length = 200 WHERE id = 1")
    # feature: drops only `label` (price_with_tax moves 6 -> 5: a DIFFERENT shift, which must not look like a
    # conflict), adds a generated column, and changes data the formulas use
    run(feature, f"ALTER TABLE film DROP COLUMN label;"
                 f"ALTER TABLE film ADD COLUMN long boolean GENERATED ALWAYS AS (length > 120) {kind};"
                 "UPDATE film SET price = 9.50 WHERE id = 2")
    ws.commit("main", "m", "t")
    ws.commit("feature", "f", "t")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated, r.note
    with connect(main) as c:
        names = [n for (n,) in c.execute("SELECT attname FROM pg_attribute WHERE attrelid = 'film'::regclass "
                                         "AND attnum > 0 AND NOT attisdropped ORDER BY attnum")]
        assert names == ["id", "length_hours", "length", "price", "price_with_tax", "long"]
        assert c.execute("SELECT length_hours, long FROM film WHERE id = 1").fetchone() == (Decimal("3.33"), True)
        assert c.execute("SELECT price_with_tax FROM film WHERE id = 2").fetchone()[0] == Decimal("11.4")
    target = create_database("pgv_genm_check")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(main)


def test_a_formula_changed_differently_on_both_branches_is_a_conflict(ws, kind):
    main, feature = ws.dsn(ws.worktree("main")), ws.dsn(ws.worktree("feature"))
    for dsn, factor in ((main, "1.25"), (feature, "1.10")):
        run(dsn, f"ALTER TABLE film DROP COLUMN price_with_tax;"
                 f"ALTER TABLE film ADD COLUMN price_with_tax numeric GENERATED ALWAYS AS (price * {factor}) {kind}")
    ws.commit("main", "m", "t")
    ws.commit("feature", "f", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    text = "\n".join(str(c) for c in exc.value.conflicts)
    assert "generated column film.price_with_tax" in text and "1.25" in text and "1.10" in text
