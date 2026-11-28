"""Merge base and ancestry on hand-built commit graphs (no database needed)."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from pgv.core.ancestry import Ancestry, CrissCrossError
from pgv.core.manifest import Commit, encode_commit
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind

M = "0" * 64        # ancestry never opens manifests


@pytest.fixture
def g(tmp_path):
    store = LocalObjectStore(tmp_path)
    made: dict[str, str] = {}

    def c(name: str, *parents: str) -> str:
        commit = Commit(tuple(made[p] for p in parents), M, name, "t", datetime(2026, 1, 1, tzinfo=timezone.utc), 16)
        made[name] = store.put(ObjectKind.COMMIT, encode_commit(commit)).hash
        return made[name]
    return store, c, made


def test_linear_and_branching_history(g):
    store, c, made = g
    c("A"); c("B", "A"); c("C", "B"); c("D", "B"); c("E", "D")
    anc = Ancestry(store)
    assert anc.merge_base(made["C"], made["E"]) == made["B"]
    assert anc.is_ancestor(made["A"], made["E"]) and not anc.is_ancestor(made["C"], made["E"])
    assert anc.is_ancestor(made["C"], made["C"])
    assert anc.merge_base(made["B"], made["E"]) == made["B"]        # B is an ancestor of E: fast-forward case


def test_after_a_merge_the_base_moves(g):
    store, c, made = g
    c("A"); c("B", "A"); c("C", "A"); c("M", "B", "C"); c("N", "C")
    anc = Ancestry(store)
    assert anc.merge_base(made["M"], made["N"]) == made["C"]        # C is already merged into M


def test_criss_cross_is_refused(g):
    store, c, made = g
    c("A"); c("B", "A"); c("C", "A"); c("X", "B", "C"); c("Y", "C", "B")
    anc = Ancestry(store)
    assert sorted(anc.merge_bases(made["X"], made["Y"])) == sorted([made["B"], made["C"]])
    with pytest.raises(CrissCrossError, match="2 best common ancestors"):
        anc.merge_base(made["X"], made["Y"])


def test_unrelated_histories_have_no_base(g):
    store, c, made = g
    c("A"); c("Z")
    assert Ancestry(store).merge_base(made["A"], made["Z"]) is None
