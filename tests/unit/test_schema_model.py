"""Stored schema objects: canonical encoding and strict decoding."""
from __future__ import annotations

import json

import pytest

from pgv.core.canonical import canonical_json
from pgv.errors import ManifestFormatError
from pgv.postgres.schema import Column, Constraint, Index, Schema, Sequence, Table, decode_schema, encode_schema


def schema() -> Schema:
    t = Table("t", (Column("id", "integer", True, None, "always"), Column("m", "mood", False, "'a'::mood", None)),
              "id", (Constraint("t_pkey", "p", "PRIMARY KEY (id)"),),
              (Index("t_m", "CREATE INDEX t_m ON public.t USING btree (m)"),))
    return Schema("public", {"mood": ("a", "b")},
                  {"t_id_seq": Sequence("t_id_seq", "integer", 1, 1, 1, 2147483647, 1, False, ("t", "id"), True)},
                  {"t": t})


def test_round_trip():
    assert decode_schema(encode_schema(schema())) == schema()


def _tampered(fn) -> bytes:
    d = json.loads(encode_schema(schema()))
    fn(d)
    return canonical_json(d)


@pytest.mark.parametrize("fn, msg", [
    (lambda d: d.update(format="pgv-schema/9"), "unsupported schema format"),
    (lambda d: d["sequences"]["t_id_seq"].update(type="numeric"), "is not one of"),
    (lambda d: d["sequences"]["t_id_seq"].update(owned_by=["t"]), "owned_by must be"),
    (lambda d: d["sequences"]["t_id_seq"].update(cycle=0), "true/false"),
    (lambda d: d["tables"]["t"]["columns"][0].update(identity="sometimes"), "identity"),
    (lambda d: d["tables"]["t"].update(pk="nope"), "not made of its columns"),
    (lambda d: d["tables"]["t"].update(pk=["id"]), "written as a string"),
    (lambda d: d["tables"]["t"]["constraints"][0].update(kind="t"), "constraint kind"),
    (lambda d: d["tables"]["t"]["indexes"][0].pop("definition"), "missing fields"),
    (lambda d: d["tables"]["t"].update(extra=[]), "unexpected fields"),
    (lambda d: d["enums"].update(mood="a,b"), "must be a list"),
])
def test_decoder_is_strict(fn, msg):
    with pytest.raises(ManifestFormatError, match=msg):
        decode_schema(_tampered(fn))
