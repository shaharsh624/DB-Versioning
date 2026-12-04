"""Extensions (Phase 6b, decision 71; Pagila trial T4).

An extension is ONE schema item (name, version, schema, the extensions it needs, a fingerprint of the objects
it owns).  Its own objects are not captured: they come back with CREATE EXTENSION.  Columns may use the
extension types pgv has tested (this file is that test: every value must round-trip exactly).

Oracle, independent of pgv: full_state (every row's text, information_schema, pg_extension), real queries
(nearest-neighbour search, hstore/ltree/cube operators), and what the server itself reports.

Trusted extensions (citext, hstore, ltree, cube) are created by the ordinary test login on any server.
Untrusted ones (earthdistance everywhere, pgvector where installed) need the superuser test connection for
setup only; pgv itself always runs as the ordinary login."""
from __future__ import annotations

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import restore
from pgv.core.schema_diff import schema_diff
from pgv.core.verify import verify_commit
from pgv.core.worktrees import Workspace, database_name_for
from pgv.errors import UnsupportedSchemaError
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.postgres.connection import connect
from pgv.postgres.schema import capture_schema, encode_schema
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN, SUPERUSER_DSN
from tests.integration.oracle import full_state
from tests.integration.test_objects import answers
from tests.integration.test_snapshot_restore import publish, run, take

TRUSTED = r"""
CREATE EXTENSION citext; CREATE EXTENSION hstore; CREATE EXTENSION ltree; CREATE EXTENSION cube;
CREATE DOMAIN email AS citext CHECK (VALUE LIKE '%@%');
CREATE TABLE item (
  id int PRIMARY KEY, name citext NOT NULL UNIQUE, mail email, attrs hstore, path ltree, box cube,
  names citext[], tags hstore[], paths ltree[]);
CREATE INDEX item_path ON item USING gist (path);
CREATE INDEX item_box ON item USING gist (box);
CREATE INDEX item_attrs ON item USING gin (attrs);
CREATE FUNCTION colour(h hstore) RETURNS text LANGUAGE sql IMMUTABLE AS $$ SELECT h -> 'colour' $$;
CREATE VIEW red AS SELECT id, name FROM item WHERE colour(attrs) = 'red';
INSERT INTO item VALUES
 (1, 'Alpha', 'A@x.org', 'colour=>red, size=>"1 2", "a b"=>NULL', 'top.science.astronomy',
     '(1, 2.5), (3, 4.125)', '{Ab,aB}', '{"x=>1","y=>\"2\""}', '{top.a,top.b}'),
 (2, 'beta', NULL, '', 'top', '(0.1)', '{}', '{}', '{}'),
 (3, 'Gamma é', 'g@é.fr', $$"q\"uote"=>"back\\slash", "tab	key"=>"v"$$, 'a_b.c_d.E1', '(1e-300, -1e300),(2,3)',
     NULL, NULL, NULL),
 (4, 'delta', NULL, 'colour=>blue', NULL, '(0.30000000000000004)', '{""}', NULL, NULL),
 (5, 'EPS', NULL, NULL, NULL, '(-0, 1.7976931348623157e308)', NULL, NULL, NULL);
"""
QUERIES = [
    "SELECT id FROM item WHERE name = 'ALPHA'",                         # citext: compares without case
    "SELECT id FROM item WHERE path <@ 'top' ORDER BY id",
    "SELECT id, box::text FROM item WHERE box @> '(2, 3)'::cube ORDER BY id",
    "SELECT id, attrs -> 'size' FROM item WHERE attrs ? 'size'",
    "SELECT * FROM red",
]


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


def superuser_in(dsn: str, statement: str) -> None:
    if not SUPERUSER_DSN:
        pytest.skip("needs PGV_TEST_SUPERUSER_DSN (setup only)")
    with psycopg.connect(make_conninfo(SUPERUSER_DSN, dbname=conninfo_to_dict(dsn)["dbname"]),
                         autocommit=True) as c:
        c.execute(statement)


def available(name: str) -> bool:
    with psycopg.connect(ADMIN_DSN) as c:
        return c.execute("SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = %s)",
                         (name,)).fetchone()[0]


def test_trusted_extension_types_round_trip_exactly_and_the_extension_comes_back(create_database, store):
    src = create_database("pgv_ext")
    run(src, TRUSTED)
    r1 = take(src, store)
    s = r1.schema
    assert list(s.extensions) == ["citext", "cube", "hstore", "ltree"]
    assert {(e.version, e.schema) for e in s.extensions.values()} != set() and all(
        e.schema == "public" and len(e.members) == 64 for e in s.extensions.values())
    assert set(s.objects) == {"function:colour(hstore)", "view:red"}   # not the extensions' 100+ functions
    c1 = publish(store, r1)
    target = create_database("pgv_ext_t")
    with connect(target) as c:
        restore(store, c1, c)                     # creates the four extensions itself (they are trusted)
    assert full_state(target) == full_state(src)
    assert answers(target, QUERIES) == answers(src, QUERIES)
    assert verify_commit(store, c1).ok
    again = take(target, store, parent=r1.manifest)
    assert again.objects_written == 0 and again.manifest == r1.manifest


def test_a_schema_without_extensions_keeps_its_exact_bytes(create_database):
    src = create_database("pgv_ext_bytes")
    run(src, "CREATE TABLE t (id int PRIMARY KEY)")
    with connect(src) as c:
        assert b"extensions" not in encode_schema(capture_schema(c).schema)


def test_an_untested_extension_type_is_refused_by_name(create_database):
    src = create_database("pgv_ext_lquery")
    run(src, "CREATE EXTENSION ltree; CREATE TABLE t (id int PRIMARY KEY, q lquery, ok ltree)")
    with connect(src) as c, pytest.raises(UnsupportedSchemaError) as exc:
        capture_schema(c)
    assert exc.value.problems == [
        "column t.q: type lquery is not supported (it is a type of extension ltree; pgv only accepts extension "
        "types whose values it has tested to round-trip exactly: citext (citext), cube (cube), halfvec (vector), "
        "hstore (hstore), ltree (ltree), sparsevec (vector), vector (vector))"]


def test_an_extension_in_another_schema_is_a_requirement_and_comes_back_there(create_database, store):
    src = create_database("pgv_ext_other")
    run(src, "CREATE SCHEMA extensions; CREATE EXTENSION hstore SCHEMA extensions;"
             "CREATE TABLE t (id int PRIMARY KEY, h extensions.hstore DEFAULT extensions.hstore('a', 'b'));"
             "CREATE INDEX t_h ON t USING gin (h extensions.gin_hstore_ops);"
             "INSERT INTO t VALUES (1, 'x=>1'), (2, DEFAULT)")
    r1 = take(src, store)
    assert [(e.name, e.schema) for e in r1.schema.extensions.values()] == [("hstore", "extensions")]
    target = create_database("pgv_ext_other_t")
    with connect(target) as c:
        restore(store, publish(store, r1), c)
    assert full_state(target) == full_state(src)
    with connect(target) as c:
        assert c.execute("SELECT extnamespace::regnamespace::text FROM pg_extension WHERE extname = 'hstore'"
                         ).fetchone() == ("extensions",)
    # anything ELSE in that schema is still an outside dependency
    run(src, "CREATE TABLE extensions.other (id int PRIMARY KEY); "
             "CREATE TABLE u (id int PRIMARY KEY REFERENCES extensions.other)")
    with connect(src) as c, pytest.raises(UnsupportedSchemaError, match=r"references other in another schema"):
        capture_schema(c)


def test_restore_refuses_a_different_or_missing_version_before_creating_anything(create_database, store):
    src = create_database("pgv_ext_ver")
    run(src, "CREATE EXTENSION hstore; CREATE TABLE t (id int PRIMARY KEY, h hstore); INSERT INTO t VALUES (1, 'a=>1')")
    r1 = take(src, store)
    c1 = publish(store, r1)
    version = r1.schema.extensions["hstore"].version
    target = create_database("pgv_ext_ver_t")
    superuser_in(target, "CREATE EXTENSION hstore VERSION '1.4'")
    with connect(target) as c, pytest.raises(UnsupportedSchemaError) as exc:
        restore(store, c1, c)
    assert exc.value.problems == [f"extension hstore: the commit needs version {version}, this database has 1.4 "
                                  f"(pgv does not change an extension's version; use a database with {version}, "
                                  f"or update the source and commit again)"]
    with connect(target) as c:
        assert c.execute("SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace").fetchone() == (0,)
    from dataclasses import replace
    from pgv.postgres.ddl import require_server_features
    forged = replace(r1.schema, extensions={"hstore": replace(r1.schema.extensions["hstore"], version="9.9")})
    with connect(create_database("pgv_ext_ver_t2")) as c, pytest.raises(UnsupportedSchemaError) as exc:
        require_server_features(c, forged)
    assert exc.value.problems[0].startswith("extension hstore: version 9.9 is not installed on this server "
                                            "(its files offer 1.4, ")


def test_an_object_added_to_an_extension_is_never_lost_silently(create_database, store):
    src = create_database("pgv_ext_adopt")
    run(src, "CREATE EXTENSION hstore; CREATE TABLE t (id int PRIMARY KEY, h hstore);"
             "CREATE FUNCTION mine() RETURNS int LANGUAGE sql AS 'SELECT 1'")
    superuser_in(src, "ALTER EXTENSION hstore ADD FUNCTION mine()")    # PostgreSQL keeps no trace of who added it
    r1 = take(src, store)
    assert "function:mine()" not in r1.schema.objects                    # it is the extension's now
    target = create_database("pgv_ext_adopt_t")
    with connect(target) as c, pytest.raises(UnsupportedSchemaError, match=r"extension hstore: once created here it "
                                                                            r"does not own the same objects"):
        restore(store, publish(store, r1), c)
    with connect(target) as c:                                           # rolled back: nothing left
        assert c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'hstore'").fetchone() == (0,)


def test_an_untrusted_extension_and_what_it_requires(create_database, store):
    """earthdistance is not trusted (a superuser must create it) and requires cube (trusted)."""
    src = create_database("pgv_ext_earth")
    superuser_in(src, "CREATE EXTENSION earthdistance CASCADE")
    run(src, "CREATE TABLE place (id int PRIMARY KEY, at cube);"
             "INSERT INTO place VALUES (1, ll_to_earth(51.5, -0.12)), (2, ll_to_earth(48.85, 2.35));"
             "CREATE INDEX place_at ON place USING gist (at)")
    r1 = take(src, store)
    assert [(e.name, e.requires) for e in r1.schema.extensions.values()] == [("cube", ()), ("earthdistance", ("cube",))]
    c1 = publish(store, r1)
    target = create_database("pgv_ext_earth_t")
    with connect(target) as c, pytest.raises(UnsupportedSchemaError) as exc:
        restore(store, c1, c)
    db = conninfo_to_dict(target)["dbname"]
    v = r1.schema.extensions["earthdistance"].version
    assert exc.value.problems == [
        f"extension earthdistance {v}: only a superuser can create it (it is not a \"trusted\" extension). Ask one "
        f"to run, in database {db}: CREATE EXTENSION earthdistance VERSION '{v}' SCHEMA public; (or to install it "
        f"in template1, so that every new database pgv makes starts with it)"]
    with connect(target) as c:
        assert c.execute("SELECT count(*) FROM pg_extension WHERE extname <> 'plpgsql'").fetchone() == (0,)
    superuser_in(target, "CREATE EXTENSION earthdistance CASCADE")        # what the message asked for
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(src)
    q = ["SELECT round(earth_distance(a.at, b.at)) FROM place a, place b WHERE a.id = 1 AND b.id = 2"]
    assert answers(target, q) == answers(src, q) and answers(target, q)[0][0][0] > 300000


# -- pgvector (Pagila's film_embedding): only where it is installed -----------------------------------------

VECTORS = r"""
CREATE TABLE emb (id int PRIMARY KEY, v vector(3), h halfvec(3), s sparsevec(5), vs vector[]);
CREATE INDEX emb_hnsw ON emb USING hnsw (v vector_cosine_ops);
CREATE INDEX emb_ivf ON emb USING ivfflat (v vector_l2_ops) WITH (lists = 1);
INSERT INTO emb VALUES
 (1, '[1,2,3]', '[1,2,3]', '{1:1,3:2.5}/5', '{"[1,2,3]","[0,0,0]"}'),
 (2, '[0.1,0.2,0.30000001]', '[0.1,0.2,0.3]', '{}/5', '{}'),
 (3, '[1e-38,-3.4028235e38,0]', '[65504,-0.000061035156,1]', '{5:-1e-7}/5', NULL),
 (4, '[0.333333343,-0,1.17549435e-38]', '[0.33325195,6e-08,-2]', '{2:1e30,4:1}/5', NULL),
 (5, NULL, NULL, NULL, NULL);
"""


@pytest.fixture
def vector_db(create_database):
    if not available("vector"):
        pytest.skip("pgvector is not installed on this server (the PostgreSQL 18 trial container has it)")
    src = create_database("pgv_vec")
    superuser_in(src, "CREATE EXTENSION vector")
    run(src, VECTORS)
    return src


def test_pgvector_values_round_trip_exactly_and_searches_answer_the_same(vector_db, create_database, store):
    r1 = take(vector_db, store)
    e = r1.schema.extensions["vector"]
    assert (e.name, e.schema) == ("vector", "public")
    c1 = publish(store, r1)
    target = create_database("pgv_vec_t")
    with connect(target) as c, pytest.raises(UnsupportedSchemaError, match=r"only a superuser can create it"):
        restore(store, c1, c)                                  # the ordinary login cannot create it
    superuser_in(target, f"CREATE EXTENSION vector VERSION '{e.version}'")
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(vector_db)
    q = ["SELECT id FROM emb WHERE v IS NOT NULL ORDER BY v <=> '[1,1,1]', id",
         "SELECT id, v::text, h::text, s::text FROM emb ORDER BY id",
         "SELECT id FROM emb WHERE h IS NOT NULL ORDER BY h <-> '[1,2,2]'::halfvec, id"]
    assert answers(target, q) == answers(vector_db, q)
    again = take(target, store, parent=r1.manifest)
    assert again.objects_written == 0 and again.manifest == r1.manifest


@pytest.fixture
def vector_in_template1():
    """A superuser installs pgvector in template1 (the message's advice) and removes it afterwards."""
    with psycopg.connect(make_conninfo(SUPERUSER_DSN, dbname="template1"), autocommit=True) as c:
        had = c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'vector'").fetchone()[0]
        if not had:
            c.execute("CREATE EXTENSION vector")
    yield
    if not had:
        with psycopg.connect(make_conninfo(SUPERUSER_DSN, dbname="template1"), autocommit=True) as c:
            c.execute("DROP EXTENSION vector")


def test_branch_databases_come_from_template1_when_only_a_superuser_can_create_the_extension(
        vector_db, create_database, databases, tmp_path, request):
    repo = Repository.init(MetadataStore(create_database("pgv_vec_meta")), LocalObjectStore(tmp_path / "o"),
                           "vecws", vector_db)[0]
    ws = Workspace(repo, vector_db)
    ws.commit("main", "base", "t")
    with psycopg.connect(make_conninfo(SUPERUSER_DSN, dbname="template1")) as c:
        if c.execute("SELECT count(*) FROM pg_extension WHERE extname = 'vector'").fetchone()[0]:
            pytest.skip("template1 already has pgvector on this server")
    with pytest.raises(UnsupportedSchemaError) as exc:
        ws.checkout("feature", create=True, from_ref="main")
    assert "Ask a superuser to install it ONCE in template1" in str(exc.value)
    assert "feature" not in repo.meta.branches(repo.id)            # all or nothing: no branch, no database
    with psycopg.connect(ADMIN_DSN) as c:
        assert c.execute("SELECT count(*) FROM pg_database WHERE datname = %s",
                         (database_name_for("vecws", "feature"),)).fetchone() == (0,)
    request.getfixturevalue("vector_in_template1")
    databases.created.append(database_name_for("vecws", "feature"))
    w, made = ws.checkout("feature", create=True, from_ref="main")
    assert made and full_state(ws.dsn(w)) == full_state(vector_db)
    feature = ws.dsn(w)
    run(feature, "INSERT INTO emb VALUES (6, '[3,2,1]', NULL, NULL, NULL)")
    run(vector_db, "UPDATE emb SET v = '[9,9,9]' WHERE id = 1")
    ws.commit("feature", "f", "t")
    ws.commit("main", "m", "t")
    r = merge_into(ws, "main", "feature", author="t")               # the scratch database: from template1 too
    assert r.kind == "merge" and r.worktree_updated, r.note
    with connect(vector_db) as c:
        assert c.execute("SELECT id, v::text FROM emb WHERE id IN (1, 6) ORDER BY id").fetchall() == [
            (1, "[9,9,9]"), (6, "[3,2,1]")]


# -- diff and merge ----------------------------------------------------------------------------------------

@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_extm")
    run(source, "CREATE EXTENSION citext; CREATE TABLE person (id serial PRIMARY KEY, name citext NOT NULL);"
                "INSERT INTO person (name) SELECT 'p' || i FROM generate_series(1, 50) i")
    repo = Repository.init(MetadataStore(create_database("pgv_extm_meta")), LocalObjectStore(tmp_path / "o"),
                           "extm", source)[0]
    databases.created.append(database_name_for("extm", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'extm\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def test_extensions_added_on_two_branches_merge_and_diff_shows_them(ws, create_database):
    main, feature = ws.dsn(ws.worktree("main")), ws.dsn(ws.worktree("feature"))
    with connect(main) as c:
        before = capture_schema(c).schema
    run(main, "CREATE EXTENSION ltree; ALTER TABLE person ADD COLUMN team ltree; UPDATE person SET team = 'a.b' "
              "WHERE id < 5")
    run(feature, "CREATE EXTENSION hstore; ALTER TABLE person ADD COLUMN extra hstore;"
                 "UPDATE person SET extra = 'k=>v' WHERE id > 45; UPDATE person SET name = 'P1' WHERE id = 1")
    with connect(feature) as c:
        changes = [str(x) for x in schema_diff(before, capture_schema(c).schema)]
    assert "+ extension hstore" in changes and "+ column person.extra" in changes
    ws.commit("main", "m", "t")
    ws.commit("feature", "f", "t")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated, r.note         # main's database got hstore in place
    with connect(main) as c:
        assert [x for (x,) in c.execute("SELECT extname FROM pg_extension WHERE extname <> 'plpgsql' ORDER BY 1")] \
            == ["citext", "hstore", "ltree"]
        assert c.execute("SELECT count(*) FROM person WHERE extra ? 'k' AND name = 'p46'").fetchone() == (1,)
    target = create_database("pgv_extm_check")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(main)
    # back to the commit before: the extensions it did not have are dropped again (an in-place rebuild)
    ws.reset_to("main", before_commit(ws))
    with connect(main) as c:
        assert [x for (x,) in c.execute("SELECT extname FROM pg_extension WHERE extname <> 'plpgsql'")] == ["citext"]


def before_commit(ws) -> str:
    return [c for c, _ in ws.repo.log(ws.repo.head("main"))][-1]          # the first commit, "base"


def test_the_same_extension_at_two_versions_is_a_conflict(ws):
    main, feature = ws.dsn(ws.worktree("main")), ws.dsn(ws.worktree("feature"))
    superuser_in(main, "CREATE EXTENSION hstore VERSION '1.4'")
    run(feature, "CREATE EXTENSION hstore")
    ws.commit("main", "m", "t")
    ws.commit("feature", "f", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    text = "\n".join(str(c) for c in exc.value.conflicts)
    assert "extension hstore: changed differently on both sides (ours: version 1.4 in schema public" in text


def test_an_extension_the_commit_does_not_use_makes_the_target_not_empty(create_database, store):
    from pgv.errors import RestoreTargetNotEmptyError
    src = create_database("pgv_ext_extra")
    run(src, "CREATE EXTENSION citext; CREATE TABLE t (id int PRIMARY KEY, n citext)")
    c1 = publish(store, take(src, store))
    target = create_database("pgv_ext_extra_t")
    run(target, "CREATE EXTENSION citext")                       # the commit's own extension: fine
    with connect(target) as c:
        restore(store, c1, c)
    other = create_database("pgv_ext_extra_t2")
    run(other, "CREATE EXTENSION ltree")
    with connect(other) as c, pytest.raises(RestoreTargetNotEmptyError, match=r"1 extension\(s\)"):
        restore(store, c1, c)
