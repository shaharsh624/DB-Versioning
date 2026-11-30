"""Resolving merge conflicts one by one (Phase 5e, decision 66), through `pgv merge`'s own path.
Every outcome is checked with plain SQL on the merged working database (independent of pgv)."""
from __future__ import annotations

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.merge.three_way import Resolution, ResolutionError
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.test_snapshot_restore import run

SCHEMA = """
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, city text, age int CHECK (age >= 0));
CREATE TABLE alloc (id serial PRIMARY KEY, staff_id int NOT NULL REFERENCES staff, hours int);
CREATE TABLE country (code text PRIMARY KEY, name text NOT NULL);
INSERT INTO staff (name, age) SELECT 's' || i, 30 FROM generate_series(1, 20) i;
INSERT INTO alloc (staff_id, hours) SELECT 1 + i % 20, i FROM generate_series(1, 40) i;
INSERT INTO country VALUES ('IN', 'India');
"""


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_res")
    run(source, SCHEMA)
    repo = Repository.init(MetadataStore(create_database("pgv_res_meta")), LocalObjectStore(tmp_path / "o"),
                           "res", source)[0]
    databases.created.append(database_name_for("res", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        for (name,) in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'res\\_merge\\_%'").fetchall():
            w._drop(name)


def db(ws, b):
    return ws.dsn(ws.worktree(b))


def both(ws, main_sql, feature_sql):
    run(db(ws, "main"), main_sql)
    run(db(ws, "feature"), feature_sql)
    head = ws.commit("main", "ours", "t").commit
    ws.commit("feature", "theirs", "t")
    return head


def conflicts(ws):
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    return exc.value.conflicts


def resolve(ws, **by_kind):
    """{kind: Resolution} -> resolutions for every current conflict of that kind."""
    return {(c.table, str(c.record)): by_kind[c.kind] for c in conflicts(ws)}


def one(ws, q):
    with connect(db(ws, "main")) as c:
        return c.execute(q).fetchone()


@pytest.mark.parametrize("choice, expected", [("ours", "Oslo"), ("theirs", "Pune")])
def test_modify_modify_ours_or_theirs(ws, choice, expected):
    both(ws, "UPDATE staff SET city = 'Oslo', name = 'kept' WHERE id = 3", "UPDATE staff SET city = 'Pune' WHERE id = 3")
    r = merge_into(ws, "main", "feature", author="t", resolutions=resolve(ws, **{"modify/modify": Resolution(choice)}))
    assert r.kind == "merge" and one(ws, "SELECT city, name FROM staff WHERE id = 3") == (expected, "kept")


def test_an_edited_value_is_exactly_what_was_typed(ws):
    both(ws, "UPDATE staff SET city = 'Oslo' WHERE id = 3", "UPDATE staff SET city = 'Pune' WHERE id = 3")
    typed = "O'Brien\tStreet\\1\nline 2"
    merge_into(ws, "main", "feature", author="t",
               resolutions=resolve(ws, **{"modify/modify": Resolution("edit", {"city": typed})}))
    assert one(ws, "SELECT city FROM staff WHERE id = 3") == (typed,)


def test_edited_values_are_checked_by_postgresql_before_anything_is_published(ws):
    head = both(ws, "UPDATE staff SET age = 40 WHERE id = 3", "UPDATE staff SET age = 50 WHERE id = 3")
    for value, kind in (("not a number", "invalid value"), ("-5", "check failed")):
        res = resolve(ws, **{"modify/modify": Resolution("edit", {"age": value})})
        with pytest.raises(MergeConflictsError) as exc:
            merge_into(ws, "main", "feature", author="t", resolutions=res)
        assert [c.kind for c in exc.value.conflicts] == [kind]
        assert ws.repo.head("main") == head                                   # nothing published
    res = resolve(ws, **{"modify/modify": Resolution("edit", {"age": None})})
    merge_into(ws, "main", "feature", author="t", resolutions=res)
    assert one(ws, "SELECT age FROM staff WHERE id = 3") == (None,)


def test_delete_modify_and_key_collisions(ws):
    both(ws, "DELETE FROM alloc WHERE staff_id = 4; DELETE FROM staff WHERE id = 4;"
             "INSERT INTO country VALUES ('FR', 'France (ours)')",
         "UPDATE staff SET city = 'kept by theirs' WHERE id = 4; INSERT INTO country VALUES ('FR', 'France (theirs)')")
    res = resolve(ws, **{"delete/modify": Resolution("theirs"), "key collision": Resolution("theirs")})
    merge_into(ws, "main", "feature", author="t", resolutions=res)
    assert one(ws, "SELECT city FROM staff WHERE id = 4") == ("kept by theirs",)
    assert one(ws, "SELECT name FROM country WHERE code = 'FR'") == ("France (theirs)",)


@pytest.mark.parametrize("choice", ["drop", "restore"])
def test_a_dangling_reference_is_dropped_or_its_target_restored(ws, choice):
    both(ws, "DELETE FROM alloc WHERE staff_id = 5; DELETE FROM staff WHERE id = 5",
         "INSERT INTO alloc (staff_id, hours) VALUES (5, 999)")
    merge_into(ws, "main", "feature", author="t",
               resolutions=resolve(ws, **{"dangling reference": Resolution(choice)}))
    assert one(ws, "SELECT count(*) FROM alloc WHERE hours = 999") == ((0,) if choice == "drop" else (1,))
    assert one(ws, "SELECT count(*) FROM staff WHERE id = 5") == ((0,) if choice == "drop" else (1,))


def test_resolutions_that_do_not_fit_are_refused(ws):
    head = both(ws, "UPDATE alloc SET staff_id = 6, hours = 11 WHERE id = 1",
                "UPDATE alloc SET staff_id = 7, hours = 12 WHERE id = 1")
    [c] = conflicts(ws)
    key = (c.table, str(c.record))
    with pytest.raises(ResolutionError, match="drop or restore|ours, theirs, edit"):
        merge_into(ws, "main", "feature", author="t", resolutions={key: Resolution("drop")})
    with pytest.raises(ResolutionError, match="foreign key"):
        merge_into(ws, "main", "feature", author="t",
                   resolutions={key: Resolution("edit", {"staff_id": "4", "hours": "7"})})
    with pytest.raises(ResolutionError, match="exactly the conflicting columns"):
        merge_into(ws, "main", "feature", author="t", resolutions={key: Resolution("edit", {"hours": "7"})})
    with pytest.raises(ResolutionError, match="match no conflict"):
        merge_into(ws, "main", "feature", author="t",
                   resolutions={key: Resolution("ours"), ("public.staff", "00000000-0000-0000-0000-000000000000"):
                                Resolution("ours")})
    assert ws.repo.head("main") == head
