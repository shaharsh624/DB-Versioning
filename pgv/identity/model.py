"""In-memory shape of a captured database state (one commit's content).

Every row is a Record carrying a permanent record UUID.  The UUID is the
row's logical identity; `pk` is only where the row currently lives in the
user's table, and may differ between commits (e.g. 8 on a branch, 9 after a
merge).
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from pgv.postgres.catalog import TableMeta

PK = tuple[str, ...]


@dataclass(frozen=True)
class Record:
    uuid: UUID
    pk: PK
    values: tuple[str | None, ...]   # every column, in table column order


@dataclass(frozen=True)
class SeqState:
    last_value: int
    is_called: bool
    increment: int = 1

    @property
    def high(self) -> int:
        """Largest value this sequence has handed out (0 if none yet)."""
        return self.last_value if self.is_called else self.last_value - 1


@dataclass
class Snapshot:
    meta: dict[str, TableMeta]                 # "schema.table" -> structure
    tables: dict[str, dict[UUID, Record]]      # "schema.table" -> uuid -> row
    sequences: dict[str, SeqState]             # "schema.seq"   -> state
