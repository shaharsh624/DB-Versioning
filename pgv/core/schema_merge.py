"""Three-way schema merge, object by object (decision 30).

For every object (enum, sequence, table; inside a table: each column, each
constraint, each index, the primary-key column) with versions base / ours /
theirs, where "absent" is also a version:

    ours == theirs        -> that version (both did the same, or nothing)
    ours == base          -> theirs   (only theirs changed it, added it or removed it)
    theirs == base        -> ours
    otherwise             -> CONFLICT (both changed it, differently)

So disjoint changes combine (ours adds a column to staff, theirs adds an index
to patent) and only real disagreements stop the merge.  A table added on both
sides with different definitions is a conflict; with identical ones it is fine.

Column ORDER: ours' order, then columns only theirs added, in theirs' order.
Whether the merged schema is also VALID as a whole (theirs added a foreign key
to a column ours dropped, say) is checked by PostgreSQL itself when the merge
result is built in the scratch database (step D); such a failure is reported as
a schema conflict too.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, TypeVar

from pgv.postgres.objects import KINDS
from pgv.postgres.schema import (
    Column, Extension, GeneratedColumn, Partition, Schema, Table, order_extensions, order_partitions,
)

T = TypeVar("T")
_ABSENT: Any = None


@dataclass(frozen=True, order=True)
class SchemaConflict:
    what: str           # enum | sequence | table | column | constraint | index | primary key | schema
    name: str
    detail: str

    def __str__(self) -> str:
        return f"{self.what} {self.name}: {self.detail}"


def _describe(v: object) -> str:
    if v is None:
        return "removed"
    if isinstance(v, Column):
        return f"{v.type}{' NOT NULL' if v.not_null else ''}{f' DEFAULT {v.default}' if v.default else ''}" \
               f"{f' IDENTITY {v.identity}' if v.identity else ''}"
    if isinstance(v, GeneratedColumn):
        return f"{v.type} GENERATED ALWAYS AS ({v.expression}) {v.kind.upper()}{' NOT NULL' if v.not_null else ''}"
    if isinstance(v, Extension):
        return f"version {v.version} in schema {v.schema}"
    if isinstance(v, Partition):
        return f"of {v.parent} {v.bound}" + (f" PARTITION BY {v.partition_by}" if v.partition_by else "")
    for attr in ("definition", "labels"):
        if hasattr(v, attr):
            return str(getattr(v, attr))
    return str(v)


def _three_way(base: T | None, ours: T | None, theirs: T | None) -> tuple[T | None, bool]:
    """(result, conflict?)"""
    if ours == theirs:
        return ours, False
    if ours == base:
        return theirs, False
    if theirs == base:
        return ours, False
    return None, True


def _merge_keyed(base: dict[str, T], ours: dict[str, T], theirs: dict[str, T], what: str, prefix: str,
                 conflicts: list[SchemaConflict]) -> dict[str, T]:
    out: dict[str, T] = {}
    for name in sorted(set(base) | set(ours) | set(theirs)):
        b, o, t = base.get(name), ours.get(name), theirs.get(name)
        result, clash = _three_way(b, o, t)
        if clash:
            conflicts.append(SchemaConflict(what, prefix + name, f"changed differently on both sides "
                                            f"(ours: {_describe(o)}; theirs: {_describe(t)})"))
        elif result is not None:
            out[name] = result
    return out


def _merge_table(b: Table, o: Table, t: Table, conflicts: list[SchemaConflict]) -> Table | None:
    name = b.name
    before = len(conflicts)
    cols = _merge_keyed({c.name: c for c in b.columns}, {c.name: c for c in o.columns},
                        {c.name: c for c in t.columns}, "column", f"{name}.", conflicts)
    pk, clash = _three_way((b.pk, b.key_source), (o.pk, o.key_source), (t.pk, t.key_source))
    if clash:
        conflicts.append(SchemaConflict("primary key", name, f"ours uses {o.pk}, theirs uses {t.pk}"))
    pk, source = pk if pk is not None else (o.pk, o.key_source)
    cons = _merge_keyed({c.name: c for c in b.constraints}, {c.name: c for c in o.constraints},
                        {c.name: c for c in t.constraints}, "constraint", f"{name}.", conflicts)
    idx = _merge_keyed({i.name: i for i in b.indexes}, {i.name: i for i in o.indexes},
                       {i.name: i for i in t.indexes}, "index", f"{name}.", conflicts)
    # generated columns (decision 70): compared WITHOUT their position, which shifts whenever the other side
    # adds or drops a column; the merged position comes from the column order below
    def gen(tb: Table) -> dict[str, GeneratedColumn]:
        return {g.name: replace(g, position=0) for g in tb.generated}
    gens = _merge_keyed(gen(b), gen(o), gen(t), "generated column", f"{name}.", conflicts)
    # decision 72: the partitioning rule as one value, each partition as a whole object, by name
    partition_by, clash = _three_way(b.partition_by, o.partition_by, t.partition_by)
    if clash:
        conflicts.append(SchemaConflict("partitioning", name, f"ours: {o.partition_by}; theirs: {t.partition_by}"))
    parts = _merge_keyed({p.name: p for p in b.partitions}, {p.name: p for p in o.partitions},
                         {p.name: p for p in t.partitions}, "partition", f"{name}.", conflicts)
    if len(conflicts) > before:
        return None
    if set(cols) & set(gens):
        conflicts.append(SchemaConflict("column", name, f"{sorted(set(cols) & set(gens))} became a generated "
                                                        f"column on one side and stayed a data column on the other"))
        return None
    merged = {**cols, **gens}
    ours_order = [c.name for c in o.column_order()]
    order = [n for n in ours_order if n in merged] + \
            [c.name for c in t.column_order() if c.name in merged and c.name not in set(ours_order)]
    if not set(pk) <= set(cols):
        conflicts.append(SchemaConflict("primary key", name, f"the merged table lacks a column of its key {pk!r}"))
        return None
    tree = order_partitions(name, parts.values()) if partition_by is not None else ()
    if len(tree) != len(parts) or (parts and partition_by is None):
        orphans = sorted(set(parts) - {p.name for p in tree})
        conflicts.append(SchemaConflict("partition", name, f"{orphans or sorted(parts)}: their parent is gone, or is "
                                                           f"no longer partitioned, in the merged schema"))
        return None
    return Table(name, (), pk, tuple(cons[k] for k in sorted(cons)), tuple(idx[k] for k in sorted(idx)),
                 source, (), partition_by, tree).with_column_order([merged[n] for n in order])


def merge_schemas(base: Schema, ours: Schema, theirs: Schema) -> tuple[Schema | None, list[SchemaConflict]]:
    """The merged schema, or None plus the list of conflicts."""
    conflicts: list[SchemaConflict] = []
    if not (base.name == ours.name == theirs.name):
        return None, [SchemaConflict("schema", ours.name, f"the three versions are of different schemas "
                                     f"({base.name!r}, {ours.name!r}, {theirs.name!r})")]
    # decision 71: an extension is one item; both adding the same version is fine, different versions conflict
    extensions = _merge_keyed(base.extensions, ours.extensions, theirs.extensions, "extension", "", conflicts)
    enums = _merge_keyed(base.enums, ours.enums, theirs.enums, "enum", "", conflicts)
    seqs = _merge_keyed(base.sequences, ours.sequences, theirs.sequences, "sequence", "", conflicts)
    domains = _merge_keyed(base.domains, ours.domains, theirs.domains, "domain", "", conflicts)
    objects = {}
    for kind in KINDS:                       # each function, view, trigger... as a whole (decision 49)
        def of(s: Schema) -> dict:
            return {o.name: o for o in s.objects.values() if o.kind == kind}
        for o in _merge_keyed(of(base), of(ours), of(theirs), kind, "", conflicts).values():
            objects[o.key] = o
    tables: dict[str, Table] = {}
    for name in sorted(set(base.tables) | set(ours.tables) | set(theirs.tables)):
        b, o, t = base.tables.get(name), ours.tables.get(name), theirs.tables.get(name)
        if b is not None and o is not None and t is not None:
            merged = _merge_table(b, o, t, conflicts)
            if merged is not None:
                tables[name] = merged
            continue
        result, clash = _three_way(b, o, t)       # added or removed somewhere: compare whole tables
        if clash:
            how = ("added on both sides with different definitions" if b is None else
                   "removed on one side and changed on the other")
            conflicts.append(SchemaConflict("table", name, how))
        elif result is not None:
            tables[name] = result
    # something an object needs was removed by the other side (only checked once everything
    # else merged: an object left out because IT conflicts is not "removed")
    for o in (objects.values() if not conflicts else ()):
        for d in o.depends:
            kind, _, name = d.partition(":")
            if (name not in tables) if kind == "table" else (d not in objects):
                conflicts.append(SchemaConflict(o.kind, o.name, f"depends on {kind} {name}, which the merge "
                                                                f"removes"))
    if conflicts:
        return None, sorted(conflicts)
    # creation order: ours' order, then theirs' additions (a domain is based on an EARLIER one)
    order = [n for n in ours.domains if n in domains] + [n for n in theirs.domains if n in domains
                                                           and n not in ours.domains]
    return Schema(ours.name, enums, seqs, tables, {n: domains[n] for n in order}, dict(sorted(objects.items())),
                  order_extensions(extensions)), []
