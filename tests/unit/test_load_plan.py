"""Load-order planning: parents first, cycles broken only where they must be."""
from pgv.postgres.catalog import ColumnInfo, ForeignKey, TableMeta
from pgv.postgres.restore import plan_load


def table(name: str, *refs: tuple[str, str]) -> TableMeta:
    col = ColumnInfo("id", "int4", "int4", "b", False, None, None, True, False)
    fks = tuple(ForeignKey(fk, ("x",), "public", ref, ("id",), "a", "a") for fk, ref in refs)
    return TableMeta("public", name, (col,), ("id",), fks, None)


def metas(*tables: TableMeta) -> dict[str, TableMeta]:
    return {t.key: t for t in tables}


def test_plain_parent_child_order_and_nothing_broken():
    plan = plan_load(metas(table("child", ("c_fk", "parent")), table("parent")))
    assert plan.order == ["public.parent", "public.child"] and plan.broken == []


def test_self_reference_is_not_a_cycle():
    plan = plan_load(metas(table("tree", ("t_fk", "tree"))))
    assert plan.order == ["public.tree"] and plan.broken == []


def test_two_table_cycle_breaks_both_edges_and_keeps_outsiders_in_order():
    plan = plan_load(metas(table("a", ("a_fk", "b")), table("b", ("b_fk", "a")),
                           table("c", ("c_fk", "a")), table("root")))
    assert {(k, fk.name) for k, fk in plan.broken} == {("public.a", "a_fk"), ("public.b", "b_fk")}
    assert plan.order.index("public.a") < plan.order.index("public.c")      # c still waits for a
    assert set(plan.order) == {"public.a", "public.b", "public.c", "public.root"}
