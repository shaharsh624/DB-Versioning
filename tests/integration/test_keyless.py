"""Tables without a primary key, identified by a chosen UNIQUE constraint (Phase 4f, decision 55,
with the user's amendment: warn whenever that constraint is later removed or changed)."""
from __future__ import annotations

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import load_commit
from pgv.core.worktrees import Workspace, database_name_for
from pgv.errors import RepositoryError, UnsupportedSchemaError
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.postgres.connection import connect
from pgv.postgres.schema import capture_schema, encode_schema
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import identities, run

SCHEMA = """
CREATE TABLE stock (sku text NOT NULL, warehouse text NOT NULL, qty int NOT NULL, note text,
                    CONSTRAINT stock_sku_wh UNIQUE (sku, warehouse),
                    CONSTRAINT stock_note_u UNIQUE (note));
INSERT INTO stock SELECT 'sku' || i, 'W' || (i % 3), i, NULL FROM generate_series(1, 500) i;
"""


@pytest.fixture
def setup(create_database, tmp_path):
    source = create_database("pgv_kl")
    run(source, SCHEMA)
    meta = MetadataStore(create_database("pgv_kl_meta"))
    return meta, LocalObjectStore(tmp_path / "o"), source


def init(setup):
    meta, store, source = setup
    with pytest.raises(UnsupportedSchemaError) as exc:
        Repository.init(meta, store, "kl", source)
    return exc.value


def test_a_table_without_a_primary_key_is_refused_with_its_usable_constraints(setup):
    exc = init(setup)
    [problem] = exc.problems
    assert "table stock: has no primary key" in problem and "pgv key set stock CONSTRAINT" in problem
    assert "stock_sku_wh" in problem and "stock_note_u" not in problem          # note allows NULL: not usable


@pytest.fixture
def repo(setup, create_database, databases, tmp_path):
    """A repository whose first commit was made after choosing the key (`init` refuses the table,
    so the choice is made on a repository created around a table that gets its key later)."""
    meta, store, source = setup
    run(source, "ALTER TABLE stock ADD COLUMN tmp_id serial PRIMARY KEY")       # versionable for init
    r = Repository.init(meta, store, "kl", source)[0]
    r.commit(source, "with a temporary key", "t")
    run(source, "ALTER TABLE stock DROP COLUMN tmp_id")                         # now key-less again
    return r, source


def test_choosing_a_key_is_validated(repo):
    r, source = repo
    with pytest.raises(RepositoryError, match="allows NULL"):
        r.choose_key(source, "stock", "stock_note_u")
    with pytest.raises(RepositoryError, match="no UNIQUE constraint named"):
        r.choose_key(source, "stock", "nope")
    with pytest.raises(RepositoryError, match="no table"):
        r.choose_key(source, "missing", "stock_sku_wh")


def test_a_chosen_key_versions_the_table_and_keeps_identities(repo, create_database):
    r, source = repo
    with pytest.raises(UnsupportedSchemaError, match="has no primary key"):
        r.commit(source, "not chosen yet", "t")
    assert r.choose_key(source, "stock", "stock_sku_wh") == ("sku", "warehouse")
    c1 = r.commit(source, "keyed by sku+warehouse", "t").commit
    schema = load_commit(r.store, c1).schema
    assert schema.tables["stock"].key_source == "stock_sku_wh" and schema.tables["stock"].pk == ("sku", "warehouse")
    run(source, "UPDATE stock SET qty = -1 WHERE sku = 'sku7'")
    c2 = r.commit(source, "one row", "t")
    assert c2.tables["public.stock"].updated == 1 and c2.tables["public.stock"].inserted == 0
    m1, m2 = load_commit(r.store, c1).manifest, load_commit(r.store, c2.commit).manifest
    assert identities(r.store, m1, "public.stock") == identities(r.store, m2, "public.stock")
    target = create_database("pgv_kl_t")
    r.restore(c2.commit, target)
    assert full_state(target) == full_state(source) and r.verify(c2.commit).ok


def test_a_removed_or_changed_constraint_warns_and_duplicates_are_refused(repo):
    r, source = repo
    r.choose_key(source, "stock", "stock_sku_wh")
    r.commit(source, "keyed", "t")
    run(source, "ALTER TABLE stock DROP CONSTRAINT stock_sku_wh; UPDATE stock SET qty = 0 WHERE sku = 'sku1'")
    st = r.status(source)
    assert any("stock_sku_wh chosen as its versioning key was removed" in w for w in st.warnings)
    c = r.commit(source, "constraint gone, data still unique", "t")
    assert any("was removed" in w for w in c.warnings)                          # warned on every commit
    run(source, "ALTER TABLE stock ADD CONSTRAINT stock_sku_wh UNIQUE (sku)")   # same name, other columns
    c = r.commit(source, "changed", "t", allow_empty=True)
    assert any("now covers (sku)" in w for w in c.warnings)
    run(source, "ALTER TABLE stock DROP CONSTRAINT stock_sku_wh; INSERT INTO stock VALUES ('sku2', 'W2', 1, NULL)")
    with pytest.raises(UnsupportedSchemaError, match="two rows now share a key"):
        r.commit(source, "duplicate", "t")                                     # never guess which is which
    run(source, "DELETE FROM stock WHERE sku = 'sku2' AND qty = 1 AND warehouse = 'W2' AND note IS NULL "
                "AND ctid = (SELECT max(ctid) FROM stock WHERE sku = 'sku2' AND warehouse = 'W2');"
                "ALTER TABLE stock ADD CONSTRAINT stock_sku_wh UNIQUE (sku, warehouse)")
    c = r.commit(source, "restored", "t", allow_empty=True)
    assert not any("stock_sku_wh" in w for w in c.warnings)


def test_gaining_a_primary_key_is_reported(repo):
    r, source = repo
    r.choose_key(source, "stock", "stock_sku_wh")
    r.commit(source, "keyed", "t")
    run(source, "ALTER TABLE stock ADD PRIMARY KEY (sku, warehouse)")
    c = r.commit(source, "now a real key", "t")
    assert any("has a primary key now" in w for w in c.warnings)
    assert load_commit(r.store, c.commit).schema.tables["stock"].key_source is None


def test_schemas_without_chosen_keys_keep_their_exact_bytes(create_database):
    with connect(create_database()) as c:
        c.execute("CREATE TABLE t (id int PRIMARY KEY)")
        c.commit()
        assert b"key_source" not in encode_schema(capture_schema(c).schema)


def test_key_less_tables_merge_by_their_chosen_key(repo, databases):
    r, source = repo
    r.choose_key(source, "stock", "stock_sku_wh")
    head = r.commit(source, "keyed", "t").commit
    r.meta.set_worktree_base(r.id, "main", None, head)       # the commits above did not go through a workspace
    ws = Workspace(r, ADMIN_DSN)
    databases.created.append(database_name_for("kl", "feature"))
    ws.checkout("feature", create=True, from_ref="main")
    feature = ws.dsn(ws.worktree("feature"))
    run(source, "UPDATE stock SET qty = 1000 WHERE sku = 'sku10'; INSERT INTO stock VALUES ('new', 'W0', 1, NULL)")
    run(feature, "UPDATE stock SET note = 'counted' WHERE sku = 'sku20'; INSERT INTO stock VALUES ('new', 'W0', 2, NULL)")
    ws.commit("main", "a", "t")
    ws.commit("feature", "b", "t")
    with pytest.raises(MergeConflictsError) as exc:                  # the same natural key, made twice
        merge_into(ws, "main", "feature", author="t")
    assert [c.kind for c in exc.value.conflicts] == ["key collision"]
    r2 = merge_into(ws, "main", "feature", author="t", prefer="theirs")
    assert r2.kind == "merge" and r2.worktree_updated, r2.note
    with connect(source) as c:
        assert c.execute("SELECT qty FROM stock WHERE sku = 'sku10'").fetchone() == (1000,)
        assert c.execute("SELECT note FROM stock WHERE sku = 'sku20'").fetchone() == ("counted",)
        assert c.execute("SELECT qty FROM stock WHERE sku = 'new'").fetchone() == (2,)
    with psycopg.connect(ADMIN_DSN) as c:
        for (name,) in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'kl\\_merge\\_%'").fetchall():
            ws._drop(name)
