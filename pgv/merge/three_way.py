"""Three-way DATA merge on chunks, in identity space (Phase 3 step C, decisions 8, 9, 28).

Input: the base, ours and theirs commits (as diff.Side) and the merged schema S
(schema_merge).  Output: a MergePlan that streams every row of the merged
database, plus conflicts, renumberings and the merged sequence states.  Step D
loads the plan into a scratch database, validates it and captures it.

How the work stays proportional to what CHANGED:
  * "changed on a side" is found like the diff: chunks with the same hash in
    base and side are skipped unread; only differing chunks are decoded;
  * rows that changed on NEITHER side are never parsed: they are streamed
    straight from ours' chunks (ours keeps its numbers, so their foreign keys
    are already right);
  * changed rows are held in memory (they ARE the merge); above `limit` the
    merge stops with DiffTooLargeError.

The rules (Phase 0, proved in E3/E4/E5):
  * rows are compared in LOGICAL form: the primary key is ignored and every
    foreign-key value is replaced by the record UUID of the row it points to.
    "staff_id = 8" on ours and on theirs are equal only if both 8s are the same
    person.  Finding that UUID reads the one chunk that holds key 8 (cached);
  * changed on one side -> that side; on both -> column by column (different
    columns, or the same new value: fine; otherwise modify/modify); deleted on
    one side and changed on the other -> delete/modify; added on both with
    different content -> add/add;
  * numbering: a record keeps its ours number; a theirs-only record keeps its
    number if ours does not use it, else it gets the next value of the key's
    sequence (one running counter per sequence, decision 12); a collision on a
    key without a sequence is a "cannot allocate" conflict;
  * foreign keys are then written back as integers from the target record's
    FINAL number: only references to renumbered records change;
  * sequences end at GREATEST(ours, theirs, highest number handed out).

Refused (decision 35): foreign keys that are not a single column referencing
the referenced table's primary key, and tables whose key has no integer type.
"""
from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass, field
from uuid import UUID

from pgv.core.chunks import decode_chunk
from pgv.core.diff import DEFAULT_DIFF_ROW_LIMIT, Side
from pgv.core.manifest import ChunkRef, SequenceState, TableEntry
from pgv.errors import DiffTooLargeError, PgvError
from pgv.postgres.rawcopy import split_fields
from pgv.postgres.schema import Schema
from pgv.storage.object_store import ObjectKind, ObjectStore


class MergeRefusedError(PgvError):
    """The merge cannot be attempted at all (unsupported schema or state)."""


class _Absent:
    """A column this version of the row does not have (schema changed)."""

    def __repr__(self) -> str:
        return "ABSENT"


ABSENT = _Absent()
_LATER = object()               # "look this reference up in the scan of ours" (keys can be negative: no -1)
Field = bytes | None            # raw COPY text of one value (still escaped); None = SQL NULL


@dataclass(frozen=True, eq=False)
class Ref:
    """A foreign-key value in identity space: 'points at record `uuid` of `table`'.
    Equality ignores where the value was read (`hint`), only WHO is pointed at."""
    table: str
    uuid: UUID | None            # None: no such record on that side (should not happen in a valid commit)
    hint: int                    # the integer as stored on the side it came from
    side: str                    # "base" | "ours" | "theirs"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Ref) and (self.table, self.uuid) == (other.table, other.uuid) \
            and (self.uuid is not None or self.hint == other.hint)

    def __hash__(self) -> int:
        return hash((self.table, self.uuid))


Logical = dict[str, object]     # column -> Field | Ref | ABSENT   (primary key excluded)


@dataclass(frozen=True)
class MergeConflict:
    kind: str           # modify/modify | delete/modify | add/add | dangling reference | cannot allocate key | table
    table: str
    record: UUID | None
    detail: str
    ours_key: int | None = None
    theirs_key: int | None = None
    columns: tuple[str, ...] = ()

    def __str__(self) -> str:
        keys = f" (ours key {self.ours_key}, theirs key {self.theirs_key})" if self.record else ""
        cols = f" columns {list(self.columns)}" if self.columns else ""
        return f"{self.kind}: {self.table}{keys}{cols}: {self.detail}"


@dataclass(frozen=True)
class Remap:
    table: str
    record: UUID
    theirs_key: int
    new_key: int


@dataclass
class TablePlan:
    name: str                                   # qualified
    columns: tuple[str, ...]                    # merged schema's order
    pk: str
    ours_entry: TableEntry | None
    skip: set[UUID] = field(default_factory=set)   # ours rows NOT to stream unchanged
    rows: list[tuple[UUID, int, dict[str, Field | _Absent]]] = field(default_factory=list)


@dataclass
class MergePlan:
    schema: Schema
    ours_store: ObjectStore
    tables: dict[str, TablePlan] = field(default_factory=dict)
    sequences: dict[str, SequenceState] = field(default_factory=dict)
    conflicts: list[MergeConflict] = field(default_factory=list)
    remaps: list[Remap] = field(default_factory=list)
    new_records: dict[str, dict[int, UUID]] = field(default_factory=dict)   # table -> key -> uuid, keys not in ours
    changed_rows: int = 0

    def batches(self, table: str) -> Iterator[tuple[tuple[str, ...], Iterator[tuple[UUID, int, bytes]]]]:
        """(columns, rows) groups for COPY; every row is (uuid, key, line).
        Rows missing a column are grouped without it, so PostgreSQL fills in
        the column's DEFAULT when loading."""
        tp = self.tables[table]
        if tp.ours_entry is not None and tp.ours_entry.chunks:
            present = tuple(c for c in tp.columns if c in tp.ours_entry.columns)
            yield present, self._ours_rows(tp, present)
        groups: dict[tuple[str, ...], list[tuple[UUID, int, bytes]]] = {}
        for u, k, fields in tp.rows:
            cols = tuple(c for c in tp.columns if fields[c] is not ABSENT)
            line = b"\t".join(b"\\N" if fields[c] is None else fields[c] for c in cols) + b"\n"  # type: ignore[misc]
            groups.setdefault(cols, []).append((u, k, line))
        for cols, rows in groups.items():
            yield cols, iter(rows)

    def _ours_rows(self, tp: TablePlan, present: tuple[str, ...]) -> Iterator[tuple[UUID, int, bytes]]:
        entry = tp.ours_entry
        assert entry is not None
        same = present == entry.columns
        idx = [entry.columns.index(c) for c in present]
        for ref in entry.chunks:
            chunk = decode_chunk(self.ours_store.get(ref.hash, ObjectKind.CHUNK))
            for u, k, line in zip(chunk.uuids, chunk.keys, chunk.lines()):
                if u in tp.skip:
                    continue
                if same:
                    yield u, k, line
                else:
                    f = line[:-1].split(b"\t")
                    yield u, k, b"\t".join(f[i] for i in idx) + b"\n"


# -- reading sides -------------------------------------------------------------------

class _Index:
    """Key -> record lookups on one side, one decoded chunk at a time (LRU cached)."""

    def __init__(self, side: Side | None, cache: int = 64) -> None:
        self.side = side
        self._cache: OrderedDict[str, dict[int, tuple[UUID, bytes]]] = OrderedDict()
        self._size = cache
        self._buckets: dict[str, dict[int, ChunkRef]] = {}       # one small dict per table

    def entry(self, table: str) -> TableEntry | None:
        return self.side.manifest.tables.get(table) if self.side else None

    def _chunk(self, ref: ChunkRef) -> dict[int, tuple[UUID, bytes]]:
        hit = self._cache.get(ref.hash)
        if hit is None:
            c = decode_chunk(self.side.store.get(ref.hash, ObjectKind.CHUNK))  # type: ignore[union-attr]
            hit = {k: (u, line) for u, k, line in zip(c.uuids, c.keys, c.lines())}
            self._cache[ref.hash] = hit
            if len(self._cache) > self._size:
                self._cache.popitem(last=False)
        else:
            self._cache.move_to_end(ref.hash)
        return hit

    def uuid_at(self, table: str, key: int) -> UUID | None:
        e = self.entry(table)
        if e is None or e.width is None:
            return None
        buckets = self._buckets.get(table)
        if buckets is None:
            buckets = self._buckets[table] = {c.bucket: c for c in e.chunks}
        ref = buckets.get(key // e.width)
        if ref is None:
            return None
        hit = self._chunk(ref).get(key)
        return hit[0] if hit else None

    def max_key(self, table: str) -> int | None:
        e = self.entry(table)
        if e is None or not e.chunks:
            return None
        return max(self._chunk(e.chunks[-1]))


def _rows_of(refs: list[ChunkRef], store: ObjectStore, columns: tuple[str, ...]) -> dict[UUID, tuple[int, dict[str, Field]]]:
    out: dict[UUID, tuple[int, dict[str, Field]]] = {}
    for ref in refs:
        c = decode_chunk(store.get(ref.hash, ObjectKind.CHUNK))
        for u, k, line in zip(c.uuids, c.keys, c.lines()):
            out[u] = (k, dict(zip(columns, split_fields(line))))
    return out


def _changes(eb: TableEntry | None, ex: TableEntry | None, base: Side, side: Side):
    """uuid -> (base row or None, side row or None) for every record that differs."""
    if ex is None and eb is None:
        return {}
    if eb is None:
        return {u: (None, r) for u, r in _rows_of(list(ex.chunks), side.store, ex.columns).items()}  # type: ignore[union-attr]
    if ex is None:
        return {u: (r, None) for u, r in _rows_of(list(eb.chunks), base.store, eb.columns).items()}
    hb, hx = {c.hash for c in eb.chunks}, {c.hash for c in ex.chunks}
    db = [c for c in eb.chunks if c.hash not in hx]
    dx = [c for c in ex.chunks if c.hash not in hb]
    rb, rx = _rows_of(db, base.store, eb.columns), _rows_of(dx, side.store, ex.columns)
    # A record cannot sit in a shared chunk on one side and a differing chunk on the other: a shared
    # chunk holds the same records on both sides, and a record appears only once per commit.
    out = {}
    for u in rb.keys() | rx.keys():
        b, x = rb.get(u), rx.get(u)
        if b is not None and x is not None and b == x:
            continue
        out[u] = (b, x)
    return out


# -- schema facts ------------------------------------------------------------------------

_IDENT = r'(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)'
_FK_RE = re.compile(rf"^FOREIGN KEY \(({_IDENT}(?:, {_IDENT})*)\) REFERENCES ({_IDENT})\(({_IDENT}(?:, {_IDENT})*)\)")
_NEXTVAL_RE = re.compile(r"^nextval\('((?:[^']|'')+)'::regclass\)$")


def _unquote(ident: str) -> str:
    return ident[1:-1].replace('""', '"') if ident.startswith('"') else ident


def _split_idents(text: str) -> list[str]:
    return [_unquote(m.group(0)) for m in re.finditer(_IDENT, text)]


def foreign_keys(schema: Schema) -> dict[str, dict[str, str]]:
    """qualified table -> {fk column: referenced qualified table}; refuses unsupported FKs."""
    out: dict[str, dict[str, str]] = {}
    problems = []
    for t in schema.tables.values():
        cols: dict[str, str] = {}
        for c in t.constraints:
            if c.kind != "f":
                continue
            m = _FK_RE.match(c.definition)
            if not m:
                problems.append(f"{t.name}.{c.name}: cannot read the foreign key definition")
                continue
            local, ref_table, ref_cols = _split_idents(m.group(1)), _unquote(m.group(2)), _split_idents(m.group(3))
            target = schema.tables.get(ref_table)
            if len(local) != 1 or target is None or ref_cols != [target.pk]:
                problems.append(f"{t.name}.{c.name} does not reference the primary key of another versioned table "
                                f"with a single column")
                continue
            if local[0] == t.pk:
                problems.append(f"{t.name}.{c.name}: a primary key that is also a foreign key is not supported")
                continue
            cols[local[0]] = schema.qualified(ref_table)
        out[schema.qualified(t.name)] = cols
    if problems:
        raise MergeRefusedError("merge supports only foreign keys from one column to another table's primary key: "
                                + "; ".join(problems))
    return out


def key_sequences(schema: Schema) -> dict[str, str | None]:
    """qualified table -> qualified sequence that hands out its key numbers (or None)."""
    out: dict[str, str | None] = {}
    for t in schema.tables.values():
        seq = None
        for s in schema.sequences.values():
            if s.owned_by == (t.name, t.pk):
                seq = s.name
        pk_col = next(c for c in t.columns if c.name == t.pk)
        if seq is None and pk_col.default:
            m = _NEXTVAL_RE.match(pk_col.default)
            if m:
                name = m.group(1).replace("''", "'")
                name = name.split(".", 1)[1] if name.startswith(f"{schema.name}.") else name
                name = _unquote(name)
                seq = name if name in schema.sequences else None
        out[schema.qualified(t.name)] = schema.qualified(seq) if seq else None
    return out


# -- the merge ---------------------------------------------------------------------------

def _high(s: SequenceState | None) -> int:
    if s is None:
        return 0
    return s.last_value if s.is_called else s.last_value - 1


def plan_merge(base: Side, ours: Side, theirs: Side, schema: Schema, *, prefer: str | None = None,
               limit: int = DEFAULT_DIFF_ROW_LIMIT) -> MergePlan:
    if prefer not in (None, "ours", "theirs"):
        raise ValueError("prefer must be None, 'ours' or 'theirs'")
    fks = foreign_keys(schema)
    seq_of = key_sequences(schema)
    idx = {"base": _Index(base), "ours": _Index(ours), "theirs": _Index(theirs)}
    plan = MergePlan(schema, ours.store)
    pk_of = {schema.qualified(t.name): t.pk for t in schema.tables.values()}

    def logical(table: str, side: str, row: tuple[int, dict[str, Field]] | None) -> Logical | None:
        if row is None:
            return None
        _, fields = row
        out: Logical = {}
        for col in schema.tables[table.split(".", 1)[1]].columns:
            if col.name == pk_of[table]:
                continue
            v = fields.get(col.name, ABSENT)
            ref_table = fks[table].get(col.name)
            if ref_table is not None and v is not ABSENT and v is not None:
                k = int(v)                                          # type: ignore[arg-type]
                v = Ref(ref_table, idx[side].uuid_at(ref_table, k), k, side)
            out[col.name] = v
        return out

    # ---- pass 1: decide every changed record --------------------------------------
    decided: dict[str, dict[UUID, tuple[Logical, str, int]]] = {}       # table -> uuid -> (row, key side, key)
    deleted: dict[str, set[UUID]] = {}
    in_ours: dict[str, set[UUID]] = {}
    for t in schema.tables.values():
        q = schema.qualified(t.name)
        eb, eo, et = (idx[s].entry(q) for s in ("base", "ours", "theirs"))
        co, ct = _changes(eb, eo, base, ours), _changes(eb, et, base, theirs)
        plan.changed_rows += len(co) + len(ct)
        if plan.changed_rows > limit:
            raise DiffTooLargeError(f"the merge would hold more than {limit} changed rows in memory "
                                    f"(stopped at {q}); raise the limit")
        tp = TablePlan(q, tuple(c.name for c in t.columns), t.pk, eo)
        plan.tables[q] = tp
        decided[q], deleted[q], in_ours[q] = {}, set(), set()
        for u in co.keys() | ct.keys():
            b_row = (co.get(u) or ct.get(u))[0]                   # type: ignore[index]
            o_row = co[u][1] if u in co else b_row
            t_row = ct[u][1] if u in ct else b_row
            b, o, th = logical(q, "base", b_row), logical(q, "ours", o_row), logical(q, "theirs", t_row)
            tp.skip.add(u)
            if o_row is not None:
                in_ours[q].add(u)
            row, kind, cols = _merge_row(b, o, th)
            if kind and prefer:
                row, kind = (o if prefer == "ours" else th), None
            if kind:
                plan.conflicts.append(MergeConflict(kind, q, u, _detail(kind), o_row[0] if o_row else None,
                                                    t_row[0] if t_row else None, cols))
                continue
            if row is None:
                if b_row is not None:
                    deleted[q].add(u)
                continue
            if o_row is not None:
                decided[q][u] = (row, "ours", o_row[0])
            else:
                key_row = t_row if t_row is not None else b_row
                decided[q][u] = (row, "theirs", key_row[0])        # type: ignore[index]
    # tables that exist only on one side of the merge but whose data changed on the other
    for q in (set(ours.manifest.tables) | set(theirs.manifest.tables)) - set(plan.tables):
        for side in ("ours", "theirs"):
            changed = _changes(idx["base"].entry(q), idx[side].entry(q), base, ours if side == "ours" else theirs)
            if changed and idx[side].entry(q) is not None and idx["base"].entry(q) is not None:
                plan.conflicts.append(MergeConflict("table", q, None, f"the table was removed on one side but its "
                                                                      f"rows changed on the {side} side"))

    # ---- pass 2: numbers for records that ours does not have -------------------------
    seq_high = {n: max(_high(ours.manifest.sequences.get(n)), _high(theirs.manifest.sequences.get(n)))
                for n in (schema.qualified(s) for s in schema.sequences)}
    final_key: dict[str, dict[UUID, int]] = {q: {u: k for u, (_, side, k) in rows.items() if side == "ours"}
                                             for q, rows in decided.items()}
    # Tables whose keys come from ONE sequence form one group: a number that sequence handed out is
    # unique across ALL of them, so a collision is checked, and new numbers drawn, per group (decision 12).
    groups: dict[object, list[str]] = {}
    for q in decided:
        groups.setdefault(seq_of[q] or ("no sequence", q), []).append(q)
    for group, tables in groups.items():
        seq = seq_of[tables[0]]
        taken: set[int] = set()
        colliding: list[tuple[str, int, UUID]] = []
        incoming = sorted((k, q, u) for q in tables for u, (_, side, k) in decided[q].items() if side == "theirs")
        for k, q, u in incoming:
            used_by_ours = False
            for q2 in tables:
                other = idx["ours"].uuid_at(q2, k)
                if other is not None and other not in deleted[q2]:
                    used_by_ours = True
            if used_by_ours or k in taken:
                colliding.append((q, k, u))
            else:
                final_key[q][u] = k
                taken.add(k)
        if not colliding:
            continue
        inc = next((s.increment for s in schema.sequences.values() if schema.qualified(s.name) == seq), 1)
        if seq is None or inc != 1:
            for q, k, u in colliding:
                plan.conflicts.append(MergeConflict(
                    "cannot allocate key", q, u, f"key {k} is used by another record and "
                    + ("the key has no sequence to draw a new number from" if seq is None
                       else f"sequence {seq} does not count in steps of 1"), None, k))
                decided[q].pop(u)
            continue
        high = max([seq_high.get(seq, 0)] + [idx["ours"].max_key(q2) or 0 for q2 in tables] + list(taken))
        for q, k, u in colliding:
            high += 1
            final_key[q][u] = high
            plan.remaps.append(Remap(q, u, k, high))
        seq_high[seq] = high

    # ---- pass 3: references -> final numbers -------------------------------------------
    pending: dict[str, set[UUID]] = {}

    def resolve(ref: Ref):
        fk = final_key.get(ref.table, {})
        if ref.uuid in fk:
            return fk[ref.uuid]
        if ref.uuid is None or ref.uuid in deleted.get(ref.table, set()):
            return None
        if ref.side == "ours" or idx["ours"].uuid_at(ref.table, ref.hint) == ref.uuid:
            return ref.hint
        pending.setdefault(ref.table, set()).add(ref.uuid)
        return _LATER                                             # resolved after the scan below

    for q, rows in decided.items():
        for row, _, _ in rows.values():
            for v in row.values():
                if isinstance(v, Ref):
                    resolve(v)
    scanned: dict[str, dict[UUID, int]] = {}
    for q, wanted in pending.items():                             # renumbered in an earlier merge: scan ours once
        found: dict[UUID, int] = {}
        e = idx["ours"].entry(q)
        for ref in (e.chunks if e else ()):
            c = decode_chunk(ours.store.get(ref.hash, ObjectKind.CHUNK))
            for u, k in zip(c.uuids, c.keys):
                if u in wanted:
                    found[u] = k
        scanned[q] = found

    for q, rows in decided.items():
        tp = plan.tables[q]
        for u, (row, _, _) in rows.items():
            if u not in final_key[q]:
                continue
            fields: dict[str, Field | _Absent] = {tp.pk: str(final_key[q][u]).encode()}
            dangling = []
            for col, v in row.items():
                if isinstance(v, Ref):
                    k = resolve(v)
                    if k is _LATER:
                        k = scanned.get(v.table, {}).get(v.uuid)  # type: ignore[arg-type]
                    if k is None:
                        dangling.append(col)
                        continue
                    fields[col] = str(k).encode()
                else:
                    fields[col] = v                               # type: ignore[assignment]
            if dangling:
                plan.conflicts.append(MergeConflict("dangling reference", q, u,
                                                    "points at a record that the merge deletes",
                                                    final_key[q].get(u), None, tuple(dangling)))
                continue
            tp.rows.append((u, final_key[q][u], fields))
            if u not in in_ours[q]:
                plan.new_records.setdefault(q, {})[final_key[q][u]] = u

    # ---- sequences --------------------------------------------------------------------
    for s in schema.sequences:
        n = schema.qualified(s)
        o, t = ours.manifest.sequences.get(n), theirs.manifest.sequences.get(n)
        if o is None or t is None:
            plan.sequences[n] = o or t or SequenceState(schema.sequences[s].start, False)
            continue
        high = max(seq_high.get(n, 0), _high(o), _high(t))
        if schema.sequences[s].increment != 1:
            if o != t:
                plan.conflicts.append(MergeConflict("cannot allocate key", n, None,
                                                    "sequence does not count in steps of 1 and differs between "
                                                    "the branches; no safe merged value"))
            plan.sequences[n] = o
        elif not o.is_called and not t.is_called and high == max(_high(o), _high(t)):
            plan.sequences[n] = o                                   # unused on both sides: keep exactly
        else:
            plan.sequences[n] = SequenceState(high, True)
    plan.conflicts.sort(key=lambda c: (c.table, c.kind, str(c.record)))
    return plan


def _detail(kind: str) -> str:
    return {"modify/modify": "both sides changed the same columns to different values",
            "delete/modify": "deleted on one side and changed on the other",
            "add/add": "the same new record was created differently on both sides"}[kind]


def _merge_row(b: Logical | None, o: Logical | None, t: Logical | None):
    """(merged row or None, conflict kind or None, conflicting columns)."""
    if o == t:
        return o, None, ()
    if b is None:
        if o is None:
            return t, None, ()
        if t is None:
            return o, None, ()
        return None, "add/add", ()
    if o == b:
        return t, None, ()
    if t == b:
        return o, None, ()
    if o is None or t is None:
        return None, "delete/modify", ()
    merged: Logical = {}
    clash = []
    for col in o.keys() | t.keys() | b.keys():
        bv, ov, tv = b.get(col, ABSENT), o.get(col, ABSENT), t.get(col, ABSENT)
        if ov == tv:
            merged[col] = ov
        elif ov == bv:
            merged[col] = tv
        elif tv == bv:
            merged[col] = ov
        else:
            clash.append(col)
    if clash:
        return None, "modify/modify", tuple(sorted(clash))
    return merged, None, ()
