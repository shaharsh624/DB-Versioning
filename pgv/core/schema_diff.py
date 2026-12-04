"""Schema diff: what changed between two captured schemas (decision 24).

Objects are matched by NAME.  Two snapshots cannot tell a rename from a drop
plus an add, so a renamed table or column is reported as removed + added (and
the report says so).  The result is a readable list of changes, not an SQL
migration script.
"""
from __future__ import annotations

from dataclasses import dataclass, fields

from pgv.postgres.objects import KINDS
from pgv.postgres.schema import Column, GeneratedColumn, Schema, Sequence, Table

RENAME_NOTE = ("renames cannot be detected from two snapshots: a renamed table or column "
               "appears as removed + added")


@dataclass(frozen=True, order=True)
class SchemaChange:
    what: str          # enum | sequence | table | column | constraint | index | primary key | column order
    name: str          # e.g. "staff", "staff.email", "staff.staff_pkey"
    change: str        # added | removed | changed
    detail: str = ""

    def __str__(self) -> str:
        sign = {"added": "+", "removed": "-", "changed": "~"}[self.change]
        return f"{sign} {self.what} {self.name}" + (f": {self.detail}" if self.detail else "")


def _field_changes(old: object, new: object, skip: tuple[str, ...] = ("name",)) -> list[str]:
    out = []
    for f in fields(old):                         # type: ignore[arg-type]
        if f.name in skip:
            continue
        a, b = getattr(old, f.name), getattr(new, f.name)
        if a != b:
            out.append(f"{f.name} {a!r} -> {b!r}")
    return out


def _keyed(old: dict, new: dict, what: str, prefix: str, out: list[SchemaChange], compare) -> None:
    for name in sorted(set(old) - set(new)):
        out.append(SchemaChange(what, prefix + name, "removed"))
    for name in sorted(set(new) - set(old)):
        out.append(SchemaChange(what, prefix + name, "added"))
    for name in sorted(set(old) & set(new)):
        detail = compare(old[name], new[name])
        if detail:
            out.append(SchemaChange(what, prefix + name, "changed", detail))


def _seq_detail(a: Sequence, b: Sequence) -> str:
    return "; ".join(_field_changes(a, b))


def _col_detail(a: Column, b: Column) -> str:
    return "; ".join(_field_changes(a, b))


def _generated_detail(a: GeneratedColumn, b: GeneratedColumn) -> str:
    return "; ".join(_field_changes(a, b, skip=("name", "position")))     # a move shows as a column-order change


def _table_changes(a: Table, b: Table, out: list[SchemaChange]) -> None:
    t = a.name
    _keyed({c.name: c for c in a.columns}, {c.name: c for c in b.columns}, "column", f"{t}.", out, _col_detail)
    _keyed({g.name: g for g in a.generated}, {g.name: g for g in b.generated}, "generated column", f"{t}.", out,
           _generated_detail)
    names_a, names_b = [c.name for c in a.column_order()], [c.name for c in b.column_order()]
    common_a = [n for n in names_a if n in set(names_b)]
    common_b = [n for n in names_b if n in set(names_a)]
    if common_a != common_b:
        out.append(SchemaChange("column order", t, "changed", f"{common_a} -> {common_b}"))
    if a.pk != b.pk:
        out.append(SchemaChange("primary key", t, "changed",
                                f"{a.pk} -> {b.pk} (record identities do not carry over to a new key column)"))
    elif a.key_source != b.key_source:
        out.append(SchemaChange("primary key", t, "changed", f"identified by {a.key_source or 'its primary key'}"
                                                             f" -> {b.key_source or 'its primary key'}"))
    _keyed({c.name: c for c in a.constraints}, {c.name: c for c in b.constraints}, "constraint", f"{t}.", out,
           lambda x, y: "" if (x.kind, x.definition) == (y.kind, y.definition)
           else f"{x.definition} -> {y.definition}")
    _keyed({i.name: i for i in a.indexes}, {i.name: i for i in b.indexes}, "index", f"{t}.", out,
           lambda x, y: "" if x.definition == y.definition else f"{x.definition} -> {y.definition}")
    if a.partition_by != b.partition_by:              # decision 72
        out.append(SchemaChange("partitioning", t, "changed", f"{a.partition_by or 'none'} -> {b.partition_by or 'none'}"))
    _keyed({p.name: p for p in a.partitions}, {p.name: p for p in b.partitions}, "partition", f"{t}.", out,
           lambda x, y: "; ".join(_field_changes(x, y)))


def _domain_text(d) -> str:
    return " ".join([d.base_type] + ([f"DEFAULT {d.default}"] if d.default else []) + (["NOT NULL"] if d.not_null
                    else []) + [f"{n} {c}" for n, c in d.checks])


def schema_diff(old: Schema, new: Schema) -> list[SchemaChange]:
    """Every difference from `old` to `new`, sorted, deterministic."""
    out: list[SchemaChange] = []
    if old.name != new.name:
        out.append(SchemaChange("schema", old.name, "changed", f"name {old.name!r} -> {new.name!r}"))
    _keyed(old.extensions, new.extensions, "extension", "", out,       # decision 71
           lambda a, b: "; ".join(_field_changes(a, b)))
    _keyed(old.enums, new.enums, "enum", "", out,
           lambda a, b: "" if a == b else f"labels {list(a)} -> {list(b)}")
    _keyed(old.domains, new.domains, "domain", "", out,
           lambda a, b: "" if a == b else f"{_domain_text(a)} -> {_domain_text(b)}")
    _keyed(old.sequences, new.sequences, "sequence", "", out, _seq_detail)
    for kind in KINDS:                       # functions, views, triggers...: compared as whole definitions
        _keyed({o.name: o for o in old.objects.values() if o.kind == kind},
               {o.name: o for o in new.objects.values() if o.kind == kind}, kind, "", out,
               lambda a, b: "" if a == b else "definition changed")
    for name in sorted(set(old.tables) - set(new.tables)):
        out.append(SchemaChange("table", name, "removed"))
    for name in sorted(set(new.tables) - set(old.tables)):
        out.append(SchemaChange("table", name, "added"))
    for name in sorted(set(old.tables) & set(new.tables)):
        _table_changes(old.tables[name], new.tables[name], out)
    return out
