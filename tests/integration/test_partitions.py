"""Partitioned tables (Phase 6c, decision 72; Pagila trial T5).

A partitioned table is ONE logical table: its rows are read and loaded through the root (PostgreSQL routes
each row to its partition), and the partitions are schema items of that table (their bounds, their own
indexes and constraints, the names PostgreSQL gave them).

Oracle, independent of pgv: full_state (every partition's rows as record text, information_schema,
pg_indexes, the tree with PostgreSQL's own printed keys and bounds), which partition each row lives in
(tableoid), and probe statements that must give the same results or the same error codes."""
from __future__ import annotations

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
from pgv.postgres.schema import capture_schema
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state, probe
from tests.integration.test_objects import answers
from tests.integration.test_snapshot_restore import publish, run, take

# Pagila's shape: a composite key (date, id), a unique index on the root, foreign keys defined on EVERY
# partition under each partition's own name, an index of one partition only, a partition attached
# afterwards (it keeps its own NOT NULL names on PostgreSQL 18), a DEFAULT partition, a row trigger on the
# root (PostgreSQL copies it to every partition) and one of a partition only.
PAGILA_LIKE = r"""
CREATE TABLE customer (id serial PRIMARY KEY, name text NOT NULL);
INSERT INTO customer (name) SELECT 'c' || i FROM generate_series(1, 20) i;
CREATE TABLE payment (
  payment_id serial, customer_id int NOT NULL, amount numeric(5,2) NOT NULL CHECK (amount >= 0),
  payment_date date NOT NULL, note text, PRIMARY KEY (payment_date, payment_id)
) PARTITION BY RANGE (payment_date);
CREATE TABLE payment_2024_01 PARTITION OF payment FOR VALUES FROM ('2024-01-01') TO ('2024-02-01');
CREATE TABLE payment_2024_02 PARTITION OF payment FOR VALUES FROM ('2024-02-01') TO ('2024-03-01');
CREATE TABLE payment_old PARTITION OF payment DEFAULT;
CREATE TABLE payment_2024_03 (LIKE payment INCLUDING DEFAULTS INCLUDING CONSTRAINTS);
ALTER TABLE payment_2024_03 ADD CONSTRAINT payment_2024_03_small CHECK (amount < 900);
ALTER TABLE payment ATTACH PARTITION payment_2024_03 FOR VALUES FROM ('2024-03-01') TO ('2024-04-01');
ALTER TABLE payment_2024_01 ADD CONSTRAINT payment_2024_01_customer_fk FOREIGN KEY (customer_id) REFERENCES customer;
ALTER TABLE payment_2024_02 ADD CONSTRAINT payment_2024_02_customer_fk FOREIGN KEY (customer_id) REFERENCES customer;
ALTER TABLE payment_2024_03 ADD CONSTRAINT payment_2024_03_customer_fk FOREIGN KEY (customer_id) REFERENCES customer;
ALTER TABLE payment_old ADD CONSTRAINT payment_old_customer_fk FOREIGN KEY (customer_id) REFERENCES customer;
CREATE UNIQUE INDEX payment_note_key ON payment (note, payment_date);
CREATE INDEX payment_2024_01_amount ON payment_2024_01 (amount);
CREATE FUNCTION fill_note() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN NEW.note := coalesce(NEW.note, 'auto ' || TG_TABLE_NAME); RETURN NEW; END $$;
CREATE TRIGGER payment_fill BEFORE INSERT ON payment FOR EACH ROW EXECUTE FUNCTION fill_note();
CREATE FUNCTION no_old() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'old payments are closed'; END $$;
CREATE TRIGGER payment_old_closed BEFORE UPDATE ON payment_old FOR EACH ROW EXECUTE FUNCTION no_old();
INSERT INTO payment (customer_id, amount, payment_date, note)
  SELECT 1 + i % 20, (i % 50) + 0.25, date '2023-12-20' + (i % 100), CASE WHEN i % 7 = 0 THEN NULL ELSE 'p' || i END
  FROM generate_series(1, 300) i;
"""

# LIST, sub-partitioned by HASH, with a DEFAULT; and a RANGE over two columns
OTHER_KINDS = r"""
CREATE TABLE event (id int NOT NULL, region text NOT NULL, body text, PRIMARY KEY (region, id))
  PARTITION BY LIST (region);
CREATE TABLE event_eu PARTITION OF event FOR VALUES IN ('de', 'fr');
CREATE TABLE event_asia PARTITION OF event FOR VALUES IN ('in', 'jp') PARTITION BY HASH (id);
CREATE TABLE event_asia_0 PARTITION OF event_asia FOR VALUES WITH (MODULUS 2, REMAINDER 0);
CREATE TABLE event_asia_1 PARTITION OF event_asia FOR VALUES WITH (MODULUS 2, REMAINDER 1);
CREATE TABLE event_rest PARTITION OF event DEFAULT;
CREATE INDEX event_body ON event (body);
INSERT INTO event SELECT i, (ARRAY['de','fr','in','jp','us'])[1 + i % 5], 'e' || i FROM generate_series(1, 100) i;
CREATE TABLE reading (sensor int, at int, v float8, PRIMARY KEY (sensor, at)) PARTITION BY RANGE (sensor, at);
CREATE TABLE reading_a PARTITION OF reading FOR VALUES FROM (MINVALUE, MINVALUE) TO (10, 0);
CREATE TABLE reading_b PARTITION OF reading FOR VALUES FROM (10, 0) TO (MAXVALUE, MAXVALUE);
INSERT INTO reading SELECT i % 20, i, i / 3.0 FROM generate_series(1, 60) i;
"""

WHERE_ROWS_LIVE = [
    "SELECT tableoid::regclass::text, count(*), sum(amount) FROM payment GROUP BY 1 ORDER BY 1",
    "SELECT tableoid::regclass::text, count(*) FROM event GROUP BY 1 ORDER BY 1",
    "SELECT tableoid::regclass::text, count(*) FROM reading GROUP BY 1 ORDER BY 1",
    "SELECT note FROM payment WHERE note LIKE 'auto%' ORDER BY 1 LIMIT 3",
]
PROBES = [
    "INSERT INTO payment (customer_id, amount, payment_date) VALUES (1, 1, '2030-01-01') RETURNING note",
    "INSERT INTO payment (customer_id, amount, payment_date) VALUES (999, 1, '2024-01-05')",    # every leaf's FK
    "INSERT INTO payment (customer_id, amount, payment_date) VALUES (999, 1, '2010-01-05')",
    "INSERT INTO payment (customer_id, amount, payment_date) VALUES (1, 950, '2024-03-05')",    # its own CHECK
    "INSERT INTO payment (customer_id, amount, payment_date, note) VALUES (1, 1, '2024-01-01', 'p10')",
    "UPDATE payment SET amount = 2 WHERE payment_date < '2024-01-01'",                         # its own trigger
    "DELETE FROM customer WHERE id = 3",
    "INSERT INTO event VALUES (1, 'xx', 'routed to the default')",
]


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


def test_partitioned_tables_round_trip_with_every_partition_object(create_database, store):
    src = create_database("pgv_part")
    run(src, PAGILA_LIKE + OTHER_KINDS)
    r1 = take(src, store)
    s = r1.schema
    assert sorted(s.tables) == ["customer", "event", "payment", "reading"]       # one table each, not 14
    pay = s.tables["payment"]
    assert pay.partition_by == "RANGE (payment_date)"
    assert [p.name for p in pay.partitions] == ["payment_2024_01", "payment_2024_02", "payment_2024_03",
                                                "payment_old"]
    tree = [p.name for p in s.tables["event"].partitions]           # a parent before its own partitions
    assert sorted(tree) == ["event_asia", "event_asia_0", "event_asia_1", "event_eu", "event_rest"]
    assert tree.index("event_asia") < min(tree.index("event_asia_0"), tree.index("event_asia_1"))
    assert s.tables["event"].partitions[tree.index("event_asia")].partition_by == "HASH (id)"
    assert len(pay.partition_foreign_keys()) == 1
    c1 = publish(store, r1)
    target = create_database("pgv_part_t")
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(src)
    again = take(target, store, parent=r1.manifest)     # before the probes: they advance the sequences
    assert again.objects_written == 0 and again.manifest == r1.manifest
    assert answers(target, WHERE_ROWS_LIVE) == answers(src, WHERE_ROWS_LIVE)
    assert probe(target, PROBES) == probe(src, PROBES)
    trig = ("SELECT tgrelid::regclass::text, tgname, tgparentid <> 0 FROM pg_trigger WHERE NOT tgisinternal "
            "ORDER BY 1, 2")
    assert answers(target, [trig]) == answers(src, [trig])
    assert verify_commit(store, c1).ok


@pytest.mark.parametrize("ddl, message", [
    ("CREATE TABLE c (id int PRIMARY KEY); CREATE TABLE p (id int, c int, PRIMARY KEY (id)) PARTITION BY RANGE (id);"
     "CREATE TABLE p1 PARTITION OF p FOR VALUES FROM (0) TO (10); CREATE TABLE p2 PARTITION OF p FOR VALUES FROM (10) TO (20);"
     "ALTER TABLE p1 ADD FOREIGN KEY (c) REFERENCES c", "exists on some of its partitions but not on p2"),
    ("CREATE SCHEMA other; CREATE TABLE p (id int PRIMARY KEY) PARTITION BY RANGE (id);"
     "CREATE TABLE other.p1 PARTITION OF p FOR VALUES FROM (0) TO (10)", "in different schemas are not supported"),
    ("CREATE TABLE p (id int GENERATED ALWAYS AS IDENTITY, d int, PRIMARY KEY (id, d)) PARTITION BY RANGE (d);"
     "CREATE TABLE p1 PARTITION OF p FOR VALUES FROM (0) TO (10)", "identity"),
    ("CREATE TABLE p (id int PRIMARY KEY, a text, b text) PARTITION BY RANGE (id);"
     "CREATE TABLE p1 (b text, a text, id int NOT NULL); ALTER TABLE p ATTACH PARTITION p1 FOR VALUES FROM (0) TO (10)",
     "its columns (order, types, NOT NULL, defaults or generated expressions) differ"),
])
def test_what_cannot_be_versioned_exactly_is_refused(create_database, ddl, message):
    with connect(create_database("pgv_part_no")) as c:
        c.execute(ddl)
        c.commit()
        with pytest.raises(UnsupportedSchemaError) as exc:
            capture_schema(c)
    assert any(message in p for p in exc.value.problems), exc.value.problems


# -- branches: diff, merge, reset, tracking ----------------------------------------------------------------

@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_partm")
    run(source, PAGILA_LIKE)
    repo = Repository.init(MetadataStore(create_database("pgv_partm_meta")), LocalObjectStore(tmp_path / "o"),
                           "partm", source)[0]
    databases.created.append(database_name_for("partm", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'partm\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def db(ws, branch):
    return ws.dsn(ws.worktree(branch))


def one(dsn, q):
    with connect(dsn) as c:
        return c.execute(q).fetchone()


def add_month(month: int) -> str:
    p = f"payment_2024_{month:02d}"
    return (f"CREATE TABLE {p} PARTITION OF payment FOR VALUES FROM ('2024-{month:02d}-01') TO "
            f"('2024-{month + 1:02d}-01');"
            f"ALTER TABLE {p} ADD CONSTRAINT {p}_customer_fk FOREIGN KEY (customer_id) REFERENCES customer;")


def test_partitions_added_on_two_branches_merge_and_new_ids_are_renumbered_through_partition_keys(
        ws, create_database):
    main, feature = db(ws, "main"), db(ws, "feature")
    with connect(main) as c:
        before = capture_schema(c).schema
    # both sides add a customer: both get id 21; each side's new payments point at its own 21
    run(main, add_month(4) + "INSERT INTO customer (name) VALUES ('Alice');"
              "INSERT INTO payment (customer_id, amount, payment_date, note) VALUES (21, 4, '2024-04-02', 'Alice')")
    run(feature, add_month(5) + "INSERT INTO customer (name) VALUES ('Bob');"
                 "INSERT INTO payment (customer_id, amount, payment_date, note) VALUES (21, 5, '2024-05-02', 'Bob'),"
                 " (21, 6, '2024-01-09', 'Bob')")
    with connect(feature) as c:
        changes = [str(x) for x in schema_diff(before, capture_schema(c).schema)]
    assert any("payment_2024_05" in x for x in changes), changes
    ws.commit("main", "april", "t")
    ws.commit("feature", "may", "t")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated, r.note
    assert [(x.table, x.theirs_key, x.new_key) for x in r.remaps] == [("public.customer", 21, 22)]
    # oracle: every payment's note names its customer (a join PostgreSQL does, not pgv)
    assert one(main, "SELECT count(*), count(*) FILTER (WHERE c.name = p.note) FROM payment p "
                     "JOIN customer c ON c.id = p.customer_id WHERE c.id > 20") == (3, 3)
    assert one(main, "SELECT count(*) FROM pg_class WHERE relname IN ('payment_2024_04', 'payment_2024_05')") == (2,)
    assert one(main, "SELECT tableoid::regclass::text FROM payment WHERE note = 'Bob' AND amount = 5") \
        == ("payment_2024_05",)
    target = create_database("pgv_partm_view")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(main)


def test_a_merged_row_that_no_partition_accepts_is_a_conflict(ws):
    run(db(ws, "main"), "DROP TABLE payment_old")
    run(db(ws, "feature"), "INSERT INTO payment (customer_id, amount, payment_date) VALUES (1, 1, '2019-05-05')")
    ws.commit("main", "no default", "t")
    ws.commit("feature", "an old payment", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    text = "\n".join(str(c) for c in exc.value.conflicts)
    assert "fits no partition of public.payment" in text and "2019" not in text     # no row data in the message


def test_reset_reloads_and_rebuilds_partitioned_tables(ws, create_database):
    main = db(ws, "main")
    base = ws.repo.head("main")
    check = create_database("pgv_partm_base")
    ws.repo.restore(base, check)
    run(main, "UPDATE payment SET amount = amount + 1 WHERE payment_date BETWEEN '2024-01-01' AND '2024-02-15'; DELETE FROM customer "
              "WHERE id NOT IN (SELECT customer_id FROM payment)")
    assert ws.reset_to("main", base).mode == "reload"
    assert full_state(main) == full_state(check)
    run(main, add_month(4) + "DROP INDEX payment_2024_01_amount; INSERT INTO payment (customer_id, amount, "
              "payment_date) VALUES (2, 2, '2024-04-04')")
    ws.commit("main", "april", "t")
    assert ws.reset_to("main", base).mode == "rebuild"
    assert full_state(main) == full_state(check)


def test_tracking_follows_a_key_change_inside_a_partition(ws, create_database):
    ws.track_enable()
    feature, main = db(ws, "feature"), db(ws, "main")
    pid, day = one(main, "SELECT payment_id, payment_date FROM payment WHERE note = 'p50'")
    run(feature, f"UPDATE payment SET payment_id = 100000 WHERE payment_id = {pid}")       # same partition
    run(main, f"UPDATE payment SET amount = 99 WHERE payment_id = {pid}")
    with connect(feature) as c:            # logged under the table's name, not the partition's
        assert c.execute("SELECT DISTINCT tbl, op FROM pgv_track.changes").fetchall() == [("payment", "U")]
    ws.commit("feature", "renumber", "t")
    ws.commit("main", "edit", "t")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge", r.note
    assert one(main, "SELECT payment_id, amount, payment_date FROM payment WHERE note = 'p50'") == (100000, 99, day)
    assert one(main, f"SELECT count(*) FROM payment WHERE payment_id = {pid}") == (0,)


def test_a_key_change_that_moves_a_row_to_another_partition_is_a_delete_and_an_insert(ws):
    """PostgreSQL runs such an UPDATE as a DELETE from one partition and an INSERT into another, and fires
    no UPDATE row trigger: tracking cannot follow it (a documented limit), so a merge sees what comparison
    sees and reports the conflict instead of guessing."""
    ws.track_enable()
    feature, main = db(ws, "feature"), db(ws, "main")
    pid = one(main, "SELECT payment_id FROM payment WHERE note = 'p50'")[0]          # in payment_2024_02
    run(feature, f"UPDATE payment SET payment_date = '2024-03-10' WHERE payment_id = {pid}")
    with connect(feature) as c:
        assert c.execute("SELECT op FROM pgv_track.changes ORDER BY seq").fetchall() == [("D",), ("I",)]
    run(main, f"UPDATE payment SET amount = 99 WHERE payment_id = {pid}")
    ws.commit("feature", "moved", "t")
    ws.commit("main", "edit", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert "delete/modify" in [c.kind for c in exc.value.conflicts]


def test_partitions_with_overlapping_bounds_from_two_branches_are_a_conflict(ws):
    run(db(ws, "main"), add_month(4))
    run(db(ws, "feature"), "CREATE TABLE payment_q2 PARTITION OF payment FOR VALUES FROM ('2024-04-01') TO "
                           "('2024-07-01'); ALTER TABLE payment_q2 ADD FOREIGN KEY (customer_id) REFERENCES customer")
    ws.commit("main", "april", "t")
    ws.commit("feature", "q2", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    text = "\n".join(str(c) for c in exc.value.conflicts)
    assert "payment_q2" in text and "overlap" in text, text
