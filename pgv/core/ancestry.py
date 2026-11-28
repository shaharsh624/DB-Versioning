"""Commit ancestry: who is whose ancestor, and the merge base (decision 27).

History is read from the commit OBJECTS (each names its parents), the source
of truth; the metadata index is not needed.

Merge base = the BEST common ancestor of two commits: a commit reachable from
both that is not itself an ancestor of another such commit.  In ordinary
branch-and-merge histories there is exactly one.  "Criss-cross" histories
(two branches that merged each other) can have two or more; pgv refuses those
rather than pick one silently (git solves it with a recursive merge, which is
future work).
"""
from __future__ import annotations

from pgv.core.manifest import decode_commit
from pgv.errors import RepositoryError
from pgv.storage.object_store import ObjectKind, ObjectStore


class CrissCrossError(RepositoryError):
    """Two commits have more than one best common ancestor."""


class Ancestry:
    """Reads parents lazily and remembers them (one object read per commit)."""

    def __init__(self, store: ObjectStore) -> None:
        self.store = store
        self._parents: dict[str, tuple[str, ...]] = {}

    def parents(self, commit: str) -> tuple[str, ...]:
        if commit not in self._parents:
            self._parents[commit] = decode_commit(self.store.get(commit, ObjectKind.COMMIT)).parents
        return self._parents[commit]

    def ancestors(self, commit: str) -> set[str]:
        """`commit` itself and everything reachable through parents."""
        seen: set[str] = set()
        todo = [commit]
        while todo:
            c = todo.pop()
            if c not in seen:
                seen.add(c)
                todo.extend(self.parents(c))
        return seen

    def is_ancestor(self, older: str, newer: str) -> bool:
        """True if `older` is `newer` or one of its ancestors."""
        return older in self.ancestors(newer)

    def merge_bases(self, a: str, b: str) -> list[str]:
        common = self.ancestors(a) & self.ancestors(b)
        # a common ancestor that is a strict ancestor of another common ancestor is not "best"
        dominated: set[str] = set()
        for c in common:
            dominated |= self.ancestors(c) - {c}
        return sorted(common - dominated)

    def merge_base(self, a: str, b: str) -> str | None:
        """The single best common ancestor (None if the histories are unrelated)."""
        bases = self.merge_bases(a, b)
        if len(bases) > 1:
            raise CrissCrossError(
                f"{a[:12]} and {b[:12]} have {len(bases)} best common ancestors ({', '.join(x[:12] for x in bases)}); "
                f"this 'criss-cross' history cannot be merged yet")
        return bases[0] if bases else None
