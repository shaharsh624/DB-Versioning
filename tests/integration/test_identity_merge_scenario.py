"""Experiment E3: independent branches that generate the same integer keys.

Everything here runs against real PostgreSQL databases: the branch databases
are real clones, constraints are enforced by PostgreSQL when merged results are
loaded, and relationships are checked by plain SQL independent of pgv.
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

import psycopg
import pytest

from pgv.identity.logical import logical_rows
from pgv.identity.model import Record, Snapshot
from pgv.identity.reconciliation import capture_snapshot
from pgv.identity.remapping import Remap, materialize
from pgv.merge.data_merge import three_way_merge
from pgv.postgres.connection import connect
from pgv.postgres.restore import load_snapshot
from pgv.postgres.serialization import capture_rows, table_digest
from tests.integration import scenario as sc


def uuid_where(snap: Snapshot, table: str, col: str, value: str) -> UUID:
    key = f"public.{table}"
    idx = [c.name for c in snap.meta[key].columns].index(col)
    hits = [u for u, r in snap.tables[key].items() if r.values[idx] == value]
    assert len(hits) == 1, f"{table}.{col}={value!r} matched {len(hits)} records"
    return hits[0]


def sizes(snap: Snapshot) -> dict[str, int]:
    return {k.split(".")[1]: len(v) for k, v in snap.tables.items()}


@dataclass
class Base:
    dsn: str
    c0: Snapshot


@pytest.fixture
def base(databases) -> Base:
    dsn = databases.create("e3_base")
    with connect(dsn) as conn:
        sc.build_base(conn)
        c0, report = capture_snapshot(conn)
    assert sizes(c0) == {"staff": 7, "patent": 40, "trademark": 50, "allocated_staff": 80}
    assert report.warnings == []
    return Base(dsn, c0)


@dataclass
class World:
    base: Base
    databases: object
    a_conn: psycopg.Connection
    b_conn: psycopg.Connection
    a1: Snapshot
    b1: Snapshot

    def target(self) -> psycopg.Connection:
        """A fresh database with the right structure to receive a merge result."""
        return connect(self.databases.clone(self.base.dsn, "e3_target"))


@pytest.fixture
def world(base, databases):
    a = connect(databases.clone(base.dsn, "e3_a"))
    b = connect(databases.clone(base.dsn, "e3_b"))
    sc.branch_a_work(a)
    sc.branch_b_work(b)
    a1, _ = capture_snapshot(a, parent=base.c0)
    b1, _ = capture_snapshot(b, parent=base.c0)
    yield World(base, databases, a, b, a1, b1)
    a.close()
    b.close()


# --------------------------------------------------------------------------
def test_branches_really_collide_and_identities_differ(world):
    c0, a1, b1 = world.base.c0, world.a1, world.b1
    alice, bob = uuid_where(a1, "staff", "name", "Alice"), uuid_where(b1, "staff", "name", "Bob")
    assert a1.tables["public.staff"][alice].pk == ("8",)
    assert b1.tables["public.staff"][bob].pk == ("8",)      # same integer key ...
    assert alice != bob                                      # ... different logical records

    # Every row that existed at C0 kept its identity on both branches.
    for snap in (a1, b1):
        for table, rows in c0.tables.items():
            assert set(rows) <= set(snap.tables[table])
    a_alloc = {r.pk for u, r in a1.tables["public.allocated_staff"].items() if u not in c0.tables["public.allocated_staff"]}
    b_alloc = {r.pk for u, r in b1.tables["public.allocated_staff"].items() if u not in c0.tables["public.allocated_staff"]}
    assert len(a_alloc) == 15 and len(b_alloc) == 20
    assert len(a_alloc & b_alloc) == 15                      # 81..95 collide


def test_merge_gives_expected_counts_and_correct_relationships(world):
    outcome = three_way_merge(world.base.c0, world.a1, world.b1)
    assert outcome.conflicts == []
    merged, report = materialize(world.a1, world.b1, outcome.merged)

    assert sizes(merged) == {"patent": 45, "trademark": 57, "staff": 9, "allocated_staff": 115}

    alice, bob = uuid_where(world.a1, "staff", "name", "Alice"), uuid_where(world.b1, "staff", "name", "Bob")
    assert merged.tables["public.staff"][alice].pk == ("8",)  # ours keeps its number
    assert merged.tables["public.staff"][bob].pk == ("9",)    # theirs gets a new one
    assert report.remapped["public.staff"] == [Remap(bob, ("8",), ("9",))]
    assert {r.old_pk: r.new_pk for r in report.remapped["public.allocated_staff"]} == \
        {(str(81 + i),): (str(101 + i),) for i in range(15)}
    assert set(report.remapped) == {"public.staff", "public.allocated_staff"}  # nothing else touched

    with world.target() as target:
        load_snapshot(target, merged)                         # PostgreSQL enforces every constraint here
        assert sc.counts(target) == {"staff": 9, "patent": 45, "trademark": 57, "allocated_staff": 115}
        sc.assert_all_relationships_correct(target)           # SQL oracle, independent of pgv
        # References to pre-existing records were preserved (Staff-1 is still 1, etc.)
        assert target.execute("SELECT id FROM staff WHERE name = 'Staff-1'").fetchone()[0] == 1
        assert target.execute("SELECT staff_id FROM allocated_staff WHERE note = 'staff=Bob|ref=B-Trademark-1'"
                              ).fetchone()[0] == 9
        assert target.execute("SELECT staff_id FROM allocated_staff WHERE note = 'staff=Alice|ref=A-Patent-1'"
                              ).fetchone()[0] == 8

        # Capturing the merged database again must reproduce the planned identities exactly.
        again, rep = capture_snapshot(target, parent=merged)
        assert again == merged
        assert all(not c.inserted and not c.deleted for c in rep.tables.values())

        # Sequences continue after the merge instead of reusing numbers.
        seq = {r[0]: (r[1], r[2]) for r in target.execute(
            "SELECT sequencename, last_value, 1 FROM pg_sequences WHERE schemaname='public'")}
        assert seq["staff_id_seq"][0] == 9 and seq["allocated_staff_id_seq"][0] == 115
        assert seq["patent_id_seq"][0] == 45 and seq["trademark_id_seq"][0] == 57
        assert sc.add_staff(target, "Next-Staff") == 10
        assert sc.allocate(target, "Next-Staff", "patent", "Patent-1") == 116


def test_merge_order_does_not_change_the_logical_result(world):
    ab = three_way_merge(world.base.c0, world.a1, world.b1)
    ba = three_way_merge(world.base.c0, world.b1, world.a1)
    assert ab.conflicts == ba.conflicts == []
    assert ab.merged == ba.merged                              # identical in identity space

    merged_ba, _ = materialize(world.b1, world.a1, ba.merged)
    alice, bob = uuid_where(world.a1, "staff", "name", "Alice"), uuid_where(world.b1, "staff", "name", "Bob")
    assert merged_ba.tables["public.staff"][bob].pk == ("8",)  # numbers differ ...
    assert merged_ba.tables["public.staff"][alice].pk == ("9",)
    with world.target() as target:                             # ... relationships are still right
        load_snapshot(target, merged_ba)
        assert sc.counts(target) == {"staff": 9, "patent": 45, "trademark": 57, "allocated_staff": 115}
        sc.assert_all_relationships_correct(target)


def test_branch_keeps_working_after_being_merged_then_merges_again(world):
    """The hard case: Bob is #9 on main but still #8 in B's own database."""
    c0, a1, b1 = world.base.c0, world.a1, world.b1
    m, _ = materialize(a1, b1, three_way_merge(c0, a1, b1).merged)

    # Main moves on: load the merge result into the main database and add a trademark.
    with world.target() as main:
        load_snapshot(main, m)
        assert sc.add_item(main, "trademark", "Main-Trademark") == 58
        main.commit()
        m_next, rep = capture_snapshot(main, parent=m)
        assert len(rep.tables["public.trademark"].inserted) == 1

    # Meanwhile B (still numbering Bob as 8) keeps working.
    b = world.b_conn
    b.execute("UPDATE staff SET role = 'senior' WHERE name = 'Bob'")
    assert sc.add_item(b, "trademark", "B2-Trademark") == 58             # collides with Main-Trademark
    assert sc.allocate(b, "Bob", "trademark", "B2-Trademark") == 101     # collides with remapped rows
    b.commit()
    b2, _ = capture_snapshot(b, parent=b1)

    # Merge base is B1 (an ancestor of both).
    outcome = three_way_merge(b1, m_next, b2)
    assert outcome.conflicts == []
    final, report = materialize(m_next, b2, outcome.merged)
    assert sizes(final) == {"patent": 45, "trademark": 59, "staff": 9, "allocated_staff": 116}

    bob = uuid_where(b1, "staff", "name", "Bob")
    assert final.tables["public.staff"][bob].pk == ("9",)               # main's number for Bob wins
    with world.target() as target:
        load_snapshot(target, final)
        sc.assert_all_relationships_correct(target)
        assert target.execute("SELECT id, role FROM staff WHERE name = 'Bob'").fetchone() == (9, "senior")
        assert target.execute("SELECT staff_id, trademark_id FROM allocated_staff "
                              "WHERE note = 'staff=Bob|ref=B2-Trademark'").fetchone() == (9, 59)
        assert target.execute("SELECT id FROM allocated_staff "
                              "WHERE note = 'staff=Bob|ref=B2-Trademark'").fetchone()[0] == 116


def test_conflicts_are_reported_and_safe_changes_are_combined(base, databases):
    ours_c = connect(databases.clone(base.dsn, "e3_ours"))
    theirs_c = connect(databases.clone(base.dsn, "e3_theirs"))
    with ours_c, theirs_c:
        ours_c.execute("DELETE FROM patent WHERE id = 40")                        # unreferenced
        ours_c.execute("DELETE FROM staff WHERE id = 7")                          # unreferenced
        ours_c.execute("UPDATE staff SET name = 'Staff-2-renamed' WHERE name = 'Staff-2'")
        ours_c.execute("UPDATE staff SET role = 'lead' WHERE name = 'Staff-3'")
        ours_c.commit()
        theirs_c.execute("UPDATE patent SET title = 'Patent-40-new' WHERE id = 40")
        theirs_c.execute("UPDATE staff SET role = 'mid' WHERE name = 'Staff-2'")
        theirs_c.execute("UPDATE staff SET role = 'chief' WHERE name = 'Staff-3'")
        sc.allocate(theirs_c, "Staff-7", "patent", "Patent-1")                    # points at staff 7
        theirs_c.commit()
        ours, _ = capture_snapshot(ours_c, parent=base.c0)
        theirs, _ = capture_snapshot(theirs_c, parent=base.c0)

    outcome = three_way_merge(base.c0, ours, theirs)
    kinds = sorted(c.kind for c in outcome.conflicts)
    assert kinds == ["dangling reference", "delete/modify", "modify/modify"]
    by_kind = {c.kind: c for c in outcome.conflicts}
    assert by_kind["delete/modify"].record == uuid_where(base.c0, "patent", "title", "Patent-40")
    assert by_kind["modify/modify"].record == uuid_where(base.c0, "staff", "name", "Staff-3")

    # Different columns of the same row changed on each side: combined, no conflict.
    s2 = outcome.merged["public.staff"][uuid_where(base.c0, "staff", "name", "Staff-2")]
    assert s2["name"] == "Staff-2-renamed" and s2["role"] == "mid"


def test_unique_constraint_violation_is_caught_before_anything_is_published(base, databases):
    a = connect(databases.clone(base.dsn, "e3_ua"))
    b = connect(databases.clone(base.dsn, "e3_ub"))
    with a, b:
        sc.add_staff(a, "Carol"); a.commit()
        sc.add_staff(b, "Carol"); b.commit()
        ours, _ = capture_snapshot(a, parent=base.c0)
        theirs, _ = capture_snapshot(b, parent=base.c0)
    outcome = three_way_merge(base.c0, ours, theirs)
    assert outcome.conflicts == []            # different records as far as identity goes ...
    merged, _ = materialize(ours, theirs, outcome.merged)

    with connect(databases.clone(base.dsn, "e3_ut")) as target:
        before = {t: table_digest(capture_rows(target, "public", t)) for t in sc.TABLES}
        with pytest.raises(psycopg.errors.UniqueViolation):   # ... but PostgreSQL's UNIQUE(name) says no
            load_snapshot(target, merged)
        after = {t: table_digest(capture_rows(target, "public", t)) for t in sc.TABLES}
        assert before == after                                 # failed load changed nothing


def test_failed_load_leaves_database_untouched(base, databases):
    broken_tables = {k: dict(v) for k, v in base.c0.tables.items()}
    key = "public.allocated_staff"
    uid, rec = next(iter(broken_tables[key].items()))
    values = list(rec.values)
    values[1] = "999"                                          # staff_id that does not exist
    broken_tables[key][uid] = Record(uid, rec.pk, tuple(values))
    broken = Snapshot(base.c0.meta, broken_tables, base.c0.sequences)

    with connect(databases.clone(base.dsn, "e3_fail")) as target:
        before = {t: table_digest(capture_rows(target, "public", t)) for t in sc.TABLES}
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            load_snapshot(target, broken)
        after = {t: table_digest(capture_rows(target, "public", t)) for t in sc.TABLES}
        assert before == after


def test_primary_key_change_is_flagged_not_guessed(base, databases):
    with connect(databases.clone(base.dsn, "e3_pk")) as conn:
        conn.execute("UPDATE staff SET id = 70 WHERE id = 7")  # unreferenced, so allowed
        conn.commit()
        snap, report = capture_snapshot(conn, parent=base.c0)
    assert len(report.warnings) == 1 and "public.staff" in report.warnings[0]
    old = uuid_where(base.c0, "staff", "name", "Staff-7")
    assert old not in snap.tables["public.staff"]              # treated as delete + insert ...
    assert len(snap.tables["public.staff"]) == 7               # ... with a NEW identity


def test_known_limitation_delete_and_reinsert_of_same_key_looks_like_an_update(base, databases):
    """Documented in context.md section 4: snapshot-only capture cannot see this."""
    with connect(databases.clone(base.dsn, "e3_lim")) as conn:
        conn.execute("DELETE FROM allocated_staff WHERE id = 80")
        conn.execute("INSERT INTO allocated_staff(id, staff_id, patent_id, note) "
                     "VALUES (80, 2, 5, 'staff=Staff-2|ref=Patent-5')")
        conn.commit()
        snap, report = capture_snapshot(conn, parent=base.c0)
    uid = next(u for u, r in base.c0.tables["public.allocated_staff"].items() if r.pk == ("80",))
    assert uid in snap.tables["public.allocated_staff"]        # same identity kept: indistinguishable
    assert report.warnings == []                               # and nothing can warn about it
