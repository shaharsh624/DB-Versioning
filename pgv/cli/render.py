"""Turning a Diff into readable text for the terminal.

Row values come from the user's own database and are shown to that user here
(never logged).  Long values are shortened so one row stays on one line.
"""
from __future__ import annotations

from pgv.core.diff import Diff, Row, TableDiff
from pgv.core.schema_diff import RENAME_NOTE

MAX_VALUE = 40


def _v(value: str | None) -> str:
    if value is None:
        return "NULL"
    text = repr(value)
    return text if len(text) <= MAX_VALUE else text[:MAX_VALUE - 4] + "...'"


def _k(key) -> str:
    """A key as people read it: integers as they are, text keys decoded, columns separated by ', '."""
    if isinstance(key, bytes):
        return key.decode("utf-8", "replace").replace("\t", ", ")
    return str(key)


def _row(r: Row) -> str:
    if r.values is None:
        return ""
    return ": " + ", ".join(f"{k}={_v(v)}" for k, v in r.values.items())


def _table(name: str, t: TableDiff, rows: int, stat: bool) -> list[str]:
    out = [f"table {name}: +{len(t.added)} ~{len(t.changed)} -{len(t.removed)}"
           + (f", {len(t.key_changed)} with a new key" if t.key_changed else "")
           + f"   ({t.chunks_read} chunks read, {t.chunks_skipped} identical skipped)"]
    if stat:
        out += [f"  ! key {_k(k)}: two different records share this key" for k, _, _ in t.shared_keys[:rows]]
        return out
    items: list[tuple[int, str]] = []
    items += [(r.key, f"  - key {_k(r.key)}{_row(r)}") for r in t.removed]
    items += [(r.key, f"  + key {_k(r.key)}{_row(r)}") for r in t.added]
    items += [(c.new_key, f"  ~ key {_k(c.new_key)}: " + ", ".join(f"{col} {_v(a)} -> {_v(b)}" for col, a, b in c.columns))
              for c in t.changed]
    items += [(c.new_key, f"  > key {_k(c.old_key)} -> {_k(c.new_key)} (same record)"
               + ("".join(f", {col} {_v(a)} -> {_v(b)}" for col, a, b in c.columns))) for c in t.key_changed]
    items.sort(key=lambda kv: kv[0])
    out += [text for _, text in items[:rows]]
    if len(items) > rows:
        out.append(f"  ... and {len(items) - rows} more")
    out += [f"  ! key {_k(k)}: two different records share this key (a merge would have to renumber one)"
            for k, _, _ in t.shared_keys]
    return out


def render_diff(d: Diff, *, rows: int = 20, stat: bool = False) -> list[str]:
    out = [f"diff {d.old[:12] if len(d.old) == 64 else d.old} -> {d.new[:12] if len(d.new) == 64 else d.new}"]
    if d.identical:
        return out + ["no differences"]
    if d.schema:
        out.append("schema:")
        out += [f"  {c}" for c in d.schema]
        if any(c.change in ("added", "removed") and c.what in ("table", "column") for c in d.schema):
            out.append(f"  (note: {RENAME_NOTE})")
    for t, n in d.tables_removed.items():
        out.append(f"table {t}: removed ({n} rows)")
    for t, n in d.tables_added.items():
        out.append(f"table {t}: added ({n} rows)")
    for name, td in d.tables.items():
        out += _table(name, td, rows, stat)
    for name, (a, b) in d.sequences.items():
        fmt = lambda s: "absent" if s is None else (str(s.last_value) if s.is_called else f"{s.last_value} (unused)")  # noqa: E731
        out.append(f"sequence {name}: {fmt(a)} -> {fmt(b)}")
    return out
