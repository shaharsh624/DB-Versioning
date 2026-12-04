"""A primary key that IS a foreign key (decision 73, Pagila trial T14).

Pagila's film_embedding uses film_id both as its key and as its reference to film: a one-to-one "more
columns for this film" table.  When both branches add a film, both get the same new number; the merge
renumbers one of them, and that film's embedding must follow it.  The key of such a table is never
renumbered on its own: it is whatever its reference resolves to.

Oracle, independent of pgv: every row carries the title of the film it belongs to, so SQL joins prove that
each embedding, extra and critique still belongs to the right film, whatever the numbers became."""
from __future__ import annotations

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.merge.three_way import MergeRefusedError, Resolution, foreign_keys
from pgv.postgres.connection import connect
from pgv.postgres.schema import capture_schema
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import run

# film_extra follows film_embedding, which follows film (a chain); critique refers to an embedding by its key
SCHEMA = """
CREATE TABLE film (film_id serial PRIMARY KEY, title text NOT NULL UNIQUE);
CREATE TABLE film_embedding (film_id int PRIMARY KEY REFERENCES film ON DELETE CASCADE, about text NOT NULL);
CREATE TABLE film_extra (film_id int PRIMARY KEY REFERENCES film_embedding ON DELETE CASCADE, note text NOT NULL);
CREATE TABLE critique (id serial PRIMARY KEY, film_id int NOT NULL REFERENCES film_embedding ON DELETE CASCADE,
                     about text NOT NULL);
INSERT INTO film (title) SELECT 'f' || i FROM generate_series(1, 20) i;
INSERT INTO film_embedding SELECT film_id, 'emb ' || title FROM film;
INSERT INTO film_extra SELECT film_id, 'extra ' || title FROM film WHERE film_id % 2 = 0;
INSERT INTO critique (film_id, about) SELECT film_id, 'critique ' || title FROM film WHERE film_id <= 10;
"""

# each row says which film it belongs to: count the rows whose film is NOT the one their text names
WRONG = """
SELECT (SELECT count(*) FROM film_embedding e JOIN film f USING (film_id) WHERE e.about <> 'emb ' || f.title)
     + (SELECT count(*) FROM film_extra x JOIN film f USING (film_id) WHERE x.note <> 'extra ' || f.title)
     + (SELECT count(*) FROM critique r JOIN film f USING (film_id) WHERE r.about <> 'critique ' || f.title)
"""


def add_film(title: str) -> str:
    return (f"WITH f AS (INSERT INTO film (title) VALUES ('{title}') RETURNING film_id, title),"
            f" e AS (INSERT INTO film_embedding SELECT film_id, 'emb ' || title FROM f RETURNING film_id),"
            f" x AS (INSERT INTO film_extra SELECT film_id, 'extra ' || title FROM f RETURNING film_id)"
            f" INSERT INTO critique (film_id, about) SELECT film_id, 'critique ' || title FROM f")


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_sk")
    run(source, SCHEMA)
    repo = Repository.init(MetadataStore(create_database("pgv_sk_meta")), LocalObjectStore(tmp_path / "o"),
                           "sk", source)[0]
    databases.created.append(database_name_for("sk", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'sk\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def db(ws, branch):
    return ws.dsn(ws.worktree(branch))


def one(dsn, q):
    with connect(dsn) as c:
        return c.execute(q).fetchone()


def test_a_key_that_is_a_reference_follows_its_renumbered_record(ws, create_database):
    main, feature = db(ws, "main"), db(ws, "feature")
    run(main, add_film("Alice film") + "; UPDATE film_embedding SET about = 'emb f3' WHERE film_id = 3")
    run(feature, add_film("Bob film") + "; " + add_film("Carol film")
        + "; UPDATE film_extra SET note = 'extra f4' WHERE film_id = 4")
    assert one(main, "SELECT film_id FROM film WHERE title = 'Alice film'") == (21,)
    assert one(feature, "SELECT film_id FROM film WHERE title = 'Bob film'") == (21,)       # the same number
    ws.commit("main", "alice", "t")
    ws.commit("feature", "bob and carol", "t")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated, r.note
    # Bob's 21 collides with Alice's 21 and becomes 23; Carol's 22 is free and stays.  The embedding and
    # extra have no renumbering of their own (they follow film); critiques have their own sequence.
    remaps = {(x.table, x.theirs_key, x.new_key) for x in r.remaps}
    assert {m for m in remaps if m[0] != "public.critique"} == {("public.film", 21, 23)}
    assert one(main, WRONG) == (0,)
    assert one(main, "SELECT count(*), count(DISTINCT film_id) FROM film_embedding") == (23, 23)
    assert one(main, "SELECT array_agg(film_id ORDER BY film_id) FROM film_extra WHERE film_id > 20") == ([21, 22, 23],)
    assert one(main, "SELECT f.title FROM film_extra x JOIN film f USING (film_id) WHERE x.film_id = 23") \
        == ("Bob film",)
    target = create_database("pgv_sk_view")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(main)


def test_two_branches_adding_a_row_for_the_same_record_is_a_key_collision(ws):
    main, feature = db(ws, "main"), db(ws, "feature")
    # films 3 and 5 have no extra yet; both branches add one for each
    run(main, "INSERT INTO film_extra VALUES (3, 'extra f3'), (5, 'extra f5')")
    run(feature, "INSERT INTO film_extra VALUES (3, 'extra f3'), (5, 'extra f5 (feature)')")
    ws.commit("main", "m", "t")
    ws.commit("feature", "f", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    # film 3: both made the very same row, kept once; film 5: two different rows want one key
    [c] = exc.value.conflicts
    assert (c.kind, c.table) == ("key collision", "public.film_extra")
    assert "for the same public.film_embedding record" in c.detail
    r = merge_into(ws, "main", "feature", author="t", resolutions={(c.table, str(c.record)): Resolution("theirs")})
    assert r.kind == "merge", r.note
    assert one(main, "SELECT note FROM film_extra WHERE film_id = 5") == ("extra f5 (feature)",)
    assert one(main, "SELECT count(*) FROM film_extra WHERE film_id IN (3, 5)") == (2,)


def test_a_deleted_record_and_an_edit_of_what_follows_it_is_a_conflict(ws):
    main, feature = db(ws, "main"), db(ws, "feature")
    run(main, "DELETE FROM film WHERE film_id = 15")                       # cascades to its embedding
    run(feature, "UPDATE film_embedding SET about = 'emb f15 (better)' WHERE film_id = 15")
    ws.commit("main", "m", "t")
    ws.commit("feature", "f", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert ("delete/modify", "public.film_embedding") in {(c.kind, c.table) for c in exc.value.conflicts}


@pytest.mark.parametrize("ddl", [
    "CREATE TABLE node (id int PRIMARY KEY REFERENCES node)",                            # its own table
    "CREATE TABLE two (a int, b int, PRIMARY KEY (a, b));"                               # part of a larger one
    "CREATE TABLE pair (a int PRIMARY KEY, b int, FOREIGN KEY (a, b) REFERENCES two)",
])
def test_other_keys_that_are_references_are_still_refused(create_database, ddl):
    with connect(create_database("pgv_sk_no")) as c:
        c.execute(ddl)
        c.commit()
        schema = capture_schema(c).schema
    with pytest.raises(MergeRefusedError) as exc:
        foreign_keys(schema)
    assert "supported only when the whole key is one reference to another table's integer key" in str(exc.value)
