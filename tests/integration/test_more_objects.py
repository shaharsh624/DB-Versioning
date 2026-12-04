"""Composite types, user-defined range types and aggregates (Phase 4f, decision 56)."""
from __future__ import annotations

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import restore
from pgv.core.verify import verify_commit
from pgv.core.worktrees import Workspace, database_name_for
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_objects import answers
from tests.integration.test_snapshot_restore import publish, run, take

SCHEMA = r"""
CREATE TYPE mood AS ENUM ('sad', 'ok', 'happy');
CREATE TYPE address AS (street text, city text, zip varchar(10));
CREATE TYPE a_geo AS (home address, tags text[], m mood);    -- nested; sorts BEFORE the type it uses
CREATE TYPE floatrange AS RANGE (subtype = float8, subtype_diff = float8mi);
CREATE TYPE moodrange AS RANGE (subtype = mood);
CREATE FUNCTION add_len(s int, t text) RETURNS int LANGUAGE sql IMMUTABLE AS $$ SELECT s + length(t) $$;
CREATE FUNCTION fmt(s int) RETURNS text LANGUAGE plpgsql AS $$ BEGIN RETURN 'len=' || s; END $$;
CREATE AGGREGATE total_len(text) (SFUNC = add_len, STYPE = int, INITCOND = '0', FINALFUNC = fmt);
CREATE AGGREGATE my_sum(int) (SFUNC = int4pl, STYPE = int, COMBINEFUNC = int4pl, PARALLEL = SAFE);
CREATE DOMAIN posint AS int CHECK (VALUE >= 0);
CREATE FUNCTION add_pos(s posint, v int) RETURNS posint LANGUAGE sql AS $$ SELECT (s + abs(v))::posint $$;
CREATE AGGREGATE pos_sum(int) (SFUNC = add_pos, STYPE = posint, INITCOND = '0');   -- same phase as add_pos
CREATE FUNCTION city_of(a address) RETURNS text LANGUAGE sql AS $$ SELECT a.city $$;
CREATE TABLE person (id int PRIMARY KEY, addr address, g a_geo, span floatrange, moods moodrange,
                     spans floatrange[], addrs address[]);
CREATE TABLE place (a address PRIMARY KEY, n int);                                -- a composite key
INSERT INTO person SELECT i, ROW('Main St ' || i, 'City' || (i % 5), lpad(i::text, 5, '0'))::address,
  ROW(ROW('x', 'y "q"', NULL)::address, ARRAY['a', 'b,c'], 'ok')::a_geo,
  floatrange(i, i + 0.5), moodrange('sad', 'happy'), ARRAY[floatrange(1, 2), 'empty'],
  ARRAY[ROW('s', 'c', NULL)::address] FROM generate_series(1, 300) i;
INSERT INTO person VALUES (0, NULL, NULL, 'empty', NULL, '{}', '{}');
INSERT INTO place SELECT ROW('Road ' || i, 'C', NULL)::address, i FROM generate_series(1, 50) i;
CREATE VIEW stats AS SELECT total_len((addr).city) AS l, my_sum(id) AS s FROM person;
COMMENT ON TYPE address IS 'postal';
COMMENT ON AGGREGATE my_sum(int) IS 'sum';
"""

PROBES = [
    "SELECT * FROM stats",
    "SELECT pos_sum(id - 150) FROM person",
    "SELECT city_of(addr), ((g).home).street, (g).tags[2], span @> 1.25::float8 FROM person WHERE id = 1",
    "SELECT upper(moods), floatrange(1, 3) - floatrange(2, 4) FROM person WHERE id = 7",
    "SELECT n FROM place WHERE a = ROW('Road 7', 'C', NULL)::address",
    "SELECT obj_description('address'::regtype), obj_description('my_sum(int)'::regprocedure)",
    "SELECT aggfinalfn::regproc::text, agginitval, aggcombinefn::regproc::text FROM pg_aggregate "
    "WHERE aggfnoid IN ('total_len(text)'::regprocedure, 'my_sum(int)'::regprocedure) ORDER BY 1",
]


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


def test_types_and_aggregates_restore_and_behave_the_same(create_database, store):
    src = create_database("pgv_more")
    run(src, SCHEMA)
    r1 = take(src, store)
    kinds = sorted({(o.kind, o.phase) for o in r1.schema.objects.values()})
    assert ("type", "types") in kinds and ("aggregate", "before tables") in kinds
    assert r1.manifest.tables["public.place"].key_kind == "hash"
    c1 = publish(store, r1)
    target = create_database("pgv_more_t")
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(src)
    assert answers(target, PROBES) == answers(src, PROBES)
    assert verify_commit(store, c1).ok
    assert take(target, store, parent=r1.manifest).objects_written == 0


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_mo")
    run(source, SCHEMA)
    repo = Repository.init(MetadataStore(create_database("pgv_mo_meta")), LocalObjectStore(tmp_path / "o"),
                           "mo", source)[0]
    databases.created.append(database_name_for("mo", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'mo\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def test_disjoint_type_and_aggregate_changes_merge(ws, create_database):
    main, feature = ws.dsn(ws.worktree("main")), ws.dsn(ws.worktree("feature"))
    run(main, "DROP VIEW stats; DROP AGGREGATE my_sum(int);"
              "CREATE AGGREGATE my_sum(int) (SFUNC = int4pl, STYPE = int, INITCOND = '1000');"
              "CREATE VIEW stats AS SELECT total_len((addr).city) AS l, my_sum(id) AS s FROM person")
    run(feature, "CREATE TYPE intpair AS (x int, y int); ALTER TABLE place ADD COLUMN p intpair;"
                 "UPDATE place SET p = ROW(n, n * 2) WHERE n < 5")
    ws.commit("main", "aggregate", "t")
    ws.commit("feature", "type", "t")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated, r.note                 # the rebuild dropped and re-created
    with connect(main) as c:
        assert c.execute("SELECT s FROM stats").fetchone() == (sum(range(301)) + 1000,)
        assert c.execute("SELECT (p).y FROM place WHERE n = 3").fetchone() == (6,)
    target = create_database("pgv_mo_view")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(main)


def test_the_same_type_changed_differently_is_a_conflict(ws):
    main, feature = ws.dsn(ws.worktree("main")), ws.dsn(ws.worktree("feature"))
    run(main, "CREATE TYPE extra AS (a int)")
    run(feature, "CREATE TYPE extra AS (a text)")
    ws.commit("main", "a", "t")
    ws.commit("feature", "b", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert [(c.what, c.name) for c in exc.value.conflicts] == [("type", "extra")]


# Pagila trial T13: Pagila's rewards_report() RETURNS SETOF customer.  A function whose signature uses a
# table's or a view's row type can only be created after that relation, while other functions are created
# before the tables (a DEFAULT or CHECK may call them).
ROW_TYPE_FUNCTIONS = r"""
CREATE TABLE customer (id int PRIMARY KEY, name text NOT NULL, active bool NOT NULL DEFAULT true);
INSERT INTO customer SELECT i, 'c' || i, i % 3 <> 0 FROM generate_series(1, 30) i;
CREATE VIEW regular AS SELECT id, name FROM customer WHERE active;
CREATE FUNCTION rewards(min_id int) RETURNS SETOF customer LANGUAGE plpgsql AS $$
BEGIN RETURN QUERY SELECT * FROM customer WHERE id >= min_id ORDER BY id; END $$;
CREATE FUNCTION regulars() RETURNS SETOF regular LANGUAGE sql STABLE AS $$ SELECT * FROM regular ORDER BY id $$;
CREATE FUNCTION names(cs customer[]) RETURNS text LANGUAGE sql IMMUTABLE AS
  $$ SELECT string_agg(c.name, ',' ORDER BY c.id) FROM unnest(cs) c $$;
CREATE FUNCTION shout(c customer) RETURNS text LANGUAGE sql IMMUTABLE AS $$ SELECT upper(c.name) $$;
CREATE VIEW loud AS SELECT id, shout(c) FROM customer c;
"""
ROW_TYPE_QUERIES = [
    "SELECT * FROM rewards(28)",
    "SELECT count(*) FROM regulars()",
    "SELECT names(array_agg(c)) FROM customer c WHERE id < 4",
    "SELECT * FROM loud WHERE id = 7",
]


def test_functions_using_a_table_or_view_row_type_restore_after_the_relation(create_database, tmp_path):
    store = LocalObjectStore(tmp_path / "objects")
    src = create_database("pgv_rowtype")
    run(src, ROW_TYPE_FUNCTIONS)
    r1 = take(src, store)
    phases = {k: o.phase for k, o in r1.schema.objects.items() if o.kind == "function"}
    assert phases["function:rewards(integer)"] == phases["function:regulars()"] == "after tables"
    assert r1.schema.objects["function:regulars()"].depends == ("view:regular",)
    c1 = publish(store, r1)
    target = create_database("pgv_rowtype_t")
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(src)
    assert answers(target, ROW_TYPE_QUERIES) == answers(src, ROW_TYPE_QUERIES)
    assert verify_commit(store, c1).ok


def test_a_function_on_a_row_type_that_its_own_table_uses_is_refused(create_database):
    from pgv.errors import UnsupportedSchemaError
    from pgv.postgres.schema import capture_schema
    with connect(create_database("pgv_rowtype_no")) as c:
        c.execute("CREATE TABLE t (id int PRIMARY KEY, n int); CREATE FUNCTION ok(r t) RETURNS bool "
                  "LANGUAGE sql IMMUTABLE AS $$ SELECT r.n IS NULL OR r.n > 0 $$; "
                  "ALTER TABLE t ADD CONSTRAINT positive CHECK (ok(t))")
        c.commit()
        with pytest.raises(UnsupportedSchemaError) as exc:
            capture_schema(c)
    assert any("uses the row type of table:t and is itself used by a table" in p for p in exc.value.problems), \
        exc.value.problems
