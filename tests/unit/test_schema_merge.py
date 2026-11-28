"""Three-way schema merge rules (Phase 3 step B), on hand-built schemas."""
from __future__ import annotations

from dataclasses import replace

from pgv.core.schema_merge import merge_schemas
from pgv.postgres.schema import Column, Constraint, Index, Schema, Sequence, Table


def col(name, type_="integer", not_null=False, default=None, identity=None):
    return Column(name, type_, not_null, default, identity)


def table(name, *cols, cons=(), idx=(), pk="id"):
    return Table(name, (col("id", not_null=True),) + tuple(cols), pk,
                 (Constraint(f"{name}_pkey", "p", "PRIMARY KEY (id)"),) + tuple(cons), tuple(idx))


SEQ = Sequence("s", "bigint", 1, 1, 1, 2 ** 63 - 1, 1, False, None, False)
BASE = Schema("public", {"mood": ("sad", "ok")}, {"s": SEQ},
              {"staff": table("staff", col("name", "text")), "patent": table("patent", col("title", "text"))})


def with_table(s: Schema, t: Table) -> Schema:
    return replace(s, tables={**s.tables, t.name: t})


def without_table(s: Schema, name: str) -> Schema:
    return replace(s, tables={k: v for k, v in s.tables.items() if k != name})


def test_no_changes_and_one_sided_changes():
    assert merge_schemas(BASE, BASE, BASE) == (BASE, [])
    theirs = with_table(BASE, table("staff", col("name", "text"), col("age")))
    assert merge_schemas(BASE, BASE, theirs) == (theirs, [])
    assert merge_schemas(BASE, theirs, BASE) == (theirs, [])


def test_disjoint_changes_combine():
    ours = with_table(BASE, table("staff", col("name", "text"), col("email", "text")))
    theirs = with_table(BASE, table("patent", col("title", "text"), idx=(Index("p_t", "CREATE INDEX p_t ON public.patent USING btree (title)"),)))
    theirs = replace(theirs, enums={**theirs.enums, "tier": ("a", "b")})
    merged, conflicts = merge_schemas(BASE, ours, theirs)
    assert conflicts == []
    assert [c.name for c in merged.tables["staff"].columns] == ["id", "name", "email"]
    assert [i.name for i in merged.tables["patent"].indexes] == ["p_t"]
    assert set(merged.enums) == {"mood", "tier"}


def test_both_add_columns_to_the_same_table():
    ours = with_table(BASE, table("staff", col("name", "text"), col("email", "text")))
    theirs = with_table(BASE, table("staff", col("name", "text"), col("age"), col("city", "text")))
    merged, conflicts = merge_schemas(BASE, ours, theirs)
    assert conflicts == []
    assert [c.name for c in merged.tables["staff"].columns] == ["id", "name", "email", "age", "city"]


def test_the_same_change_on_both_sides_is_not_a_conflict():
    both = with_table(BASE, table("staff", col("name", "varchar(80)")))
    assert merge_schemas(BASE, both, both) == (both, [])


def test_conflicting_changes():
    ours = with_table(BASE, table("staff", col("name", "varchar(50)")))
    theirs = with_table(BASE, table("staff", col("name", "varchar(80)")))
    merged, conflicts = merge_schemas(BASE, ours, theirs)
    assert merged is None
    assert [(c.what, c.name) for c in conflicts] == [("column", "staff.name")]
    assert "varchar(50)" in conflicts[0].detail and "varchar(80)" in conflicts[0].detail


def test_removed_on_one_side_changed_on_the_other():
    ours = without_table(BASE, "patent")
    theirs = with_table(BASE, table("patent", col("title", "text"), col("year")))
    merged, conflicts = merge_schemas(BASE, ours, theirs)
    assert merged is None and conflicts[0].what == "table" and "removed on one side" in conflicts[0].detail
    # removed on one side, untouched on the other: removed
    assert "patent" not in merge_schemas(BASE, ours, BASE)[0].tables
    # a column removed by ours and retyped by theirs
    ours = with_table(BASE, table("staff"))
    theirs = with_table(BASE, table("staff", col("name", "varchar(9)")))
    assert [c.name for c in merge_schemas(BASE, ours, theirs)[1]] == ["staff.name"]


def test_tables_added_on_both_sides():
    t1 = table("audit", col("what", "text"))
    same = with_table(BASE, t1)
    assert merge_schemas(BASE, same, same)[0].tables["audit"] == t1
    other = with_table(BASE, table("audit", col("what", "varchar(10)")))
    merged, conflicts = merge_schemas(BASE, same, other)
    assert merged is None and "added on both sides" in conflicts[0].detail


def test_enum_sequence_constraint_and_primary_key_conflicts():
    ours = replace(BASE, enums={"mood": ("sad", "ok", "great")}, sequences={"s": replace(SEQ, increment=2)})
    theirs = replace(BASE, enums={"mood": ("sad", "ok", "meh")}, sequences={"s": replace(SEQ, increment=3)})
    _, conflicts = merge_schemas(BASE, ours, theirs)
    assert {(c.what, c.name) for c in conflicts} == {("enum", "mood"), ("sequence", "s")}
    chk = lambda d: Constraint("staff_age_check", "c", d)  # noqa: E731
    ours = with_table(BASE, table("staff", col("name", "text"), cons=(chk("CHECK ((id > 0))"),)))
    theirs = with_table(BASE, table("staff", col("name", "text"), cons=(chk("CHECK ((id > 1))"),)))
    assert [c.what for c in merge_schemas(BASE, ours, theirs)[1]] == ["constraint"]
    ours = with_table(BASE, table("staff", col("name", "text"), col("code", not_null=True), pk="code"))
    theirs = with_table(BASE, table("staff", col("name", "text"), col("code", not_null=True), col("x")))
    assert [c.what for c in merge_schemas(BASE, ours, theirs)[1]] == []          # pk changed on one side only
    theirs2 = with_table(BASE, table("staff", col("name", "text"), col("code", not_null=True), pk="name"))
    assert "primary key" in [c.what for c in merge_schemas(BASE, ours, theirs2)[1]]
