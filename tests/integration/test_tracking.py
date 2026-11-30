"""Exact identity tracking (Phase 4d, decision 50), against real PostgreSQL.

Each scenario is run with tracking and, where it shows the point, without it: snapshot
comparison gets these cases WRONG, the tracking log gets them right.
"""
from __future__ import annotations

import psycopg
import pytest

from pgv.core import tracking
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import load_commit
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.integration.test_snapshot_restore import identities

SCHEMA = r"""
CREATE TABLE staff (id int PRIMARY KEY, name text NOT NULL);
CREATE TABLE country (code text PRIMARY KEY, name text NOT NULL);
CREATE TABLE shift (staff_id int, day date, hours int, PRIMARY KEY (staff_id, day));
INSERT INTO staff SELECT i, 's' || i FROM generate_series(1, 200) i;
INSERT INTO country VALUES ('IN', 'India'), ('NO', 'Norway'), (E'tab\there', 'Tab');
INSERT INTO shift SELECT 1 + i % 20, DATE '2024-01-01' + i, 8 FROM generate_series(1, 100) i;
"""


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


@pytest.fixture
def setup(create_database, tmp_path):
    source = create_database("pgv_trk")
    run(source, SCHEMA)
    repo = Repository.init(MetadataStore(create_database("pgv_trk_meta")), LocalObjectStore(tmp_path / "o"),
                           "trk", source)[0]
    first = repo.commit(source, "base", "t").commit
    return repo, source, first


def enable(repo, source, base):
    with connect(source) as c, c.transaction():
        tracking.install(c, load_commit(repo.store, base).schema, base)


def ids(repo, commit, table):
    return identities(repo.store, load_commit(repo.store, commit).manifest, f"public.{table}")


CHANGES = ("DELETE FROM staff WHERE id = 7; INSERT INTO staff VALUES (7, 's7');"          # same row, re-created
           "UPDATE staff SET id = 1000 WHERE id = 5;"                                      # key change
           "UPDATE country SET code = 'NOR' WHERE code = 'NO';"
           "UPDATE shift SET day = day + 365 WHERE staff_id = 3 AND day = DATE '2024-01-03'")


@pytest.mark.parametrize("tracked", [True, False], ids=["tracked", "compared"])
def test_reinsert_and_key_change(setup, tracked):
    repo, source, c0 = setup
    if tracked:
        enable(repo, source, c0)
    run(source, CHANGES)
    r = repo.commit(source, "changes", "t")
    before, after = ids(repo, c0, "staff"), ids(repo, r.commit, "staff")
    cb, ca = ids(repo, c0, "country"), ids(repo, r.commit, "country")
    sb, sa = ids(repo, c0, "shift"), ids(repo, r.commit, "shift")
    moved_shift = (b"3\t2024-01-03", b"3\t2025-01-02")
    if tracked:
        assert after[7] != before[7]                       # deleted + re-inserted: a NEW record
        assert after[1000] == before[5]                    # key change: the SAME record
        assert ca[b"NOR"] == cb[b"NO"] and sa[moved_shift[1]] == sb[moved_shift[0]]
        assert not any("primary-key change" in w for w in r.warnings)
        st = r.tables["public.staff"]
        assert (st.inserted, st.updated, st.deleted) == (1, 1, 1)     # 7 replaced; 5 moved, not deleted
    else:                                                   # what comparison alone concludes
        assert after[7] == before[7] and after[1000] not in before.values()
        assert ca[b"NOR"] not in cb.values()
    assert all(after[k] == before[k] for k in before if k not in (5, 7))       # everyone else untouched


def test_the_log_is_cleared_and_restarts_from_each_commit(setup):
    repo, source, c0 = setup
    enable(repo, source, c0)
    run(source, "UPDATE staff SET id = 2000 WHERE id = 9")
    c1 = repo.commit(source, "one", "t").commit
    with connect(source) as c:
        assert c.execute("SELECT count(*) FROM pgv_track.changes").fetchone() == (0,)
        assert c.execute("SELECT base_commit FROM pgv_track.state").fetchone() == (c1,)
    run(source, "UPDATE staff SET id = 3000 WHERE id = 2000")
    c2 = repo.commit(source, "two", "t").commit
    assert ids(repo, c2, "staff")[3000] == ids(repo, c0, "staff")[9]          # followed across two commits


def test_a_session_with_other_settings_writes_the_same_key_text(setup):
    repo, source, c0 = setup
    enable(repo, source, c0)
    with psycopg.connect(source, autocommit=True) as c:                         # NOT pgv's pinned session
        c.execute("SET DateStyle = 'German, DMY'; SET TimeZone = 'Asia/Kolkata'")
        c.execute("UPDATE shift SET day = DATE '2030-12-31' WHERE staff_id = 2 AND day = DATE '2024-01-02'")
    r = repo.commit(source, "german", "t")
    assert not r.warnings, r.warnings
    assert ids(repo, r.commit, "shift")[b"2\t2030-12-31"] == ids(repo, c0, "shift")[b"2\t2024-01-02"]


def test_truncate_and_reload_creates_new_records(setup):
    repo, source, c0 = setup
    enable(repo, source, c0)
    run(source, "CREATE TEMP TABLE keep AS SELECT * FROM country; TRUNCATE country; "
                "INSERT INTO country SELECT * FROM keep")
    c1 = repo.commit(source, "reload", "t", allow_empty=True).commit
    before, after = ids(repo, c0, "country"), ids(repo, c1, "country")
    assert set(before) == set(after) and not set(before.values()) & set(after.values())


def test_a_log_that_disagrees_with_the_data_is_not_trusted(setup):
    repo, source, c0 = setup
    enable(repo, source, c0)
    run(source, "INSERT INTO pgv_track.changes (tbl, op, new_key) VALUES ('staff', 'I', '99999')")  # a lie
    run(source, "UPDATE staff SET name = 'x' WHERE id = 1")
    r = repo.commit(source, "lie", "t")
    assert any("disagrees with the data" in w for w in r.warnings)
    assert ids(repo, r.commit, "staff") == ids(repo, c0, "staff")                 # compared: nothing moved


def test_a_log_relative_to_another_commit_is_not_replayed(setup):
    repo, source, c0 = setup
    enable(repo, source, c0)
    run(source, "UPDATE pgv_track.state SET base_commit = 'not-the-parent'; UPDATE staff SET id = 4000 WHERE id = 4")
    r = repo.commit(source, "stale", "t")
    assert any("not relative to this commit's parent" in w for w in r.warnings)
    with connect(source) as c:                                                  # ...and it starts again
        assert c.execute("SELECT base_commit FROM pgv_track.state").fetchone() == (r.commit,)


def test_tracking_objects_are_never_versioned_and_disable_removes_every_trace(setup):
    repo, source, c0 = setup
    q = ("SELECT (SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal), (SELECT count(*) FROM pg_proc p "
         "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')),"
         " (SELECT count(*) FROM pg_namespace), (SELECT count(*) FROM pg_class)")
    with connect(source) as c:
        before = c.execute(q).fetchone()
    enable(repo, source, c0)
    schema_before = load_commit(repo.store, c0).schema_blob
    run(source, "UPDATE staff SET name = 'y' WHERE id = 2")
    r = repo.commit(source, "with tracker", "t")
    assert load_commit(repo.store, r.commit).schema_blob == schema_before      # triggers not in the schema
    with connect(source) as c, c.transaction():
        tracking.remove(c, "public")
    with connect(source) as c:
        assert c.execute(q).fetchone() == before


def test_an_identical_row_deleted_and_reinserted_alone_is_still_a_new_record(setup):
    # its key range holds exactly the same rows as before: only the tracking log knows the record
    # is a new one, so the "reuse the chunk without opening it" shortcut must not apply (4f)
    repo, source, c0 = setup
    enable(repo, source, c0)
    run(source, "DELETE FROM staff WHERE id = 7; INSERT INTO staff VALUES (7, 's7')")
    r = repo.commit(source, "re-created", "t")
    before, after = ids(repo, c0, "staff"), ids(repo, r.commit, "staff")
    assert after[7] != before[7] and all(after[k] == before[k] for k in before if k != 7)
