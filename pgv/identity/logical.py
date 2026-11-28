"""The 'logical view' of rows used for comparing and merging.

A physical row says "staff_id = 8".  Whether that 8 is the same person on two
branches is exactly what we cannot know from the number.  The logical view
replaces every foreign-key value by a reference to the parent row's record
UUID, and drops the primary key.  Two logical rows are equal when they hold
the same data pointing at the same logical records, no matter which integers
they happen to have today.
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from pgv.errors import DataIntegrityError, UnsupportedConstraintError
from pgv.identity.model import Snapshot


@dataclass(frozen=True)
class Ref:
    uuid: UUID


LogicalRow = dict[str, "str | None | Ref"]


def fk_key(fk_name: str) -> str:
    return f"fk:{fk_name}"


def validate_supported(snapshot: Snapshot) -> None:
    for key, meta in snapshot.meta.items():
        for fk in meta.foreign_keys:
            parent = snapshot.meta.get(fk.ref_key)
            if parent is None:
                raise UnsupportedConstraintError(f"{key}.{fk.name} references {fk.ref_key}, outside the captured schema")
            if fk.ref_columns != parent.pk_columns:
                raise UnsupportedConstraintError(
                    f"{key}.{fk.name} references non-primary-key columns of {fk.ref_key}; not supported yet")
            if set(fk.columns) & set(meta.pk_columns):
                raise UnsupportedConstraintError(
                    f"{key}.{fk.name}: a primary-key column that is also a foreign key is not supported yet")


def logical_rows(snapshot: Snapshot, table: str) -> dict[UUID, LogicalRow]:
    meta = snapshot.meta[table]
    names = [c.name for c in meta.columns]
    fk_cols = {c for fk in meta.foreign_keys for c in fk.columns}
    parent_index = {fk.ref_key: {r.pk: u for u, r in snapshot.tables[fk.ref_key].items()}
                    for fk in meta.foreign_keys}
    out: dict[UUID, LogicalRow] = {}
    for u, rec in snapshot.tables[table].items():
        row: LogicalRow = {}
        for i, name in enumerate(names):
            if name not in meta.pk_columns and name not in fk_cols:
                row[name] = rec.values[i]
        for fk in meta.foreign_keys:
            vals = tuple(rec.values[names.index(c)] for c in fk.columns)
            if any(v is None for v in vals):
                row[fk_key(fk.name)] = None
                continue
            parent_uuid = parent_index[fk.ref_key].get(vals)  # type: ignore[arg-type]
            if parent_uuid is None:
                raise DataIntegrityError(f"{table}: row {rec.pk} references a missing row in {fk.ref_key}")
            row[fk_key(fk.name)] = Ref(parent_uuid)
        out[u] = row
    return out
