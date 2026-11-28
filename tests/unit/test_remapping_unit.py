"""Key allocation rules, without a database: explicit inserts must never be re-issued."""
from uuid import UUID

from pgv.identity.model import Record, SeqState, Snapshot
from pgv.identity.remapping import materialize
from pgv.merge.data_merge import three_way_merge
from pgv.postgres.catalog import ColumnInfo, TableMeta


def _col(name, type_name="int4"):
    return ColumnInfo(name, type_name, type_name, "b", False, None, None, True, False)


META = TableMeta("public", "t", (_col("id"), _col("val", "text")), ("id",), (), ("public", "t_id_seq"))


def u(n: int) -> UUID:
    return UUID(int=n)


def snap(rows: dict[int, tuple[int, str]], seq_high: int) -> Snapshot:
    """rows: uuid-number -> (pk, val)"""
    return Snapshot({"public.t": META},
                    {"public.t": {u(k): Record(u(k), (str(pk),), (str(pk), v)) for k, (pk, v) in rows.items()}},
                    {"public.t_id_seq": SeqState(seq_high, True)})


def test_new_key_skips_numbers_already_taken_by_explicit_inserts():
    base = snap({1: (1, "x")}, 1)
    ours = snap({1: (1, "x"), 2: (2, "o2"), 4: (4, "o4-explicit")}, 2)   # key 4 inserted by hand
    theirs = snap({1: (1, "x"), 3: (2, "t2"), 5: (3, "t3")}, 3)
    outcome = three_way_merge(base, ours, theirs)
    merged, report = materialize(ours, theirs, outcome.merged)
    pks = {rec_uuid.int: rec.pk for rec_uuid, rec in merged.tables["public.t"].items()}
    assert pks[2] == ("2",) and pks[4] == ("4",)      # ours keep their numbers
    assert pks[5] == ("3",)                           # theirs-only, number free: kept
    assert pks[3] == ("5",)                           # collided with ours' 2; 3 and 4 are taken, so 5
    assert merged.sequences["public.t_id_seq"] == SeqState(5, True)


def test_sequence_ends_at_greatest_of_both_sides_and_highest_key():
    base = snap({1: (1, "x")}, 1)
    ours = snap({1: (1, "x")}, 10)       # ours handed out up to 10 then deleted them
    theirs = snap({1: (1, "x")}, 7)
    merged, _ = materialize(ours, theirs, three_way_merge(base, ours, theirs).merged)
    assert merged.sequences["public.t_id_seq"] == SeqState(10, True)
