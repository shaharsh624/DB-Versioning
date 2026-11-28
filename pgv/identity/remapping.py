"""Turning a merged identity-space result back into real table numbers.

Policy (context.md 3 / 12.8):
  * a record keeps the number it has on the OURS side;
  * a record that exists only on THEIRS keeps its number if that number is
    free, otherwise it gets a NEW number from the sequence;
  * foreign keys are then written from record UUIDs, so only references to
    remapped records change; references to unchanged records stay as they are
    (never a blind replacement of one integer by another);
  * each sequence ends at GREATEST(ours, theirs, highest key in use).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from uuid import UUID

from pgv.errors import DataIntegrityError, KeyAllocationError, SchemaMismatchError, UnsupportedConstraintError
from pgv.identity.logical import LogicalRow, Ref, fk_key
from pgv.identity.model import PK, Record, SeqState, Snapshot


@dataclass(frozen=True)
class Remap:
    record: UUID
    old_pk: PK
    new_pk: PK


@dataclass
class RemapReport:
    remapped: dict[str, list[Remap]] = field(default_factory=dict)


def materialize(ours: Snapshot, theirs: Snapshot,
                merged: dict[str, dict[UUID, LogicalRow]]) -> tuple[Snapshot, RemapReport]:
    if ours.meta != theirs.meta or ours.sequences.keys() != theirs.sequences.keys():
        raise SchemaMismatchError("ours and theirs differ in schema or sequences")
    report = RemapReport()
    pk_of: dict[str, dict[UUID, PK]] = {}

    # One running high-water mark per SEQUENCE, shared by every table that uses
    # it, so two tables on the same sequence can never be given the same number.
    seq_high = {k: max(ours.sequences[k].high, theirs.sequences[k].high) for k in ours.sequences}

    for table, meta in ours.meta.items():
        o, t = ours.tables[table], theirs.tables[table]
        sort_key = (lambda pk: int(pk[0])) if meta.has_int_pk else (lambda pk: pk)
        assigned: dict[UUID, PK] = {}
        taken: set[PK] = set()
        for u in merged[table]:
            if u in o:
                assigned[u] = o[u].pk
                taken.add(o[u].pk)
        colliding: list[UUID] = []
        for u in sorted((u for u in merged[table] if u not in o), key=lambda u: sort_key(t[u].pk)):
            if t[u].pk in taken:
                colliding.append(u)
            else:
                assigned[u] = t[u].pk
                taken.add(t[u].pk)

        seq_key = f"{meta.pk_sequence[0]}.{meta.pk_sequence[1]}" if meta.pk_sequence else None
        high = seq_high[seq_key] if seq_key else 0
        if meta.has_int_pk:
            high = max([high] + [int(p[0]) for p in taken])
        for u in colliding:
            if not meta.has_int_pk or seq_key is None:
                raise KeyAllocationError(
                    f"{table}: primary key {t[u].pk} collides but no new value can be allocated "
                    f"(needs a single integer key owned by, or defaulting to, a sequence)")
            if ours.sequences[seq_key].increment != 1 or theirs.sequences[seq_key].increment != 1:
                raise KeyAllocationError(f"{table}: sequence {seq_key} has an increment other than 1")
            high += 1
            while (str(high),) in taken:
                high += 1
            new: PK = (str(high),)
            assigned[u] = new
            taken.add(new)
            report.remapped.setdefault(table, []).append(Remap(u, t[u].pk, new))
        if seq_key:
            seq_high[seq_key] = high
        pk_of[table] = assigned

    sequences: dict[str, SeqState] = {}
    for key, o_seq in ours.sequences.items():
        t_seq, high = theirs.sequences[key], seq_high[key]
        if o_seq.increment != 1 or t_seq.increment != 1:
            if o_seq != t_seq:
                raise UnsupportedConstraintError(
                    f"sequence {key} has an increment other than 1 and differs between the branches; "
                    f"no safe merged value can be chosen")
            sequences[key] = o_seq
        elif not o_seq.is_called and not t_seq.is_called and high == max(o_seq.high, t_seq.high):
            sequences[key] = o_seq            # unused on both sides: keep the exact initial state
        else:
            sequences[key] = SeqState(high, True)

    tables: dict[str, dict[UUID, Record]] = {}
    for table, meta in ours.meta.items():
        fk_cols = {c for fk in meta.foreign_keys for c in fk.columns}
        out: dict[UUID, Record] = {}
        for u, row in merged[table].items():
            cells: dict[str, str | None] = dict(zip(meta.pk_columns, pk_of[table][u]))
            for c in meta.columns:
                if c.name not in meta.pk_columns and c.name not in fk_cols:
                    cells[c.name] = row[c.name]  # type: ignore[assignment]
            for fk in meta.foreign_keys:
                ref = row[fk_key(fk.name)]
                if ref is None:
                    vals: tuple[str | None, ...] = (None,) * len(fk.columns)
                else:
                    assert isinstance(ref, Ref)
                    try:
                        vals = pk_of[fk.ref_key][ref.uuid]
                    except KeyError:
                        raise DataIntegrityError(f"{table}: reference to a record missing from {fk.ref_key}") from None
                for col, v in zip(fk.columns, vals):
                    if col in cells and cells[col] != v:
                        raise DataIntegrityError(f"{table}.{col} is set by two foreign keys to different values")
                    cells[col] = v
            out[u] = Record(u, pk_of[table][u], tuple(cells[c.name] for c in meta.columns))
        tables[table] = out
    return Snapshot(ours.meta, tables, sequences), report
