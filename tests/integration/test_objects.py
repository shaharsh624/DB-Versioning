"""Schema objects (Phase 4c, decision 49): functions, procedures, views, materialized views,
triggers, row-level security, policies and comments restore and BEHAVE the same.

"Behave the same" is checked with probes: the same queries, calls and inserts run on the
source and on the restored database must give the same answers.
"""
from __future__ import annotations

import pytest

from pgv.core.diff import commit_side
from pgv.core.restorer import restore
from pgv.core.schema_diff import schema_diff
from pgv.core.verify import verify_commit
from pgv.errors import UnsupportedSchemaError
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import publish, run, take

OBJECTS = r"""
CREATE DOMAIN amount AS numeric(10,2) CHECK (VALUE >= 0);
CREATE FUNCTION with_tax(p numeric) RETURNS numeric LANGUAGE sql IMMUTABLE AS $$ SELECT round(p * 1.25, 2) $$;
CREATE FUNCTION half(a amount) RETURNS numeric LANGUAGE sql AS $$ SELECT a / 2 $$;
CREATE TABLE product (id serial PRIMARY KEY, name text NOT NULL, price numeric(10,2) NOT NULL,
                      gross numeric(10,2) DEFAULT 0 CHECK (gross >= 0), owner text DEFAULT current_user,
                      CHECK (with_tax(price) >= price));
CREATE TABLE audit (id serial PRIMARY KEY, product_id int, action text);
CREATE FUNCTION product_count() RETURNS bigint LANGUAGE sql STABLE AS $$ SELECT count(*) FROM product $$;
CREATE FUNCTION fill_gross() RETURNS trigger LANGUAGE plpgsql AS
  $$ BEGIN NEW.gross := with_tax(NEW.price); RETURN NEW; END $$;
CREATE FUNCTION log_insert() RETURNS trigger LANGUAGE plpgsql AS
  $$ BEGIN INSERT INTO audit (product_id, action) VALUES (NEW.id, 'insert'); RETURN NEW; END $$;
CREATE FUNCTION shout() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN NEW.name := upper(NEW.name); RETURN NEW; END $$;
INSERT INTO product (name, price) SELECT 'p' || i, i FROM generate_series(1, 50) i;
CREATE TRIGGER a_fill BEFORE INSERT OR UPDATE ON product FOR EACH ROW EXECUTE FUNCTION fill_gross();
CREATE TRIGGER b_log AFTER INSERT ON product FOR EACH ROW EXECUTE FUNCTION log_insert();
CREATE TRIGGER c_shout BEFORE INSERT ON product FOR EACH ROW EXECUTE FUNCTION shout();
ALTER TABLE product DISABLE TRIGGER c_shout;
INSERT INTO product (name, price) VALUES ('late', 10);
CREATE VIEW cheap AS SELECT id, name, price, gross FROM product WHERE price < 20;
CREATE VIEW cheap_named WITH (security_barrier = true) AS SELECT name FROM cheap WHERE name LIKE 'p%'
  WITH LOCAL CHECK OPTION;
CREATE MATERIALIZED VIEW totals AS SELECT count(*) AS n, sum(gross) AS g FROM cheap;
CREATE UNIQUE INDEX totals_n ON totals (n);
CREATE MATERIALIZED VIEW later AS SELECT 1 AS x WITH NO DATA;
CREATE FUNCTION cheap_count() RETURNS bigint LANGUAGE sql STABLE BEGIN ATOMIC SELECT count(*) FROM cheap; END;
CREATE PROCEDURE bump(p int) LANGUAGE plpgsql AS $$ BEGIN UPDATE product SET price = price + p WHERE id = 1; END $$;
ALTER TABLE product ENABLE ROW LEVEL SECURITY;
CREATE POLICY own ON product USING (owner = current_user) WITH CHECK (price >= 0);
COMMENT ON TABLE product IS 'things we sell';
COMMENT ON COLUMN product.gross IS 'price with tax';
COMMENT ON VIEW cheap IS 'under 20';
COMMENT ON FUNCTION with_tax(numeric) IS 'adds 25%';
COMMENT ON TRIGGER b_log ON product IS 'audit';
COMMENT ON POLICY own ON product IS 'mine';
COMMENT ON DOMAIN amount IS 'not negative';
COMMENT ON CONSTRAINT product_gross_check ON product IS 'never negative';
COMMENT ON INDEX totals_n IS 'one row';
"""

PROBES = [
    "SELECT with_tax(10), half(4), cheap_count(), product_count()",
    "SELECT name FROM cheap_named ORDER BY 1",
    "SELECT n, g FROM totals",
    "SELECT relname, relispopulated FROM pg_class WHERE relkind = 'm' ORDER BY 1",
    "SELECT tgname, tgenabled FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1",
    "SELECT policyname, permissive, cmd, roles, qual, with_check FROM pg_policies",
    "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'product'",
    "SELECT obj_description('product'::regclass), col_description('product'::regclass, 4), "
    "obj_description('cheap'::regclass), obj_description('totals_n'::regclass)",
    "SELECT count(*) FROM pg_description",              # every comment in the database, wherever it hangs
    "SELECT reloptions FROM pg_class WHERE relname = 'cheap_named'",
]
# probes that CHANGE data: triggers must behave the same after the restore
ACTIONS = [
    "INSERT INTO product (name, price) VALUES ('new', 3) RETURNING name, gross",
    "SELECT count(*), max(product_id) FROM audit",
    "CALL bump(5)",
    "SELECT price, gross FROM product WHERE id = 1",
    "REFRESH MATERIALIZED VIEW totals",
    "SELECT n, g FROM totals",
]


def answers(dsn: str, queries: list[str]) -> list:
    out = []
    with connect(dsn) as c:
        for q in queries:
            cur = c.execute(q)
            out.append(cur.fetchall() if cur.description else None)
        c.commit()
    return out


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


@pytest.fixture
def src(create_database):
    dsn = create_database("pgv_obj")
    run(dsn, OBJECTS)
    return dsn


def test_objects_restore_and_behave_the_same(src, store, create_database):
    r1 = take(src, store)
    kinds = sorted({o.kind for o in r1.schema.objects.values()})
    assert kinds == ["comment", "function", "materialized view", "matview index", "policy", "row security",
                     "trigger", "view"]
    c1 = publish(store, r1)
    target = create_database("pgv_obj_t")
    with connect(target) as c:
        restore(store, c1, c)                     # verifies data, sequences AND the re-captured schema
    # triggers did not fire while loading: no extra audit rows, no recomputed or upper-cased values
    assert full_state(target) == full_state(src)
    assert answers(target, PROBES) == answers(src, PROBES)
    assert verify_commit(store, c1).ok
    assert take(target, store, parent=r1.manifest).objects_written == 0    # nothing to commit after a restore
    assert answers(target, ACTIONS) == answers(src, ACTIONS)              # triggers, procedures behave alike


def test_a_changed_view_shows_in_the_diff_and_unpopulated_matviews_stay_empty(src, store, create_database):
    r1 = take(src, store)
    run(src, "CREATE OR REPLACE VIEW cheap AS SELECT id, name, price, gross FROM product WHERE price < 30")
    r2 = take(src, store, parent=r1.manifest)
    changes = [(c.what, c.name, c.change) for c in schema_diff(r1.schema, r2.schema)]
    assert changes == [("view", "cheap", "changed")]
    target = create_database("pgv_obj_t2")
    with connect(target) as c:
        restore(store, publish(store, r2), c)
        assert c.execute("SELECT relispopulated FROM pg_class WHERE relname = 'later'").fetchone() == (False,)
        assert c.execute("SELECT count(*) FROM cheap").fetchone() == (30,)


def test_a_policy_that_would_hide_rows_from_pgv_is_refused_not_obeyed(create_database, store):
    dsn = create_database("pgv_rls")
    run(dsn, "CREATE TABLE secret (id int PRIMARY KEY, v text); INSERT INTO secret VALUES (1, 'a'), (2, 'b');"
             "ALTER TABLE secret ENABLE ROW LEVEL SECURITY; ALTER TABLE secret FORCE ROW LEVEL SECURITY;"
             "CREATE POLICY only_one ON secret USING (id = 1)")
    with pytest.raises(UnsupportedSchemaError, match="row-level security"):
        take(dsn, store)                          # without the pin it would silently commit 1 of 2 rows
