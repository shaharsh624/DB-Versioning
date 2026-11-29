"""Domains (schema objects) and merging the new types (Phase 4c, decision 48)."""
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
from pgv.postgres.schema import capture_schema, encode_schema
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import publish, run, take

DOMAINS = r"""
CREATE TYPE mood AS ENUM ('sad', 'ok', 'happy');
CREATE DOMAIN zz_positive AS int CHECK (VALUE > 0);                -- named so it sorts AFTER the domain on it
CREATE DOMAIN small_positive AS zz_positive CONSTRAINT below_100 CHECK (VALUE < 100);   -- domain on a domain
CREATE DOMAIN code AS varchar(8) NOT NULL DEFAULT 'none' CHECK (VALUE ~ '^[a-z]+$');
CREATE DOMAIN good_mood AS mood CHECK (VALUE <> 'sad');
CREATE DOMAIN span AS int4range CHECK (NOT isempty(VALUE));
CREATE DOMAIN sku AS text CHECK (length(VALUE) BETWEEN 1 AND 20);
CREATE TABLE item (id sku PRIMARY KEY, qty small_positive, c code, m good_mood, s span, tags code[],
                   ip inet);
INSERT INTO item VALUES ('a', 5, 'abc', 'ok', '[1,3)', '{x,y}', '10.0.0.1'),
                        ('b', NULL, DEFAULT, 'happy', NULL, '{}', NULL),
                        (E'tab\tkey', 99, 'z', NULL, '[5,9)', NULL, '::1');
"""


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


def test_domains_round_trip_with_their_rules(create_database, store):
    src = create_database("pgv_dom")
    run(src, DOMAINS)
    r1 = take(src, store)
    assert list(r1.schema.domains) == ["code", "good_mood", "sku", "zz_positive", "small_positive", "span"]
    assert r1.manifest.tables["public.item"].key_kind == "hash"            # a domain key is never renumbered
    c1 = publish(store, r1)
    target = create_database("pgv_dom_t")
    with connect(target) as c:
        restore(store, c1, c)                     # re-captures the schema afterwards and compares it
    assert full_state(target) == full_state(src)
    assert verify_commit(store, c1).ok
    with connect(target) as c:                    # the rules are really back, not just the type names
        for bad in ("INSERT INTO item (id, qty) VALUES ('q', 100)", "INSERT INTO item (id, qty) VALUES ('q', 0)",
                    "INSERT INTO item (id, c) VALUES ('q', NULL)", "INSERT INTO item (id, m) VALUES ('q', 'sad')"):
            with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.NotNullViolation)):
                c.execute(bad)
            c.rollback()
        c.execute("INSERT INTO item (id) VALUES ('q')")
        assert c.execute("SELECT c FROM item WHERE id = 'q'").fetchone() == ("none",)   # the domain DEFAULT


def test_a_schema_without_domains_keeps_its_exact_bytes(create_database):
    with connect(create_database()) as c:
        c.execute("CREATE TABLE t (id int PRIMARY KEY)")
        c.commit()
        assert b"domains" not in encode_schema(capture_schema(c).schema)


# -- merging -----------------------------------------------------------------------------

MERGE_SCHEMA = r"""
CREATE DOMAIN pct AS int CHECK (VALUE BETWEEN 0 AND 100);
CREATE TABLE host (id serial PRIMARY KEY, ip inet NOT NULL, mac macaddr, flags bit(4), up tstzrange,
                   load pct, fee money, notes xml);
INSERT INTO host (ip, mac, flags, up, load, fee, notes)
  SELECT ('10.0.0.' || i)::inet, ('08:00:2b:01:02:' || lpad(to_hex(i), 2, '0'))::macaddr, B'0000',
         tstzrange('2024-01-01', NULL), i, i * 1.5, ('<h n="' || i || '"/>')::xml FROM generate_series(1, 30) i;
"""


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_tm")
    run(source, MERGE_SCHEMA)
    repo = Repository.init(MetadataStore(create_database("pgv_tm_meta")), LocalObjectStore(tmp_path / "o"),
                           "tm", source)[0]
    databases.created.append(database_name_for("tm", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'tm\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def db(ws, branch):
    return ws.dsn(ws.worktree(branch))


def test_disjoint_changes_to_new_types_merge(ws, create_database):
    run(db(ws, "main"), "UPDATE host SET flags = B'1010', up = tstzrange('2024-01-01', '2024-06-01') WHERE id = 1;"
                        "INSERT INTO host (ip, load, fee) VALUES ('192.168.0.1', 50, 9.99)")
    run(db(ws, "feature"), "UPDATE host SET mac = '00:00:00:00:00:01', notes = '<changed/>' WHERE id = 1;"
                           "INSERT INTO host (ip, load, fee) VALUES ('2001:db8::1', 7, '0.01');"
                           "CREATE DOMAIN tag AS text CHECK (VALUE <> ''); ALTER TABLE host ADD COLUMN label tag;"
                           "UPDATE host SET label = 'web' WHERE id = 4")
    ws.commit("main", "a", "t")
    ws.commit("feature", "b", "t")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated, r.note
    with connect(db(ws, "main")) as c:
        assert c.execute("SELECT flags::text, upper(up)::date::text, mac::text, notes::text FROM host "
                         "WHERE id = 1").fetchone() == ("1010", "2024-06-01", "00:00:00:00:00:01", "<changed/>")
        assert c.execute("SELECT format('%s', ip), fee::text FROM host WHERE id > 30 ORDER BY id").fetchall() == [
            ("192.168.0.1", "$9.99"), ("2001:db8::1", "$0.01")]
        assert c.execute("SELECT label FROM host WHERE id = 4").fetchone() == ("web",)    # theirs' new domain
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("UPDATE host SET label = '' WHERE id = 4")
    target = create_database("pgv_tm_view")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(db(ws, "main")) and ws.repo.verify(r.commit).ok


def test_same_column_of_a_new_type_changed_on_both_sides_is_a_conflict(ws):
    run(db(ws, "main"), "UPDATE host SET ip = '10.9.9.9' WHERE id = 2")
    run(db(ws, "feature"), "UPDATE host SET ip = '10.8.8.8' WHERE id = 2")
    ws.commit("main", "a", "t")
    ws.commit("feature", "b", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert [(c.kind, c.columns) for c in exc.value.conflicts] == [("modify/modify", ("ip",))]


def test_a_domain_rule_broken_only_by_the_combination_is_a_readable_conflict(ws):
    # ours tightens the domain; theirs stores a value that only the OLD rule allowed
    run(db(ws, "main"), "UPDATE host SET load = 10 WHERE load > 50;"
                        "ALTER DOMAIN pct DROP CONSTRAINT pct_check;"
                        "ALTER DOMAIN pct ADD CONSTRAINT pct_check CHECK (VALUE BETWEEN 0 AND 50)")
    run(db(ws, "feature"), "UPDATE host SET load = 90 WHERE id = 3")
    head = ws.commit("main", "a", "t").commit
    ws.commit("feature", "b", "t")
    before = full_state(db(ws, "main"))
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert [c.kind for c in exc.value.conflicts] == ["constraint"]
    assert "pct_check" in exc.value.conflicts[0].detail
    assert ws.repo.head("main") == head and full_state(db(ws, "main")) == before
