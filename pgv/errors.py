"""Exceptions raised by pgv. Every data-consistency problem gets its own
explicit error so that nothing is ever silently ignored."""


class PgvError(Exception):
    """Base class for all pgv errors."""


class UnsupportedTypeError(PgvError):
    """A table uses a column type pgv cannot yet save and restore exactly."""


class SessionNotPinnedError(PgvError):
    """The connection's output-format settings differ from the pinned ones,
    so the text we would read could differ from run to run."""


class UnsupportedConstraintError(PgvError):
    """A table uses a key/constraint layout pgv does not handle yet
    (no primary key, composite-key tricks, FK to non-key columns, ...)."""


class SchemaMismatchError(PgvError):
    """Two snapshots being compared or merged have different schemas.
    Schema merging is not part of experiment E3."""


class DataIntegrityError(PgvError):
    """Data is inconsistent (dangling reference, duplicate key, restore
    verification mismatch).  Never ignored."""


class KeyAllocationError(PgvError):
    """A colliding primary key needed a new value but none could be
    allocated safely (non-integer key or no owning sequence)."""


class CyclicDependencyError(PgvError):
    """Tables reference each other in a cycle; load order is ambiguous."""


class UnsupportedSchemaError(PgvError):
    """The database uses objects or settings pgv cannot version yet.  Lists
    EVERY problem found, not just the first, so the user can fix them in one go."""

    def __init__(self, schema: str, problems: list[str]) -> None:
        self.problems = list(problems)
        super().__init__(f"schema {schema!r} cannot be versioned yet ({len(problems)} problem(s)):\n  - "
                         + "\n  - ".join(problems))


class ObjectNotFoundError(PgvError):
    """A stored object that a commit refers to is missing from the object store."""


class ObjectCorruptError(PgvError):
    """A stored object's bytes no longer match its name (hash), or it is not
    the kind of object the caller expected.  It must never be used."""


class ChunkFormatError(PgvError):
    """A data chunk is malformed (bad header, truncated, keys out of order,
    wrong number of lines).  Raised both when building and when reading one."""


class ManifestFormatError(PgvError):
    """A manifest or commit object is malformed or internally inconsistent."""
