"""Merging tables keyed by uuid, text and composite keys (Phase 4c, step K5).

The schema mixes every key kind, and one composite key (assignment) CONTAINS a foreign
key to an integer table that the merge renumbers: the merged key must follow the new
number.  Results are checked with SQL joins on names (independent of pgv's logic).
"""
from __future__ import annotations

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state

SCHEMA = r"""
CREATE TABLE account (id uuid PRIMARY KEY, name text NOT NULL);
CREATE TABLE country (code text PRIMARY KEY, name text NOT NULL);
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL);
CREATE TABLE assignment (staff_id int REFERENCES staff, day date, country text REFERENCES country,
                         PRIMARY KEY (staff_id, day));
CREATE TABLE line (id serial PRIMARY KEY, account_id uuid REFERENCES account, staff_id int, day date,
                   note text, FOREIGN KEY (staff_id, day) REFERENCES assignment);
INSERT INTO account SELECT md5('a' || i)::uuid, 'acct ' || i FROM generate_series(1, 50) i;
INSERT INTO country VALUES ('IN', 'India'), ('NO', 'Norway'), (E'tab\there', 'Tab');
INSERT INTO staff (name) SELECT 's' || i FROM generate_series(1, 20) i;
INSERT INTO assignment SELECT 1 + i % 20, DATE '2024-01-01' + i, 'IN' FROM generate_series(1, 60) i;
INSERT INTO line (account_id, staff_id, day, note)
  SELECT md5('a' || (1 + i % 50))::uuid, 1 + i % 20, DATE '2024-01-01' + i, 'n' || i FROM generate_series(1, 60) i;
"""


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


def rows(dsn: str, query: str):
    with connect(dsn) as c:
        return c.execute(query).fetchall()


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_km")
    run(source, SCHEMA)
    repo = Repository.init(MetadataStore(create_database("pgv_km_meta")), LocalObjectStore(tmp_path / "o"),
                           "km", source)[0]
    databases.created.append(database_name_for("km", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'km\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def db(ws: Workspace, branch: str) -> str:
    return ws.dsn(ws.worktree(branch))


def both(ws, main_sql: str, feature_sql: str):
    run(db(ws, "main"), main_sql)
    run(db(ws, "feature"), feature_sql)
    head = ws.commit("main", "ours", "t").commit
    ws.commit("feature", "theirs", "t")
    return head


def test_every_key_kind_merges_and_a_composite_key_follows_a_renumbered_record(ws, create_database):
    both(ws,
         "INSERT INTO staff (name) VALUES ('Alice');"                                  # takes id 21 on main
         "UPDATE country SET name = 'Bharat' WHERE code = 'IN';"
         "UPDATE account SET name = 'renamed' WHERE id = md5('a1')::uuid",
         "INSERT INTO staff (name) VALUES ('Bob');"                                    # also 21: renumbered
         "INSERT INTO country VALUES ('FR', 'France');"
         "INSERT INTO account VALUES ('00000000-0000-4000-8000-000000000001', 'new acct');"
         "INSERT INTO assignment VALUES (21, '2025-05-05', 'FR');"                     # key contains Bob's id
         "INSERT INTO line (account_id, staff_id, day, note) "
         "  VALUES ('00000000-0000-4000-8000-000000000001', 21, '2025-05-05', 'bob-line');"
         "UPDATE country SET name = E'Tab\\\\bed' WHERE code = E'tab\\there'")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated
    assert [(x.table, x.theirs_key, x.new_key) for x in r.remaps] == [("public.staff", 21, 22)]
    m = db(ws, "main")
    assert rows(m, "SELECT s.name, a.day::text, c.name, ac.name FROM line l "
                   "JOIN assignment a USING (staff_id, day) JOIN staff s ON s.id = a.staff_id "
                   "JOIN country c ON c.code = a.country JOIN account ac ON ac.id = l.account_id "
                   "WHERE l.note = 'bob-line'") == [("Bob", "2025-05-05", "France", "new acct")]
    assert rows(m, "SELECT code, name FROM country ORDER BY code") == [
        ("FR", "France"), ("IN", "Bharat"), ("NO", "Norway"), ("tab\there", "Tab\\bed")]
    assert rows(m, "SELECT name FROM account WHERE id = md5('a1')::uuid") == [("renamed",)]
    assert rows(m, "SELECT count(*) FROM line") == [(61,)] and rows(m, "SELECT count(*) FROM assignment") == [(61,)]
    target = create_database("pgv_km_view")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(m)
    assert ws.repo.verify(r.commit).ok and ws.status("main").clean


def test_the_same_natural_key_created_on_both_branches_is_a_conflict(ws):
    head = both(ws, "INSERT INTO country VALUES ('FR', 'France (ours)')",
                "INSERT INTO country VALUES ('FR', 'France (theirs)')")
    before = full_state(db(ws, "main"))
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert [(c.kind, c.table, c.columns) for c in exc.value.conflicts] == [("key collision", "public.country",
                                                                            ("code",))]
    assert "FR" in str(exc.value.conflicts[0])
    assert ws.repo.head("main") == head and full_state(db(ws, "main")) == before      # nothing published
    merge_into(ws, "main", "feature", author="t", prefer="theirs")
    assert rows(db(ws, "main"), "SELECT name FROM country WHERE code = 'FR'") == [("France (theirs)",)]


def test_prefer_ours_keeps_our_row_for_a_colliding_key(ws):
    both(ws, "INSERT INTO country VALUES ('FR', 'France (ours)')",
         "INSERT INTO country VALUES ('FR', 'France (theirs)')")
    merge_into(ws, "main", "feature", author="t", prefer="ours")
    assert rows(db(ws, "main"), "SELECT name FROM country WHERE code = 'FR'") == [("France (ours)",)]


def test_the_very_same_row_created_on_both_branches_is_not_a_conflict(ws):
    both(ws, "INSERT INTO country VALUES ('FR', 'France')", "INSERT INTO country VALUES ('FR', 'France');"
             "INSERT INTO assignment VALUES (3, '2025-01-01', 'FR')")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge"
    assert rows(db(ws, "main"), "SELECT a.staff_id, c.name FROM assignment a JOIN country c ON c.code = a.country "
                                "WHERE c.code = 'FR'") == [(3, "France")]


def test_conflicts_on_uuid_and_composite_keys(ws):
    head = both(ws,
                "INSERT INTO account VALUES ('00000000-0000-4000-8000-000000000009', 'ours');"
                "DELETE FROM line WHERE (staff_id, day) = (2, '2024-01-02'); "
                "DELETE FROM assignment WHERE (staff_id, day) = (2, '2024-01-02')",
                "INSERT INTO account VALUES ('00000000-0000-4000-8000-000000000009', 'theirs');"
                "INSERT INTO line (staff_id, day, note) VALUES (2, '2024-01-02', 'points at a deleted key')")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    kinds = sorted((c.kind, c.table) for c in exc.value.conflicts)
    assert kinds == [("add/add", "public.account"), ("dangling reference", "public.line")]
    assert ws.repo.head("main") == head
