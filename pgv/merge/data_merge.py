"""Three-way merge of row data, done in IDENTITY space.

Rows are matched by record UUID and compared in their logical form (foreign
keys expressed as references to record UUIDs, primary keys ignored), so
colliding or remapped integers can never fool the comparison.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from pgv.errors import SchemaMismatchError
from pgv.identity.logical import LogicalRow, Ref, fk_key, logical_rows, validate_supported
from pgv.identity.model import Snapshot


@dataclass(frozen=True)
class Conflict:
    table: str
    record: UUID
    kind: str      # "add/add" | "delete/modify" | "modify/modify" | "dangling reference"
    detail: str


@dataclass
class MergeOutcome:
    merged: dict[str, dict[UUID, LogicalRow]] = field(default_factory=dict)
    conflicts: list[Conflict] = field(default_factory=list)


def _merge_row(b: LogicalRow | None, o: LogicalRow | None, t: LogicalRow | None):
    """Returns (row_or_None, conflict_kind_or_None, detail)."""
    if o == t:
        return o, None, ""
    if b is None:
        if o is None:
            return t, None, ""
        if t is None:
            return o, None, ""
        return None, "add/add", "the same new record was created differently on both sides"
    if o == b:
        return t, None, ""
    if t == b:
        return o, None, ""
    if o is None or t is None:
        return None, "delete/modify", "deleted on one side and modified on the other"
    changed_o = {k for k in o if o[k] != b.get(k)}
    changed_t = {k for k in t if t[k] != b.get(k)}
    clash = sorted(k for k in changed_o & changed_t if o[k] != t[k])
    if clash:
        return None, "modify/modify", f"both sides changed {clash} to different values"
    merged = dict(b)
    merged.update({k: o[k] for k in changed_o})
    merged.update({k: t[k] for k in changed_t})
    return merged, None, ""


def three_way_merge(base: Snapshot, ours: Snapshot, theirs: Snapshot) -> MergeOutcome:
    if not (base.meta == ours.meta == theirs.meta):
        raise SchemaMismatchError("schemas differ between base/ours/theirs; schema merge is not part of E3")
    for snap in (base, ours, theirs):
        validate_supported(snap)

    out = MergeOutcome()
    for table in base.meta:
        b, o, t = (logical_rows(s, table) for s in (base, ours, theirs))
        rows: dict[UUID, LogicalRow] = {}
        for u in sorted(set(b) | set(o) | set(t), key=str):
            row, kind, detail = _merge_row(b.get(u), o.get(u), t.get(u))
            if kind:
                out.conflicts.append(Conflict(table, u, kind, detail))
            elif row is not None:
                rows[u] = row
        out.merged[table] = rows

    # A merged row must not point at a record that no longer exists.  A record
    # that is itself in conflict is excluded from `merged`, but pointing at it
    # is not a second problem: the root conflict is already reported.
    in_conflict = {(c.table, c.record) for c in out.conflicts}
    for table, meta in base.meta.items():
        for u, row in out.merged[table].items():
            for fk in meta.foreign_keys:
                ref = row[fk_key(fk.name)]
                if (isinstance(ref, Ref) and ref.uuid not in out.merged[fk.ref_key]
                        and (fk.ref_key, ref.uuid) not in in_conflict):
                    out.conflicts.append(Conflict(
                        table, u, "dangling reference",
                        f"{fk.name} points to a record in {fk.ref_key} that is deleted or in conflict"))
    return out
