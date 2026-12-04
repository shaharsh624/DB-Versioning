"""Full-text search types tsvector and tsquery (Pagila trial T7, decision 70): every value round-trips
exactly, they work as keys, and a Pagila-style table (a tsvector kept up to date by PostgreSQL's built-in
trigger, a GIN index) commits, restores, merges and still answers searches the same way.

Oracle: full_state (PostgreSQL's own text of every value, read independently of pgv) and real searches."""
from __future__ import annotations

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import restore
from pgv.core.verify import verify_commit
from pgv.core.worktrees import Workspace, database_name_for
from pgv.merge.merger import merge_into
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_objects import answers
from tests.integration.test_snapshot_restore import publish, run, take

VALUES = r"""
CREATE TYPE tvrange AS RANGE (subtype = tsvector);       -- a range OF tsvector is accepted too
CREATE TABLE v (id int PRIMARY KEY, tv tsvector, q tsquery, tvs tsvector[], qs tsquery[], tr tvrange);
INSERT INTO v VALUES
 (1, 'the quick brown fox fox', 'fox & !dog', '{"a b","c"}', '{"a & b","c | d"}', '[a, "b:1A c")'),
 (2, 'a:1A fat:2B,4C cat:5D rat', 'fat:ab & (cat | rat) <-> mouse:*', '{}', '{}', '(,"z")'),
 (3, $$'it''s' 'back\\slash' 'tab	here' "dq" 'naïve' 'éé':3$$, $$'it''s' & 'naïve':*$$, NULL, NULL, NULL),
 (4, '', '', '{""}', NULL, 'empty'),
 (5, NULL, NULL, NULL, NULL, '["c","a b")'),        -- tsvector order is not text order: 'c' < 'a b'
 (6, to_tsvector('english', 'The Rentals were Rented by renters, twice: rent!'),
     websearch_to_tsquery('english', '"rented twice" or -late'), NULL, NULL, NULL);
"""

PAGILA_LIKE = r"""
CREATE TABLE film (id serial PRIMARY KEY, title text NOT NULL, description text, fulltext tsvector NOT NULL);
CREATE TRIGGER film_fulltext_trigger BEFORE INSERT OR UPDATE ON film FOR EACH ROW
  EXECUTE FUNCTION tsvector_update_trigger('fulltext', 'pg_catalog.english', 'title', 'description');
CREATE INDEX film_fulltext_idx ON film USING gist (fulltext);
CREATE INDEX film_fulltext_gin ON film USING gin (fulltext);
INSERT INTO film (title, description)
  SELECT 'Film ' || i, CASE i % 3 WHEN 0 THEN 'A drama about a dog' WHEN 1 THEN 'A comedy with a cat'
                                  ELSE 'Rentals and robots' END FROM generate_series(1, 300) i;
"""
SEARCHES = [
    "SELECT count(*) FROM film WHERE fulltext @@ to_tsquery('english', 'dog')",
    "SELECT count(*) FROM film WHERE fulltext @@ to_tsquery('english', 'cat | robot')",
    "SELECT title, fulltext::text FROM film WHERE id = 7",
]


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


def test_tsvector_and_tsquery_values_round_trip_exactly(create_database, store):
    src = create_database("pgv_fts")
    run(src, VALUES)
    r1 = take(src, store)
    c1 = publish(store, r1)
    target = create_database("pgv_fts_t")
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(src)
    assert verify_commit(store, c1).ok
    again = take(target, store, parent=r1.manifest)
    assert again.objects_written == 0 and again.manifest == r1.manifest
    with connect(target) as c:                                    # real values, not text
        assert c.execute("SELECT tv @@ q, length(tv) FROM v WHERE id = 1").fetchone() == (True, 4)   # a literal is not parsed: 4 words
        assert c.execute("SELECT tv @@ 'cat & fat'::tsquery FROM v WHERE id = 2").fetchone() == (True,)


def test_tsvector_as_a_primary_key(create_database, store):
    src = create_database("pgv_fts_key")
    run(src, "CREATE TABLE k (id tsvector PRIMARY KEY, n int);"
             "INSERT INTO k VALUES ('a b', 1), ('b a c', 2), ('', 3), ('x:1A', 4)")
    r1 = take(src, store)
    assert r1.manifest.tables["public.k"].key_kind == "hash" and r1.manifest.tables["public.k"].rows == 4
    target = create_database("pgv_fts_key_t")
    with connect(target) as c:
        restore(store, publish(store, r1), c)
    assert full_state(target) == full_state(src)


def test_a_pagila_style_search_column_commits_restores_and_searches_the_same(create_database, store):
    src = create_database("pgv_fts_film")
    run(src, PAGILA_LIKE)
    r1 = take(src, store)
    target = create_database("pgv_fts_film_t")
    with connect(target) as c:
        restore(store, publish(store, r1), c)
    assert full_state(target) == full_state(src)
    assert answers(target, SEARCHES) == answers(src, SEARCHES)
    run(target, "UPDATE film SET description = 'A dog and a cat' WHERE id = 7")      # the trigger still works
    assert answers(target, SEARCHES[2:]) == [[("Film 7", "'7':2 'cat':7 'dog':4 'film':1")]]


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_ftsm")
    run(source, PAGILA_LIKE)
    repo = Repository.init(MetadataStore(create_database("pgv_ftsm_meta")), LocalObjectStore(tmp_path / "o"),
                           "ftsm", source)[0]
    databases.created.append(database_name_for("ftsm", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'ftsm\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def test_search_columns_merge_like_any_other_value(ws, create_database):
    main, feature = ws.dsn(ws.worktree("main")), ws.dsn(ws.worktree("feature"))
    run(main, "UPDATE film SET description = 'Robots everywhere' WHERE id = 3")
    run(feature, "UPDATE film SET title = 'Dogma' WHERE id = 4; INSERT INTO film (title) VALUES ('New cat film')")
    ws.commit("main", "m", "t")
    ws.commit("feature", "f", "t")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated, r.note
    with connect(main) as c:
        got = dict(c.execute("SELECT id, fulltext::text FROM film WHERE id IN (3, 4)").fetchall())
        assert got == {3: "'3':2 'everywher':4 'film':1 'robot':3", 4: "'cat':6 'comedi':3 'dogma':1"}
        assert c.execute("SELECT count(*) FROM film WHERE fulltext @@ 'new & cat'::tsquery").fetchone() == (1,)
    target = create_database("pgv_ftsm_check")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(main)
