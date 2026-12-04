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
_REALIZE = object()             # "this reference's target changed in the merge: build its key first"
_LATER = object()               # "look this reference up in the scan of ours" (keys can be negative: no -1)
Field = bytes | None            # raw COPY text of one value (still escaped); None = SQL NULL


@dataclass(frozen=True, eq=False)
class Ref:
    """A foreign-key value in identity space: 'points at record `uuid` of `table`'.
    Equality ignores where the value was read (`hint`), only WHO is pointed at."""
    table: str
    uuid: UUID | None            # None: no such record on that side (should not happen in a valid commit)
    hint: int | bytes            # the key as stored on the side it came from (int, or key bytes)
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
    ours_key: int | bytes | None = None
    theirs_key: int | bytes | None = None
    columns: tuple[str, ...] = ()

    def __str__(self) -> str:
        keys = f" (ours key {_show(self.ours_key)}, theirs key {_show(self.theirs_key)})" if self.record else ""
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
    pk: tuple[str, ...]
    ours_entry: TableEntry | None
    skip: set[UUID] = field(default_factory=set)   # ours rows NOT to stream unchanged
    rows: list[tuple[UUID, int | bytes, dict[str, Field | _Absent]]] = field(default_factory=list)


@dataclass
class MergePlan:
    schema: Schema
    ours_store: ObjectStore
    tables: dict[str, TablePlan] = field(default_factory=dict)
    sequences: dict[str, SequenceState] = field(default_factory=dict)
    conflicts: list[MergeConflict] = field(default_factory=list)
    remaps: list[Remap] = field(default_factory=list)
    new_records: dict[str, dict[int | bytes, UUID]] = field(default_factory=dict)
    used_resolutions: set = field(default_factory=set)               # (table, record) resolutions applied
    dangling_targets: dict = field(default_factory=dict)            # (table, record) -> {(table, uuid)} pointed at   # table -> key -> uuid, keys not in ours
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

    def uuid_at(self, table: str, key) -> UUID | None:
        """Record at `key` (int, or canonical key bytes for uuid/hash keys) on this side."""
        e = self.entry(table)
        if e is None or e.width is None:
            return None
        buckets = self._buckets.get(table)
        if buckets is None:
            buckets = self._buckets[table] = {c.bucket: c for c in e.chunks}
        ref = buckets.get(e.key_spec().bucket(key))
        if ref is None:
            return None
        hit = self._chunk(ref).get(key)
        return hit[0] if hit else None

    def fields_at(self, table: str, key) -> dict[str, Field] | None:
        """The row at `key` on this side, column -> raw field."""
        e = self.entry(table)
        if self.uuid_at(table, key) is None:
            return None
        ref = self._buckets[table][e.key_spec().bucket(key)]            # type: ignore[union-attr]
        return dict(zip(e.columns, split_fields(self._chunk(ref)[key][1])))   # type: ignore[union-attr]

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


@dataclass(frozen=True)
class FK:
    name: str                      # key used in logical rows: the column, or "a,b" for a composite FK
    columns: tuple[str, ...]       # local columns, in the order of the referenced key
    target: str                    # referenced qualified table (always its primary key)


def foreign_keys(schema: Schema) -> dict[str, list[FK]]:
    """qualified table -> its foreign keys; refuses what cannot be translated by identity.

    Supported: a foreign key (one or several columns) that references the full primary key of a
    versioned table, in key order.  A column may belong to at most one foreign key.  For tables with
    an integer key, the key column may be a foreign key only when the whole key is that one reference to
    another table's integer key (decision 73): such a key follows the record it points at."""
    out: dict[str, list[FK]] = {}
    problems = []
    for t in schema.tables.values():
        fks: list[FK] = []
        used: set[str] = set()
        # decision 72: a foreign key that every partition has counts as the table's own
        for c in t.constraints + t.partition_foreign_keys():
            if c.kind != "f":
                continue
            m = _FK_RE.match(c.definition)
            if not m:
                problems.append(f"{t.name}.{c.name}: cannot read the foreign key definition")
                continue
            local, ref_table, ref_cols = _split_idents(m.group(1)), _unquote(m.group(2)), _split_idents(m.group(3))
            target = schema.tables.get(ref_table)
            if target is None or tuple(ref_cols) != target.pk:
                problems.append(f"{t.name}.{c.name} does not reference the full primary key of a versioned table")
                continue
            if used & set(local):
                problems.append(f"{t.name}.{c.name}: a column belongs to two foreign keys")
                continue
            if t.key_kind == "int" and set(local) & set(t.pk):
                # decision 73 (Pagila trial T14): a key that IS one reference (film_embedding.film_id -> film)
                # takes the referenced record's final number; it is never renumbered on its own
                if tuple(local) != t.pk or ref_table == t.name or target.key_kind != "int":
                    problems.append(f"{t.name}.{c.name}: an integer primary key that is also a foreign key is "
                                    f"supported only when the whole key is one reference to another table's "
                                    f"integer key")
                    continue
            used |= set(local)
            fks.append(FK(local[0] if len(local) == 1 else ",".join(local), tuple(local),
                          schema.qualified(ref_table)))
        out[schema.qualified(t.name)] = fks
    if problems:
        raise MergeRefusedError("merge supports foreign keys that reference another table's primary key: "
                                + "; ".join(problems))
    return out


def key_sequences(schema: Schema) -> dict[str, str | None]:
    """qualified table -> qualified sequence that hands out its key numbers (or None)."""
    out: dict[str, str | None] = {}
    for t in schema.tables.values():
        if t.key_kind != "int":                    # only integer keys are ever renumbered
            out[schema.qualified(t.name)] = None
            continue
        seq = None
        for s in schema.sequences.values():
            if s.owned_by == (t.name, t.pk[0]):
                seq = s.name
        pk_col = next(c for c in t.columns if c.name == t.pk[0])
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


class ResolutionError(MergeRefusedError):
    """A resolution that does not fit (wrong choice for its conflict, unknown conflict, an edit of a key or a
    foreign key).  Messages name tables, records and columns, never values."""


@dataclass(frozen=True)
class Resolution:
    """One person's decision for one conflict (decision 66).
    choice  ours | theirs            take that side's version (for a delete/modify: delete or keep);
            edit                     modify/modify only: `values` gives the conflicting columns' final values,
                                     as PostgreSQL text (None = NULL); PostgreSQL checks them in the scratch
                                     database before anything is published;
            drop | restore           dangling reference: delete the referring row, or bring back the record
                                     it points at (undo the other side's delete)."""
    choice: str
    values: dict[str, str | None] | None = None


RESOLVABLE = {"modify/modify": ("ours", "theirs", "edit"), "delete/modify": ("ours", "theirs"),
              "add/add": ("ours", "theirs"), "key collision": ("ours", "theirs"),
              "dangling reference": ("drop", "restore")}


def resolutions_from_json(data: object) -> dict:
    """{"resolutions": [{"table": "public.staff", "record": "<uuid>", "choice": "edit", "values": {"city": "Pune"}}]}
    -> the mapping plan_merge takes.  (The same shape the server stores, decision 66.)"""
    items = data.get("resolutions") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise ResolutionError('a resolutions file is {"resolutions": [{"table", "record", "choice", "values"?}, ...]}')
    out = {}
    for i, it in enumerate(items):
        if not isinstance(it, dict) or not {"table", "record", "choice"} <= set(it) or set(it) - {"table", "record",
                                                                                                   "choice", "values"}:
            raise ResolutionError(f"resolution {i + 1}: needs table, record and choice (and values for an edit)")
        values = it.get("values")
        if values is not None and (not isinstance(values, dict) or not all(
                isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in values.items())):
            raise ResolutionError(f"resolution {i + 1}: values are column -> text (or null)")
        out[(str(it["table"]), str(it["record"]))] = Resolution(str(it["choice"]), values)
    return out


def copy_text(value: str | None) -> bytes | None:
    """PostgreSQL text -> the field exactly as COPY writes it (backslash first, then control characters)."""
    if value is None:
        return None
    for raw, esc in (("\\", "\\\\"), ("\b", "\\b"), ("\f", "\\f"), ("\n", "\\n"), ("\r", "\\r"),
                     ("\t", "\\t"), ("\v", "\\v")):
        value = value.replace(raw, esc)
    return value.encode("utf-8")


def plan_merge(base: Side, ours: Side, theirs: Side, schema: Schema, *, prefer: str | None = None,
               limit: int = DEFAULT_DIFF_ROW_LIMIT, resolutions: dict | None = None) -> MergePlan:
    """`resolutions`: (qualified table, record uuid text) -> Resolution.  Every resolution must match a
    conflict; "restore" re-plans with the referenced records brought back."""
    resolutions = dict(resolutions or {})
    for key, res in resolutions.items():
        if res.choice not in ("ours", "theirs", "edit", "drop", "restore"):
            raise ResolutionError(f"{key[0]} record {key[1]}: unknown choice {res.choice!r}")
    undelete: frozenset = frozenset()
    used: set = set()                       # a "restore" stops being a conflict once applied: still used
    while True:
        plan = _plan(base, ours, theirs, schema, prefer, limit, resolutions, undelete)
        used |= plan.used_resolutions
        wanted = frozenset(t for k, targets in plan.dangling_targets.items()
                           if resolutions.get(k) and resolutions[k].choice == "restore" for t in targets)
        if wanted <= undelete:
            break
        undelete |= wanted
    unused = set(resolutions) - used
    if unused:
        t, r = sorted(unused)[0]
        raise ResolutionError(f"{len(unused)} resolution(s) match no conflict of this merge (first: {t} record {r}); "
                              f"the branches may have moved: look at the conflicts again")
    return plan


def _plan(base: Side, ours: Side, theirs: Side, schema: Schema, prefer, limit, resolutions: dict,
          undelete: frozenset) -> MergePlan:
    if prefer not in (None, "ours", "theirs"):
        raise ValueError("prefer must be None, 'ours' or 'theirs'")
    fks = foreign_keys(schema)
    seq_of = key_sequences(schema)
    idx = {"base": _Index(base), "ours": _Index(ours), "theirs": _Index(theirs)}
    plan = MergePlan(schema, ours.store)
    tbl = {schema.qualified(t.name): t for t in schema.tables.values()}
    kinds = {q: t.key_kind for q, t in tbl.items()}
    # decision 73: tables whose integer key IS a reference (film_embedding.film_id -> film).  Such a key gets
    # no number of its own: it is the final number of the record it points at, found like any reference.
    follows = {q: fk for q in tbl for fk in fks[q] if kinds[q] == "int" and fk.columns == tbl[q].pk}

    def logical(table: str, side: str, row) -> Logical | None:
        """The row as the merge compares it: an integer key is left out (it may be renumbered) and
        every foreign key becomes the identity of the record it points at."""
        if row is None:
            return None
        _, fields = row
        t = tbl[table]
        out: Logical = {}
        in_fk = {c: fk for fk in fks[table] for c in fk.columns}
        for col in t.columns:
            if t.key_kind == "int" and col.name == t.pk[0]:
                continue
            if col.name in in_fk:
                continue
            out[col.name] = fields.get(col.name, ABSENT)
        for fk in fks[table]:
            vals = [fields.get(c, ABSENT) for c in fk.columns]
            if any(v is None or v is ABSENT for v in vals):
                for c, v in zip(fk.columns, vals):           # a NULL (or missing) reference: plain values
                    out[c] = v
                continue
            key = int(vals[0]) if kinds[fk.target] == "int" else b"\t".join(vals)   # type: ignore[arg-type]
            out[fk.name] = Ref(fk.target, idx[side].uuid_at(fk.target, key), key, side)
        return out

    # ---- pass 1: decide every changed record --------------------------------------
    decided: dict[str, dict[UUID, tuple[Logical, str, object]]] = {}    # table -> uuid -> (row, key side, key)
    ours_key: dict[str, dict[UUID, object]] = {}                        # table -> uuid -> its key on ours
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
        ours_key[q] = {}
        for u in co.keys() | ct.keys():
            b_row = (co.get(u) or ct.get(u))[0]                   # type: ignore[index]
            o_row = co[u][1] if u in co else b_row
            t_row = ct[u][1] if u in ct else b_row
            b, o, th = logical(q, "base", b_row), logical(q, "ours", o_row), logical(q, "theirs", t_row)
            tp.skip.add(u)
            if o_row is not None:
                in_ours[q].add(u)
            row, kind, cols = _merge_row(b, o, th)
            res = resolutions.get((q, str(u))) if kind else None
            if kind and res:
                row, kind = _apply(q, u, kind, res, b, o, th, cols, t), None
                plan.used_resolutions.add((q, str(u)))
            elif kind and prefer:
                row, kind = (o if prefer == "ours" else th), None
            if kind:
                plan.conflicts.append(MergeConflict(kind, q, u, _detail(kind), o_row[0] if o_row else None,
                                                    t_row[0] if t_row else None, cols))
                continue
            if row is None and b_row is not None and (q, u) in undelete:
                row = o if o is not None else th if th is not None else b      # "restore": undo the delete
            if row is None:
                if b_row is not None:
                    deleted[q].add(u)
                continue
            if o_row is not None:
                ours_key[q][u] = o_row[0]
                bk, ok_, tk = (b_row[0] if b_row else None), o_row[0], (t_row[0] if t_row else None)
                if t.key_kind == "int" and q not in follows and bk is not None and tk is not None and tk != bk:
                    # an integer key is not part of the compared row, so merge the KEY itself three ways.
                    # (Only identity tracking, decision 50, can tell that a record's key changed.)
                    if ok_ == bk:
                        decided[q][u] = (row, "theirs", tk)              # theirs moved it: follow
                        continue
                    if ok_ != tk:
                        plan.conflicts.append(MergeConflict("modify/modify", q, u, "the record's key was changed "
                                                            "differently on both branches", ok_, tk, t.pk))
                        continue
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

    # ---- pass 2: numbers for INTEGER-keyed records that ours does not have ------------------
    seq_high = {n: max(_high(ours.manifest.sequences.get(n)), _high(theirs.manifest.sequences.get(n)))
                for n in (schema.qualified(s) for s in schema.sequences)}
    final_key: dict[str, dict[UUID, int]] = {q: {u: k for u, (_, side, k) in rows.items() if side == "ours"}
                                             for q, rows in decided.items() if kinds[q] == "int"}
    # Tables whose keys come from ONE sequence form one group: a number that sequence handed out is
    # unique across ALL of them, so a collision is checked, and new numbers drawn, per group (decision 12).
    groups: dict[object, list[str]] = {}
    for q in decided:
        if kinds[q] == "int" and q not in follows:        # a following key is placed in pass 3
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

    # ---- pass 3: references -> final keys ---------------------------------------------------
    # Where a referenced record will be in the result, by key kind:
    #   int    its (possibly new) number from pass 2, else its number on ours;
    #   uuid   its key IS its identity;
    #   hash   if it changed in this merge: its key as realized below (a key may itself contain
    #          foreign-key columns pointing at renumbered records); else its key on ours.
    # Records whose key on ours differs from the side the reference came from are found by ONE scan
    # of ours per table (only after earlier merges renumbered them).
    def cheap(ref: Ref):
        t = ref.table
        if ref.uuid is None or ref.uuid in deleted.get(t, set()):
            return None
        if kinds[t] == "uuid":
            return str(ref.uuid).encode()
        if t in follows and ref.uuid in decided.get(t, {}):
            return _REALIZE                        # its key is whatever its own reference resolves to
        if kinds[t] == "int" and ref.uuid in final_key.get(t, {}):
            return final_key[t][ref.uuid]
        if kinds[t] == "hash" and ref.uuid in decided.get(t, {}):
            return _REALIZE
        if ref.side == "ours" or idx["ours"].uuid_at(t, ref.hint) == ref.uuid:
            return ref.hint
        return _LATER

    pending: dict[str, set[UUID]] = {}
    for q, rows in decided.items():
        for row, _, _ in rows.values():
            for v in row.values():
                if isinstance(v, Ref) and cheap(v) is _LATER:
                    pending.setdefault(v.table, set()).add(v.uuid)     # type: ignore[arg-type]
    scanned: dict[str, dict[UUID, object]] = {}
    for q, wanted in pending.items():
        found: dict[UUID, object] = {}
        e = idx["ours"].entry(q)
        for ref in (e.chunks if e else ()):
            c = decode_chunk(ours.store.get(ref.hash, ObjectKind.CHUNK))
            for u, k in zip(c.uuids, c.keys):
                if u in wanted:
                    found[u] = k
        scanned[q] = found

    realized: dict[tuple[str, UUID], tuple[dict, object] | None] = {}
    busy: set[tuple[str, UUID]] = set()

    def resolve(ref: Ref):
        k = cheap(ref)
        if k is _LATER:
            return scanned.get(ref.table, {}).get(ref.uuid)            # type: ignore[arg-type]
        if k is _REALIZE:
            r = realize(ref.table, ref.uuid)                           # type: ignore[arg-type]
            return None if r is None else r[1]
        return k

    def realize(q: str, u: UUID):
        """(fields, final key) of a decided record, or None if it cannot be placed (dangling)."""
        if (q, u) in realized:
            return realized[(q, u)]
        if (q, u) in busy:                      # a key that, through foreign keys, contains itself
            return None
        busy.add((q, u))
        row, _, _ = decided[q][u]
        t = tbl[q]
        fields: dict[str, Field | _Absent] = {}
        if kinds[q] == "int" and q not in follows:        # a following key is written by its reference below
            fields[t.pk[0]] = str(final_key[q][u]).encode()
        fk_named = {fk.name: fk for fk in fks[q]}
        dangling = []
        targets: set = set()
        for name, v in row.items():
            fk = fk_named.get(name)
            if fk is not None and isinstance(v, Ref):
                k = resolve(v)
                if k is None:
                    dangling.append(name)
                    targets.add((v.table, v.uuid))
                    continue
                parts = [str(k).encode()] if isinstance(k, int) else k.split(b"\t")
                for col, part in zip(fk.columns, parts):
                    fields[col] = part
            else:
                fields[name] = v                                        # type: ignore[assignment]
        busy.discard((q, u))
        if dangling:
            res = resolutions.get((q, str(u)))
            if res is not None:
                if res.choice not in RESOLVABLE["dangling reference"]:
                    raise ResolutionError(f"{q} record {u}: a dangling reference can be resolved with drop or "
                                          f"restore, not {res.choice!r}")
                plan.used_resolutions.add((q, str(u)))
                plan.dangling_targets[(q, str(u))] = targets
            if res is not None and res.choice == "drop":          # delete the referring row
                deleted[q].add(u)
                realized[(q, u)] = None
                return None
            plan.conflicts.append(MergeConflict("dangling reference", q, u, "points at a record that the merge "
                                                "deletes", final_key.get(q, {}).get(u), None, tuple(dangling)))
            realized[(q, u)] = None
            return None
        if q in follows:
            key: object = int(fields[t.pk[0]])                  # type: ignore[arg-type]
            final_key.setdefault(q, {})[u] = key                # for whatever references this record
        elif kinds[q] == "int":
            key = final_key[q][u]
        else:
            parts = [fields.get(c, ABSENT) for c in t.pk]
            if any(p is ABSENT or p is None for p in parts):
                plan.conflicts.append(MergeConflict("dangling reference", q, u, "the record's key is incomplete in "
                                                    "the merged schema", None, None, t.pk))
                realized[(q, u)] = None
                return None
            key = b"\t".join(parts)                                     # type: ignore[arg-type]
        realized[(q, u)] = (fields, key)
        return realized[(q, u)]

    for q, rows in decided.items():
        tp = plan.tables[q]
        if kinds[q] == "int" and q not in follows:
            rows = {u: r for u, r in rows.items() if u in final_key[q]}
        seen: dict[object, UUID] = {}
        # a FIXED order (the result must never depend on chance): records new on theirs first, so a
        # collision with one of ours is always settled before ours' record comes up
        for u in sorted(rows, key=lambda x: (x in in_ours[q], str(x))):
            if u in deleted[q]:                   # dropped just now by `prefer theirs` on a key collision
                continue
            r = realize(q, u)
            if r is None:
                continue
            fields, key = r
            moved = u not in in_ours[q] or key != rows[u][2]          # new here, or its key changed
            if (kinds[q] == "hash" or q in follows) and moved:
                # pgv cannot invent a natural key: the same key created on both branches is a conflict.
                # Nor a following key (decision 73): two records for the same referenced record clash.
                other = idx["ours"].uuid_at(q, key)
                # (a record of ours that this merge itself moves away is left to the scratch database's
                # duplicate-key check, which catches every remaining clash)
                moves_away = other in rows and (realize(q, other) or (None, None))[1] != key
                clash = seen.get(key) or (other if other is not None and other != u and other not in deleted[q]
                                          and not moves_away else None)
                if clash is not None and clash == other and idx["ours"].fields_at(q, key) == {
                        c: v for c, v in fields.items() if v is not ABSENT}:
                    continue            # both branches created the very same row: keep ours' record
                if clash is not None:
                    res = resolutions.get((q, str(u)))
                    if res is not None:
                        if res.choice not in RESOLVABLE["key collision"] or (res.choice == "theirs" and clash != other):
                            raise ResolutionError(f"{q} record {u}: this key collision can be resolved with "
                                                  f"{'ours or theirs' if clash == other else 'ours'}, not {res.choice!r}")
                        plan.used_resolutions.add((q, str(u)))
                    choice = res.choice if res is not None else prefer
                    if choice == "ours":
                        continue
                    if choice == "theirs" and clash == other:
                        tp.skip.add(other)
                        deleted[q].add(other)
                        tp.rows = [x for x in tp.rows if x[0] != other]
                    else:
                        plan.conflicts.append(MergeConflict(
                            "key collision", q, u, f"key ({_show(key)}) was created on both branches by different "
                            + (f"records for the same {follows[q].target} record; this key follows that record "
                               f"and cannot be renumbered on its own" if q in follows
                               else "records; a natural key cannot be renumbered"), None, None, tbl[q].pk))
                        continue
            seen[key] = u
            tp.rows.append((u, key, fields))
            if kinds[q] != "uuid" and (u not in in_ours[q] or ours_key[q].get(u) != key):
                # a key ours does not hold FOR THIS RECORD: tell the capture whose it is
                plan.new_records.setdefault(q, {})[key] = u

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


def _show(key) -> str:
    return key.decode("utf-8", "replace").replace("\t", ", ") if isinstance(key, bytes) else str(key)


def _detail(kind: str) -> str:
    return {"modify/modify": "both sides changed the same columns to different values",
            "delete/modify": "deleted on one side and changed on the other",
            "add/add": "the same new record was created differently on both sides"}[kind]


def _apply(q: str, u, kind: str, res: Resolution, b: Logical | None, o: Logical | None, t: Logical | None,
           cols: tuple[str, ...], table) -> Logical | None:
    """The merged row a resolution asks for."""
    allowed = RESOLVABLE.get(kind, ())
    if res.choice not in allowed:
        raise ResolutionError(f"{q} record {u}: a {kind} conflict can be resolved with {', '.join(allowed) or 'nothing'}"
                              f", not {res.choice!r}")
    if kind != "modify/modify":                       # a whole-record decision: that side's version (or deletion)
        return o if res.choice == "ours" else t
    if res.choice in ("ours", "theirs"):              # only the CONFLICTING columns come from the chosen side
        side = o if res.choice == "ours" else t
        values = None
    else:
        side = None
        values = res.values or {}
    if values is None:
        merged: Logical = {}
        for col in (o or {}).keys() | (t or {}).keys() | (b or {}).keys():
            bv, ov, tv = (b or {}).get(col, ABSENT), (o or {}).get(col, ABSENT), (t or {}).get(col, ABSENT)
            merged[col] = (side or {}).get(col, ABSENT) if col in cols else (ov if ov == tv or tv == bv else tv)
        return merged
    if set(values) != set(cols):
        raise ResolutionError(f"{q} record {u}: an edit gives the final value of exactly the conflicting columns "
                              f"({', '.join(cols)})")
    for c in cols:
        if isinstance((o or {}).get(c), Ref) or isinstance((t or {}).get(c), Ref):
            raise ResolutionError(f"{q} record {u}: column {c} is a foreign key: choose ours or theirs")
        if c in table.pk:
            raise ResolutionError(f"{q} record {u}: column {c} is part of the key: choose ours or theirs")
    merged = {}
    for col in (o or {}).keys() | (t or {}).keys() | (b or {}).keys():
        if col in values:
            merged[col] = copy_text(values[col])
            continue
        bv, ov, tv = (b or {}).get(col, ABSENT), (o or {}).get(col, ABSENT), (t or {}).get(col, ABSENT)
        merged[col] = ov if ov == tv or tv == bv else tv
    return merged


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
