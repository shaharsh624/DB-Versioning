"""Capturing a database schema as a structured, comparable description.

What is captured (milestone 1 scope, one schema, default "public"):
  * enum types (labels in their sort order);
  * EVERY sequence: serial, identity, shared and standalone, with all options
    (type, start, increment, min, max, cache, cycle) and who owns it;
  * tables: columns (type, NOT NULL, default, identity kind), constraints
    (primary key, unique, exclusion, check, foreign key) and the other indexes.

Where the text comes from: PostgreSQL's own "deparse" functions
(pg_get_constraintdef, pg_get_indexdef, pg_get_expr, format_type).  They print
a definition the way the server itself would re-read it, so we never write a
SQL generator for CHECK expressions or index options.  Their output depends on
session settings: names are printed without a schema only if `search_path`
points at that schema, and constants such as dates follow DateStyle.  That is
why capture pins search_path to the captured schema (inside the caller's
transaction) on top of the always-pinned session settings.

Everything is sorted by name, so the same schema always produces the same
canonical JSON, hence the same object hash.

Phase 4c adds domains (here) and functions, procedures, views, materialized
views, triggers, row-level security, policies and comments (pgv/postgres/objects.py).

Refusals.  Anything pgv cannot recreate exactly is REFUSED with an
UnsupportedSchemaError that lists every problem (never "silently skipped").
GRANTs and a few cosmetic table settings are only WARNED about: they
do not change data or behaviour of queries, but they are not restored.
Ownership is never restored either: restored objects belong to the role that
runs the restore (like `pg_dump --no-owner`).

Caveat: deparsed text can change between PostgreSQL major versions, so the
schema object of the same database may differ across versions.  Each commit
records the major version (decision 17).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import psycopg
from psycopg import sql

from pgv.core.canonical import (
    canonical_json, parse_canonical, req_bool, req_int, req_list, req_str, require_fields,
)
from pgv.errors import ManifestFormatError, UnsupportedSchemaError
from pgv.postgres.connection import ensure_pinned
from pgv.postgres.objects import SchemaObject, capture_objects, decode_objects, encode_objects
from pgv.postgres.serialization import SUPPORTED_BASE_TYPES, SUPPORTED_EXTENSION_TYPES, SUPPORTED_RANGE_TYPES

SCHEMA_FORMAT = "pgv-schema/1"
INTEGER_KEY_TYPES = {"int2": "smallint", "int4": "integer", "int8": "bigint"}
_TYPE_KIND_NAME = {"smallint": "int2", "integer": "int4", "bigint": "int8", "uuid": "uuid"}
SEQUENCE_TYPES = frozenset(INTEGER_KEY_TYPES.values())
CONSTRAINT_KINDS = ("p", "u", "x", "c", "f")          # restore order inside post-data
IDENTITY_KINDS = {"a": "always", "d": "by default"}


# -- model ----------------------------------------------------------------------

@dataclass(frozen=True)
class Column:
    name: str
    type: str                     # format_type() text, e.g. "numeric(10,2)", "mood[]"
    not_null: bool
    default: str | None           # pg_get_expr() text; None for identity columns
    identity: str | None          # "always" | "by default" | None


@dataclass(frozen=True)
class GeneratedColumn:
    """`name type GENERATED ALWAYS AS (expression) STORED|VIRTUAL` (decision 70).  Its values are computed
    by PostgreSQL from the other columns, so pgv saves the formula and never the values: generated columns
    are NOT in Table.columns (the data columns every snapshot, restore, key, merge and diff works with)."""
    name: str
    type: str
    expression: str               # pg_get_expr() text, without the outer parentheses
    kind: str                     # "stored" | "virtual" (PostgreSQL 18+)
    position: int                 # 0-based place among ALL the table's columns, so the column order survives
    not_null: bool = False


GENERATED_KINDS = {"s": "stored", "v": "virtual"}


@dataclass(frozen=True)
class Constraint:
    name: str
    kind: str                     # p u x c f
    definition: str               # pg_get_constraintdef(), e.g. "CHECK ((n > 0))"


@dataclass(frozen=True)
class Index:
    name: str
    definition: str               # pg_get_indexdef(): a complete CREATE INDEX statement


@dataclass(frozen=True)
class Partition:
    """One partition of a partitioned table (decision 72).  The table's rows are versioned as ONE logical table
    (read and loaded through the root, PostgreSQL routes each row); a partition is schema: its bound, its
    own keys, indexes, CHECKs and foreign keys, and the names of what it got from its parent.

    Its columns are always exactly the root's (capture refuses anything else), so they are not stored."""
    name: str
    parent: str                                   # the root, or a partition that is itself partitioned
    bound: str                                    # pg_get_expr(relpartbound): FOR VALUES ... | DEFAULT
    partition_by: str | None = None               # itself partitioned: pg_get_partkeydef, e.g. LIST (region)
    not_null_names: tuple[tuple[str, str], ...] = ()   # PostgreSQL 18: (column, NOT NULL constraint name)
    # what PostgreSQL attached to the parent's keys and indexes, under THIS partition's own names:
    # ("key", parent constraint, name, constraint definition) | ("index", parent index, name, CREATE INDEX)
    attached: tuple[tuple[str, str, str, str], ...] = ()
    constraints: tuple[Constraint, ...] = ()      # its own (p u x c f), not inherited from the parent
    indexes: tuple[Index, ...] = ()               # its own plain indexes


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[Column, ...]   # in table order (attnum)
    pk: tuple[str, ...]           # key columns in key order (a plain str is accepted for one)
    constraints: tuple[Constraint, ...]
    indexes: tuple[Index, ...]    # indexes that do NOT belong to a constraint
    # Decision 55: a table WITHOUT a primary key, identified by the UNIQUE constraint (over NOT NULL
    # columns) that the user chose with `pgv key set`; then `pk` holds that constraint's columns.
    key_source: str | None = None
    generated: tuple[GeneratedColumn, ...] = ()     # decision 70: by position; never part of the data
    partition_by: str | None = None                 # decision 72: pg_get_partkeydef, e.g. RANGE (payment_date)
    partitions: tuple[Partition, ...] = ()          # parents before their own partitions, then by name

    def __post_init__(self) -> None:
        if isinstance(self.pk, str):
            object.__setattr__(self, "pk", (self.pk,))

    def column_order(self) -> list[Column | GeneratedColumn]:
        """Every column, data and generated, in table order (generated ones at their positions)."""
        total = len(self.columns) + len(self.generated)
        slots: list[Column | GeneratedColumn | None] = [None] * total
        for g in self.generated:
            if not 0 <= g.position < total or slots[g.position] is not None:
                raise ValueError(f"table {self.name}: generated column {g.name} has an impossible position")
            slots[g.position] = g
        data = iter(self.columns)
        return [s if s is not None else next(data) for s in slots]

    def with_column_order(self, columns: list[Column | GeneratedColumn]) -> "Table":
        """This table with `columns` (data and generated, in the order wanted) as its columns."""
        data = tuple(c for c in columns if isinstance(c, Column))
        gens = tuple(GeneratedColumn(c.name, c.type, c.expression, c.kind, i, c.not_null)
                     for i, c in enumerate(columns) if isinstance(c, GeneratedColumn))
        return Table(self.name, data, self.pk, self.constraints, self.indexes, self.key_source, gens,
                     self.partition_by, self.partitions)

    def partition_foreign_keys(self) -> tuple[Constraint, ...]:
        """Decision 72: foreign keys a partitioned table has on EVERY leaf partition (Pagila defines them per
        partition).  Merge treats each as the table's own foreign key (one per definition, named after the
        first partition's) when it renumbers ids by identity.  Capture refused partial ones."""
        seen: dict[str, Constraint] = {}
        for p in self.partitions:
            for c in p.constraints:
                if c.kind == "f" and c.definition not in seen:
                    seen[c.definition] = c
        own = {c.definition for c in self.constraints if c.kind == "f"}
        return tuple(c for d, c in seen.items() if d not in own)

    @property
    def key_kind(self) -> str:
        """int | uuid | hash: how rows are identified and chunked (pgv/core/keys.py).  A chosen
        UNIQUE key is always "hash": it is the user's own data and is never renumbered."""
        if self.key_source is not None:
            return "hash"
        types = {c.name: c.type for c in self.columns}
        names = tuple(_TYPE_KIND_NAME.get(types[k], types[k]) for k in self.pk)
        if len(names) == 1 and names[0] in ("int2", "int4", "int8"):
            return "int"
        if names == ("uuid",):
            return "uuid"
        return "hash"


@dataclass(frozen=True)
class Sequence:
    name: str
    data_type: str                # smallint | integer | bigint
    start: int
    increment: int
    min_value: int
    max_value: int
    cache: int
    cycle: bool
    owned_by: tuple[str, str] | None   # (table, column)
    identity: bool                # True: created by an identity column, not by CREATE SEQUENCE


@dataclass(frozen=True)
class Domain:
    """CREATE DOMAIN name AS base_type [DEFAULT ...] [NOT NULL] [CONSTRAINT c CHECK (...)] (decision 48).
    Created COMPLETE before loading, so COPY checks every value as it arrives.  (Adding the rules
    after loading, like table constraints, is impossible in general: PostgreSQL refuses ALTER DOMAIN
    once any column holds an ARRAY of the domain.)"""
    name: str
    base_type: str                         # as format_type() prints it, with search_path = the schema
    not_null: bool = False
    default: str | None = None
    checks: tuple[tuple[str, str], ...] = ()      # (constraint name, definition), sorted by name


@dataclass(frozen=True)
class Extension:
    """CREATE EXTENSION name VERSION version SCHEMA schema (decision 71).  ONE item: the objects the extension
    creates (pgvector: 121 functions, 6 types, 40 operators...) are not captured, they come back with it.
    Its files must be installed on the server; pgv cannot ship them."""
    name: str
    version: str
    schema: str                            # where its objects live (the versioned schema or another one)
    requires: tuple[str, ...] = ()         # extensions it needs (created first), sorted
    # SHA-256 of the sorted list of the objects it owns (pg_identify_object), so a restore can prove the
    # recreated extension owns exactly the same ones: an object the user added to it (ALTER EXTENSION ADD)
    # or took out of it would otherwise be lost or doubled without notice
    members: str = ""


@dataclass(frozen=True)
class Schema:
    name: str
    enums: dict[str, tuple[str, ...]] = field(default_factory=dict)
    sequences: dict[str, Sequence] = field(default_factory=dict)
    tables: dict[str, Table] = field(default_factory=dict)
    domains: dict[str, Domain] = field(default_factory=dict)     # in creation order (dependencies first)
    objects: dict[str, SchemaObject] = field(default_factory=dict)  # functions, views, triggers... by key
    extensions: dict[str, Extension] = field(default_factory=dict)  # in creation order (requirements first)

    def qualified(self, name: str) -> str:
        return f"{self.name}.{name}"


@dataclass
class SchemaCapture:
    schema: Schema
    warnings: list[str]


# -- canonical encoding -----------------------------------------------------------

def encode_schema(s: Schema) -> bytes:
    extra = {}
    if s.domains:            # only when used, so schemas without domains keep their exact bytes
        extra["domains"] = [{"name": d.name, "base_type": d.base_type, "not_null": d.not_null,
                             "default": d.default, "checks": [list(c) for c in d.checks]}
                            for d in s.domains.values()]
    if s.objects:            # likewise
        extra["objects"] = encode_objects(s.objects)
    if s.extensions:         # likewise (decision 71)
        extra["extensions"] = [{"name": e.name, "version": e.version, "schema": e.schema,
                                "requires": list(e.requires), "members": e.members} for e in s.extensions.values()]
    return canonical_json({
        **extra,
        "format": SCHEMA_FORMAT,
        "name": s.name,
        "enums": {n: list(labels) for n, labels in s.enums.items()},
        "sequences": {n: {"type": q.data_type, "start": q.start, "increment": q.increment, "min": q.min_value,
                          "max": q.max_value, "cache": q.cache, "cycle": q.cycle,
                          "owned_by": list(q.owned_by) if q.owned_by else None, "identity": q.identity}
                      for n, q in s.sequences.items()},
        "tables": {n: {"pk": t.pk[0] if len(t.pk) == 1 else list(t.pk),
                       "columns": [{"name": c.name, "type": c.type, "not_null": c.not_null, "default": c.default,
                                    "identity": c.identity} for c in t.columns],
                       "constraints": [{"name": c.name, "kind": c.kind, "definition": c.definition}
                                       for c in t.constraints],
                       "indexes": [{"name": i.name, "definition": i.definition} for i in t.indexes],
                       # only when used, so every other table keeps its exact bytes
                       **({"key_source": t.key_source} if t.key_source is not None else {}),
                       **({"generated": [{"name": g.name, "type": g.type, "expression": g.expression,
                                          "kind": g.kind, "position": g.position, "not_null": g.not_null}
                                         for g in t.generated]} if t.generated else {}),
                       **({"partition_by": t.partition_by,
                           "partitions": [_encode_partition(p) for p in t.partitions]}
                          if t.partition_by is not None else {})}
                   for n, t in s.tables.items()},
    })


def _opt_str(v: object, what: str) -> str | None:
    return None if v is None else req_str(v, what)


def decode_schema(blob: bytes) -> Schema:
    d = parse_canonical(blob, "schema")
    domains_raw = d.pop("domains", []) if isinstance(d, dict) else []
    objects = decode_objects(d.pop("objects", []) if isinstance(d, dict) else [])
    extensions: dict[str, Extension] = {}
    for x in req_list(d.pop("extensions", []) if isinstance(d, dict) else [], "extensions"):
        require_fields(x, {"name", "version", "schema", "requires", "members"}, "extension")
        e = Extension(req_str(x["name"], "extension name"), req_str(x["version"], "extension version"),
                      req_str(x["schema"], "extension schema"),
                      tuple(req_str(r, "required extension") for r in req_list(x["requires"], "requires")),
                      req_str(x["members"], "extension members digest"))
        if e.name in extensions:
            raise ManifestFormatError(f"extension {e.name} appears twice")
        if not set(e.requires) <= set(extensions):
            raise ManifestFormatError(f"extension {e.name} is listed before the extensions it requires")
        extensions[e.name] = e
    d = require_fields(d, {"format", "name", "enums", "sequences", "tables"}, "schema")
    domains: dict[str, Domain] = {}
    for x in req_list(domains_raw, "domains"):
        require_fields(x, {"name", "base_type", "not_null", "default", "checks"}, "domain")
        checks = []
        for c in req_list(x["checks"], "domain checks"):
            c = req_list(c, "domain check")
            if len(c) != 2:
                raise ManifestFormatError("a domain check is [name, definition]")
            checks.append((req_str(c[0], "check name"), req_str(c[1], "check definition")))
        n = req_str(x["name"], "domain name")
        if n in domains:
            raise ManifestFormatError(f"domain {n} appears twice")
        domains[n] = Domain(n, req_str(x["base_type"], "domain base type"), req_bool(x["not_null"], "not_null"),
                            _opt_str(x["default"], "domain default"), tuple(checks))
    if d["format"] != SCHEMA_FORMAT:
        raise ManifestFormatError(f"unsupported schema format {d['format']!r} (this pgv reads {SCHEMA_FORMAT})")
    enums = {n: tuple(req_str(x, f"enum {n} label") for x in req_list(v, f"enum {n}"))
             for n, v in require_fields(d["enums"], set(d["enums"]), "enums").items()}
    seqs: dict[str, Sequence] = {}
    for n, q in require_fields(d["sequences"], set(d["sequences"]), "sequences").items():
        require_fields(q, {"type", "start", "increment", "min", "max", "cache", "cycle", "owned_by", "identity"},
                       f"sequence {n}")
        owned = q["owned_by"]
        if owned is not None:
            owned = req_list(owned, f"sequence {n} owned_by")
            if len(owned) != 2:
                raise ManifestFormatError(f"sequence {n}: owned_by must be [table, column]")
            owned = (req_str(owned[0], "owner table"), req_str(owned[1], "owner column"))
        dtype = req_str(q["type"], f"sequence {n} type")
        if dtype not in SEQUENCE_TYPES:
            raise ManifestFormatError(f"sequence {n}: type {dtype!r} is not one of {sorted(SEQUENCE_TYPES)}")
        seqs[n] = Sequence(n, dtype, req_int(q["start"], "start"), req_int(q["increment"], "increment"),
                           req_int(q["min"], "min"), req_int(q["max"], "max"), req_int(q["cache"], "cache", 1),
                           req_bool(q["cycle"], "cycle"), owned, req_bool(q["identity"], "identity"))
    tables: dict[str, Table] = {}
    for n, t in require_fields(d["tables"], set(d["tables"]), "tables").items():
        key_source = _opt_str(t.pop("key_source", None), "key source") if isinstance(t, dict) else None
        partition_by = _opt_str(t.pop("partition_by", None), "partition key") if isinstance(t, dict) else None
        partitions = tuple(_decode_partition(p, n) for p in req_list(
            t.pop("partitions", []) if isinstance(t, dict) else [], f"table {n} partitions"))
        if partitions and partition_by is None:
            raise ManifestFormatError(f"table {n}: partitions without a partition key")
        gens = []
        for g in req_list(t.pop("generated", []) if isinstance(t, dict) else [], f"table {n} generated columns"):
            require_fields(g, {"name", "type", "expression", "kind", "position", "not_null"}, f"generated column of {n}")
            if g["kind"] not in GENERATED_KINDS.values():
                raise ManifestFormatError(f"generated column kind {g['kind']!r} is not one of "
                                          f"{list(GENERATED_KINDS.values())}")
            gens.append(GeneratedColumn(req_str(g["name"], "column name"), req_str(g["type"], "column type"),
                                        req_str(g["expression"], "generation expression"), g["kind"],
                                        req_int(g["position"], "position"), req_bool(g["not_null"], "not_null")))
        require_fields(t, {"pk", "columns", "constraints", "indexes"}, f"table {n}")
        cols = []
        for c in req_list(t["columns"], f"table {n} columns"):
            require_fields(c, {"name", "type", "not_null", "default", "identity"}, f"column of {n}")
            ident = _opt_str(c["identity"], "identity")
            if ident is not None and ident not in IDENTITY_KINDS.values():
                raise ManifestFormatError(f"column identity {ident!r} is not one of {list(IDENTITY_KINDS.values())}")
            cols.append(Column(req_str(c["name"], "column name"), req_str(c["type"], "column type"),
                               req_bool(c["not_null"], "not_null"), _opt_str(c["default"], "default"), ident))
        cons = []
        for c in req_list(t["constraints"], f"table {n} constraints"):
            require_fields(c, {"name", "kind", "definition"}, f"constraint of {n}")
            if c["kind"] not in CONSTRAINT_KINDS:
                raise ManifestFormatError(f"constraint kind {c['kind']!r} is not one of {CONSTRAINT_KINDS}")
            cons.append(Constraint(req_str(c["name"], "constraint name"), c["kind"],
                                   req_str(c["definition"], "constraint definition")))
        idx = [Index(req_str(i["name"], "index name"), req_str(i["definition"], "index definition"))
               for i in (require_fields(i, {"name", "definition"}, f"index of {n}")
                         for i in req_list(t["indexes"], f"table {n} indexes"))]
        pk_raw = t["pk"]
        pk = (req_str(pk_raw, "pk"),) if isinstance(pk_raw, str) else             tuple(req_str(x, "pk column") for x in req_list(pk_raw, "pk"))
        if not pk or len(pk) == 1 and isinstance(pk_raw, list):
            raise ManifestFormatError(f"table {n}: a one-column primary key is written as a string")
        if not set(pk) <= {c.name for c in cols}:
            raise ManifestFormatError(f"table {n}: primary key {pk!r} is not made of its columns")
        if key_source == "":                 # it may name a constraint removed since (decision 55): kept as is
            raise ManifestFormatError(f"table {n}: empty key source")
        tables[n] = Table(n, tuple(cols), pk, tuple(cons), tuple(idx), key_source, tuple(gens), partition_by,
                          partitions)
        _check_partition_tree(tables[n])
        names = [c.name for c in cols] + [g.name for g in gens]
        if len(set(names)) != len(names):
            raise ManifestFormatError(f"table {n}: a column name appears twice")
        try:
            tables[n].column_order()
        except ValueError as exc:
            raise ManifestFormatError(str(exc)) from None
    return Schema(req_str(d["name"], "schema name"), enums, seqs, tables, domains, objects, extensions)


# -- capture --------------------------------------------------------------------

def pin_search_path(conn: psycopg.Connection, schema: str) -> None:
    """search_path = <schema> for the rest of the current transaction only."""
    conn.execute("SELECT set_config('search_path', quote_ident(%s), true)", (schema,))


def chosen_keys_of(schema: Schema) -> dict[str, tuple[str, tuple[str, ...]]]:
    """table -> (UNIQUE constraint, its columns) for the tables keyed by a chosen constraint."""
    return {n: (t.key_source, t.pk) for n, t in schema.tables.items() if t.key_source is not None}


def capture_schema(conn: psycopg.Connection, schema: str = "public", *,
                   chosen_keys: dict[str, tuple[str, tuple[str, ...]]] | None = None) -> SchemaCapture:
    """Describe `schema`.  Call inside the commit's REPEATABLE READ transaction
    so the description matches the data read in the same transaction.

    `chosen_keys` (decision 55): for tables without a primary key, the UNIQUE constraint chosen
    to identify their rows (table -> (constraint, columns))."""
    ensure_pinned(conn)
    row = conn.execute("SELECT oid FROM pg_namespace WHERE nspname = %s", (schema,)).fetchone()
    if row is None:
        raise UnsupportedSchemaError(schema, [f"schema {schema!r} does not exist"])
    ns = row[0]
    pin_search_path(conn, schema)
    problems: list[str] = []
    warnings: list[str] = []
    needed: set[str] = set()                 # extensions in OTHER schemas that the schema uses (decision 71)
    _check_relations(conn, ns, problems, warnings)
    _check_other_objects(conn, ns, problems, warnings)
    _check_external_dependencies(conn, ns, schema, problems, needed)
    extensions = _capture_extensions(conn, ns, needed, problems)
    enums = _capture_enums(conn, ns)
    domains = _capture_domains(conn, ns, problems, warnings)
    sequences = _capture_sequences(conn, ns, problems, warnings)
    tables = _capture_tables(conn, ns, schema, enums, problems, warnings, chosen_keys or {})
    objects = capture_objects(conn, ns, schema, set(domains), problems, warnings)
    for seq in sequences.values():
        if seq.owned_by and seq.owned_by[0] not in tables:
            problems.append(f"sequence {seq.name} is owned by {seq.owned_by[0]}, which is not a versioned table")
    if problems:
        raise UnsupportedSchemaError(schema, sorted(set(problems)))
    return SchemaCapture(Schema(schema, enums, sequences, tables, domains, objects, extensions),
                         sorted(set(warnings)))


def not_member(catalog: str, oid: str) -> str:
    """SQL: the object `oid` of `catalog` was NOT created by an extension (decision 71: an extension's own
    objects are not captured one by one; they come back with the extension)."""
    return (f"NOT EXISTS (SELECT 1 FROM pg_depend xd WHERE xd.classid = '{catalog}'::regclass "
            f"AND xd.objid = {oid} AND xd.deptype = 'e')")


def _capture_extensions(conn, ns: int, needed: set[str], problems: list[str]) -> dict[str, Extension]:
    """Extensions installed in the schema, those in other schemas that the schema uses (`needed`), and
    everything they require; in creation order.  plpgsql is part of every database and never listed."""
    rows = {name: (version, schema, nsp, config, requires) for name, version, schema, nsp, config, requires in
            conn.execute("""
        SELECT x.extname, x.extversion, n.nspname, x.extnamespace, x.extconfig IS NOT NULL,
               ARRAY(SELECT r.extname::text FROM pg_depend d JOIN pg_extension r ON r.oid = d.refobjid
                     WHERE d.classid = 'pg_extension'::regclass AND d.objid = x.oid
                       AND d.refclassid = 'pg_extension'::regclass ORDER BY 1)
        FROM pg_extension x JOIN pg_namespace n ON n.oid = x.extnamespace
        WHERE x.extname <> 'plpgsql'""")}
    wanted = {n for n, r in rows.items() if r[2] == ns} | (needed & set(rows))
    todo = list(wanted)
    while todo:                                    # what they require comes along
        for r in rows[todo.pop()][4]:
            if r not in wanted and r in rows:
                wanted.add(r)
                todo.append(r)
    out: dict[str, Extension] = {}

    def place(n: str, path: tuple[str, ...] = ()) -> None:
        if n in out or n in path:
            return
        for r in rows[n][4]:
            if r in rows:
                place(r, path + (n,))
        version, schema, _, config, requires = rows[n]
        if config:
            problems.append(f"extension {n}: it keeps data of its own in configuration tables (like PostGIS's "
                            f"spatial_ref_sys), which pgv does not version: not supported")
        if schema == "pg_catalog":
            problems.append(f"extension {n} is installed in pg_catalog: not supported")
        out[n] = Extension(n, version, schema, tuple(sorted(requires)), extension_members_digest(conn, n))
    for n in sorted(wanted):
        place(n)
    return out


_REL_KIND = {"v": "view", "m": "materialized view", "f": "foreign table", "c": "composite type"}


def _check_relations(conn, ns: int, problems: list[str], warnings: list[str]) -> None:
    rows = conn.execute("""
        SELECT c.relname, c.relkind::text, c.relpersistence::text, c.relispartition, c.relrowsecurity,
               c.relforcerowsecurity, c.reloptions, c.reltablespace <> 0, c.relacl IS NOT NULL,
               c.relreplident::text,
               -- old-style inheritance (INHERITS): a parent or child that is not a partitioned table/index
               EXISTS (SELECT 1 FROM pg_inherits i JOIN pg_class p ON p.oid = i.inhparent
                       WHERE (i.inhrelid = c.oid OR i.inhparent = c.oid) AND p.relkind NOT IN ('p', 'I')),
               obj_description(c.oid, 'pg_class') IS NOT NULL,
               (SELECT x.extname FROM pg_depend d JOIN pg_extension x ON x.oid = d.refobjid
                WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e'),
               -- a partition whose parent, or a partitioned table with a partition, in ANOTHER schema
               EXISTS (SELECT 1 FROM pg_inherits i JOIN pg_class o ON o.oid = CASE WHEN i.inhrelid = c.oid
                       THEN i.inhparent ELSE i.inhrelid END
                       WHERE (i.inhrelid = c.oid OR i.inhparent = c.oid) AND o.relnamespace <> c.relnamespace)
        FROM pg_class c WHERE c.relnamespace = %s ORDER BY c.relname""", (ns,)).fetchall()
    for (name, kind, persistence, is_partition, rls, force_rls, options, tablespace, acl, replident,
         inherits, comment, extension, elsewhere) in rows:
        if extension is not None:
            # an extension's own table or sequence holds rows that are the extension's business (and
            # its "configuration tables" hold the user's): not versioned.  Its other relations (views,
            # composite types) come back with the extension.
            if kind in ("r", "p", "S"):
                problems.append(f"{'sequence' if kind == 'S' else 'table'} {name}: it belongs to extension "
                                f"{extension}, and pgv does not version an extension's own rows: not supported")
            continue
        if kind in ("v", "m", "c"):             # captured by objects.py (views; composite types, decision 56)
            if acl:
                warnings.append(f"{_REL_KIND[kind]} {name}: GRANTs are not preserved")
            if tablespace:
                problems.append(f"{_REL_KIND[kind]} {name}: a non-default tablespace is not supported")
            continue
        if kind in _REL_KIND:
            problems.append(f"{name}: {_REL_KIND[kind]}s are not supported")
            continue
        if kind not in ("r", "S", "i", "p", "I"):
            problems.append(f"{name}: relation kind {kind!r} is not supported")
            continue
        what = {"r": "table", "S": "sequence", "i": "index", "p": "table", "I": "index"}[kind]
        if persistence == "u":
            problems.append(f"{what} {name}: UNLOGGED {what}{'es' if what == 'index' else 's'} are not supported")
        if persistence == "t":
            problems.append(f"{what} {name}: temporary objects cannot be versioned")
        if inherits:
            problems.append(f"{what} {name}: table inheritance (INHERITS) is not supported (declarative "
                            f"partitioning, PARTITION BY, is)")
        if elsewhere and kind in ("r", "p"):
            problems.append(f"table {name}: a partition and its partitioned table in different schemas are "
                            f"not supported")
        if options and kind not in ("i", "I"):            # index options are part of pg_get_indexdef's text
            problems.append(f"{what} {name}: storage parameters {options} are not supported")
        if tablespace:
            problems.append(f"{what} {name}: a non-default tablespace is not supported")
        if acl and kind not in ("i", "I"):
            warnings.append(f"{what} {name}: GRANTs are not preserved")
        if kind == "r" and replident != "d":
            warnings.append(f"table {name}: REPLICA IDENTITY setting is not preserved")


def _check_other_objects(conn, ns: int, problems: list[str], warnings: list[str]) -> None:
    for (name, typtype) in conn.execute(f"""
            SELECT t.typname, t.typtype::text FROM pg_type t
            WHERE t.typnamespace = %s AND t.typtype NOT IN ('e', 'd')    -- enums, domains: captured
              AND NOT (t.typtype = 'b' AND t.typcategory = 'A')   -- automatic array types
              AND t.typtype <> 'c'      -- row types of tables; standalone composites are reported as relations
              AND {not_member('pg_type', 't.oid')}
            ORDER BY 1""", (ns,)):
        what = {"d": "domain", "r": "range type", "m": "multirange type", "b": "base type"}.get(typtype, "type")
        if typtype in ("m", "r"):
            continue                          # range types: captured by objects.py (decision 56)
        problems.append(f"{what} {name}: {what}s are not supported")
    for (table, name) in conn.execute("""
            SELECT c.relname, r.rulename FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class
            WHERE c.relnamespace = %s AND c.relkind = 'r' ORDER BY 1, 2""", (ns,)):
        problems.append(f"table {table}: rule {name} is not supported")
    for catalog, column, what in (("pg_operator", "oprnamespace", "operator"),
                                  ("pg_opclass", "opcnamespace", "operator class"),
                                  ("pg_opfamily", "opfnamespace", "operator family"),
                                  ("pg_collation", "collnamespace", "collation"),
                                  ("pg_conversion", "connamespace", "conversion"),
                                  ("pg_ts_config", "cfgnamespace", "text search configuration"),
                                  ("pg_ts_dict", "dictnamespace", "text search dictionary"),
                                  ("pg_statistic_ext", "stxnamespace", "extended statistics object")):
        n = conn.execute(f"SELECT count(*) FROM {catalog} o WHERE {column} = %s "
                         f"AND {not_member(catalog, 'o.oid')}", (ns,)).fetchone()[0]
        if n:
            problems.append(f"{n} {what}(s) defined in the schema: not supported")
    n = conn.execute("SELECT count(*) FROM pg_default_acl WHERE defaclnamespace = %s", (ns,)).fetchone()[0]
    if n:
        warnings.append("ALTER DEFAULT PRIVILEGES for the schema are not preserved")
    for (name,) in conn.execute("""
            SELECT t.typname FROM pg_type t WHERE t.typnamespace = %s AND t.typtype = 'e'
              AND t.typacl IS NOT NULL""", (ns,)):
        warnings.append(f"type {name}: GRANTs are not preserved")


def _check_external_dependencies(conn, ns: int, schema: str, problems: list[str], needed: set[str]) -> None:
    """Anything in the schema that depends on an object in ANOTHER schema
    (except PostgreSQL's built-in pg_catalog) cannot be restored on its own:
    a sequence or table elsewhere, a type or function of another schema...
    Except (decision 71) an object an EXTENSION created there: then the extension is needed (`needed`)
    and comes back with the schema.  An extension's own objects are its business and not checked."""
    rows = conn.execute(f"""
        WITH ours(classid, objid) AS (
            SELECT 'pg_class'::regclass, oid FROM pg_class c WHERE relnamespace = %(ns)s
                      AND {not_member('pg_class', 'c.oid')}
            UNION ALL SELECT 'pg_type'::regclass, oid FROM pg_type t WHERE typnamespace = %(ns)s
                      AND {not_member('pg_type', 't.oid')}
            UNION ALL SELECT 'pg_constraint'::regclass, oid FROM pg_constraint WHERE connamespace = %(ns)s
            UNION ALL SELECT 'pg_attrdef'::regclass, d.oid FROM pg_attrdef d
                      JOIN pg_class c ON c.oid = d.adrelid WHERE c.relnamespace = %(ns)s
            UNION ALL SELECT 'pg_rewrite'::regclass, r.oid FROM pg_rewrite r
                      JOIN pg_class c ON c.oid = r.ev_class WHERE c.relnamespace = %(ns)s
            UNION ALL SELECT 'pg_proc'::regclass, oid FROM pg_proc p WHERE pronamespace = %(ns)s
                      AND {not_member('pg_proc', 'p.oid')}
            UNION ALL SELECT 'pg_trigger'::regclass, t.oid FROM pg_trigger t
                      JOIN pg_class c ON c.oid = t.tgrelid WHERE c.relnamespace = %(ns)s
                      AND NOT (t.tgname IN ('pgv_track', 'pgv_track_truncate') AND EXISTS (SELECT 1 FROM pg_proc tp WHERE tp.oid = t.tgfoid AND tp.pronamespace = to_regnamespace('pgv_track')))
            UNION ALL SELECT 'pg_policy'::regclass, p.oid FROM pg_policy p
                      JOIN pg_class c ON c.oid = p.polrelid WHERE c.relnamespace = %(ns)s)
        SELECT DISTINCT (pg_identify_object(d.classid, d.objid, d.objsubid)).identity,
               d.deptype::text, r.type, r.identity,
               (SELECT x.extname FROM pg_depend xe JOIN pg_extension x ON x.oid = xe.refobjid
                WHERE xe.classid = d.refclassid AND xe.objid = d.refobjid AND xe.deptype = 'e'
                  AND xe.refclassid = 'pg_extension'::regclass)
        FROM pg_depend d JOIN ours o ON o.classid = d.classid AND o.objid = d.objid,
             LATERAL pg_identify_object(d.refclassid, d.refobjid, d.refobjsubid) r
        WHERE d.deptype IN ('n', 'a', 'e', 'x')
          -- pg_identify_object() returns the schema name QUOTED when it needs quotes ("App")
          AND (d.deptype IN ('e', 'x')
               OR (r.schema IS NOT NULL AND r.schema NOT IN ('pg_catalog', quote_ident(%(schema)s))))
        ORDER BY 1, 4""", {"ns": ns, "schema": schema}).fetchall()
    for obj, deptype, ref_type, ref, extension in rows:
        if deptype == "x":
            problems.append(f"{obj} is marked as depending on {ref} (ALTER ... DEPENDS ON EXTENSION): not supported")
        elif deptype == "e":
            problems.append(f"{obj} was added to extension {ref} (ALTER EXTENSION ... ADD): not supported")
        elif extension is not None:
            needed.add(extension)                  # an extension's object in another schema: it comes along
        else:
            problems.append(f"{obj} depends on {ref_type} {ref} outside schema {schema!r}")


def _capture_enums(conn, ns: int) -> dict[str, tuple[str, ...]]:
    rows = conn.execute(f"""
        SELECT t.typname, array_agg(e.enumlabel::text ORDER BY e.enumsortorder)
        FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid
        WHERE t.typnamespace = %s AND {not_member('pg_type', 't.oid')} GROUP BY t.typname""", (ns,)).fetchall()
    out = {name: tuple(labels) for name, labels in rows}
    for (name,) in conn.execute(f"""SELECT typname FROM pg_type WHERE typnamespace = %s AND typtype = 'e'
                                   AND {not_member('pg_type', 'pg_type.oid')}
                                   AND NOT EXISTS (SELECT 1 FROM pg_enum WHERE enumtypid = pg_type.oid)""", (ns,)):
        out[name] = ()                    # an enum with no labels yet is legal
    return dict(sorted(out.items()))


def type_extension_sql(oid: str) -> str:
    """SQL: the name of the extension that created type `oid`, or NULL."""
    return (f"(SELECT x.extname FROM pg_depend xt JOIN pg_extension x ON x.oid = xt.refobjid "
            f"WHERE xt.classid = 'pg_type'::regclass AND xt.objid = {oid} AND xt.deptype = 'e' "
            f"AND xt.refclassid = 'pg_extension'::regclass)")


def _type_ok(name: str, kind: str, nsp: int, ns: int, pg_catalog: int, domains_here: set[str],
             extension: str | None = None) -> bool:
    """Can a value of this (scalar) type be saved exactly?"""
    if extension is not None:                     # decision 71: only the extension types pgv has tested
        return kind == "b" and (extension, name) in SUPPORTED_EXTENSION_TYPES
    if nsp == pg_catalog:
        return (kind == "b" and name in SUPPORTED_BASE_TYPES) or (kind in ("r", "m") and name in SUPPORTED_RANGE_TYPES)
    return nsp == ns and (kind in ("e", "r", "m") or (kind == "d" and name in domains_here) or kind == "c")


def _capture_domains(conn, ns: int, problems: list[str], warnings: list[str]) -> dict[str, Domain]:
    """Domains of the schema, ordered so that a domain comes after the domain it is based on."""
    pg_catalog = conn.execute("SELECT 'pg_catalog'::regnamespace::oid").fetchone()[0]
    rows = conn.execute(f"""
        SELECT t.oid, t.typname, format_type(t.typbasetype, t.typtypmod), t.typnotnull,
               pg_get_expr(t.typdefaultbin, 0), t.typcollation <> bt.typcollation,
               bt.typname, bt.typtype::text, bt.typnamespace, (bt.typcategory = 'A'),
               et.typname, et.typtype::text, et.typnamespace, t.typacl IS NOT NULL,
               {type_extension_sql('coalesce(et.oid, bt.oid)')}
        FROM pg_type t
        JOIN pg_type bt ON bt.oid = t.typbasetype
        LEFT JOIN pg_type et ON et.oid = bt.typelem AND bt.typcategory = 'A'
        WHERE t.typnamespace = %s AND t.typtype = 'd' AND {not_member('pg_type', 't.oid')}
        ORDER BY t.typname""", (ns,)).fetchall()
    names = {r[1] for r in rows}
    found: dict[str, tuple[Domain, str | None]] = {}
    for (oid, name, base, not_null, default, collation, bname, bkind, bns, is_array,
         ename, ekind, ens, acl, extension) in rows:
        where = f"domain {name}"
        sname, skind, sns = (ename, ekind, ens) if is_array else (bname, bkind, bns)
        ok = True
        if not _type_ok(sname, skind, sns, ns, pg_catalog, names, extension):
            problems.append(f"{where}: its base type {base} is not supported" + _extension_note(extension))
            ok = False
        if collation:
            problems.append(f"{where}: a non-default collation is not supported")
            ok = False
        checks = []
        for cname, cdef, valid in conn.execute("""
                SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint
                WHERE contypid = %s AND contype = 'c' ORDER BY conname""", (oid,)):
            if not valid:
                problems.append(f"{where}: constraint {cname} is NOT VALID (not every value was checked)")
                ok = False
            checks.append((cname, cdef))
        if acl:
            warnings.append(f"{where}: GRANTs are not preserved")
        if ok:
            found[name] = (Domain(name, base, bool(not_null), default, tuple(checks)),
                           sname if skind == "d" and sns == ns else None)
    ordered: dict[str, Domain] = {}

    def place(n: str, path: tuple[str, ...] = ()) -> None:
        if n in ordered or n not in found:
            return
        if n in path:                                   # PostgreSQL forbids this, but never loop
            problems.append(f"domain {n} is based on itself")
            return
        dep = found[n][1]
        if dep is not None:
            place(dep, path + (n,))
        ordered[n] = found[n][0]
    for n in sorted(found):
        place(n)
    return ordered


def _capture_sequences(conn, ns: int, problems: list[str], warnings: list[str]) -> dict[str, Sequence]:
    rows = conn.execute("""
        SELECT c.relname, format_type(s.seqtypid, NULL), s.seqstart, s.seqincrement, s.seqmin, s.seqmax,
               s.seqcache, s.seqcycle, oc.relnamespace, oc.relname, a.attname, d.deptype::text
        FROM pg_sequence s
        JOIN pg_class c ON c.oid = s.seqrelid
        LEFT JOIN pg_depend d ON d.classid = 'pg_class'::regclass AND d.objid = c.oid
                             AND d.refclassid = 'pg_class'::regclass AND d.refobjsubid > 0
                             AND d.deptype IN ('a', 'i')
        LEFT JOIN pg_class oc ON oc.oid = d.refobjid
        LEFT JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
        WHERE c.relnamespace = %s ORDER BY c.relname""", (ns,)).fetchall()
    out: dict[str, Sequence] = {}
    for name, dtype, start, inc, mn, mx, cache, cycle, owner_ns, owner, col, deptype in rows:
        if dtype not in SEQUENCE_TYPES:
            problems.append(f"sequence {name}: type {dtype} is not supported")
            continue
        if owner is not None and owner_ns != ns:
            problems.append(f"sequence {name} is owned by a table in another schema")
            continue
        out[name] = Sequence(name, dtype, int(start), int(inc), int(mn), int(mx), int(cache), bool(cycle),
                             (owner, col) if owner else None, deptype == "i")
    return out


def _capture_tables(conn, ns: int, schema: str, enums: dict[str, tuple[str, ...]],
                    problems: list[str], warnings: list[str],
                    chosen: dict[str, tuple[str, tuple[str, ...]]]) -> dict[str, Table]:
    tables: dict[str, Table] = {}
    # plain tables and partitioned ROOTS; partitions belong to their root (decision 72)
    rels = conn.execute(f"SELECT c.oid, c.relname, c.relkind = 'p' FROM pg_class c WHERE c.relnamespace = %s "
                        f"AND c.relkind IN ('r', 'p') AND NOT c.relispartition AND {not_member('pg_class', 'c.oid')} "
                        f"ORDER BY c.relname", (ns,)).fetchall()
    for oid, name, partitioned in rels:
        gens: list[GeneratedColumn] = []
        cols = _capture_columns(conn, oid, name, ns, enums, problems, warnings, gens)
        pk = _primary_key(conn, oid)
        source = None
        if pk is None:
            found = _chosen_key(conn, oid, schema, name, chosen.get(name), problems, warnings)
            if found is not None:
                pk, source = found
        elif name in chosen:
            warnings.append(f"table {name}: it has a primary key now, which identifies its rows from here on "
                            f"(the chosen key {chosen[name][0]} is no longer used; record identities do not "
                            f"carry over to the new key)")
        cons = _capture_constraints(conn, oid, name, ns, problems)
        idx = _capture_indexes(conn, oid, name, problems, warnings)
        keys_ok = _generated_in_keys(conn, oid, name, gens, pk, source, problems)
        partition_by, parts = None, ()
        if partitioned:
            partition_by, parts = _capture_partitions(conn, oid, name, ns, cols or [], problems)
        if cols is not None and pk is not None and keys_ok:
            tables[name] = Table(name, tuple(cols), pk, tuple(cons), tuple(idx), source, tuple(gens),
                                 partition_by, parts)
    return tables


def unique_key_candidates(conn, oid: int) -> dict[str, tuple[tuple[str, ...], bool]]:
    """UNIQUE constraints of a table: name -> (columns in key order, every column NOT NULL)."""
    return {name: (tuple(cols), bool(all_nn)) for name, cols, all_nn in conn.execute("""
        SELECT con.conname, array_agg(a.attname::text ORDER BY k.ord), bool_and(a.attnotnull)
        FROM pg_constraint con
        CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY k(attnum, ord)
        JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
        WHERE con.conrelid = %s AND con.contype = 'u' GROUP BY con.conname ORDER BY con.conname""", (oid,))}


def _chosen_key(conn, oid: int, schema: str, table: str, choice: tuple[str, tuple[str, ...]] | None,
                problems: list[str], warnings: list[str]) -> tuple[tuple[str, ...], str] | None:
    """The key of a table without a primary key (decision 55, with the user's amendment)."""
    cands = unique_key_candidates(conn, oid)
    if choice is None:
        usable = [n for n, (_, nn) in cands.items() if nn]
        problems.append(f"table {table}: has no primary key; " + (
            f"choose a UNIQUE constraint to identify its rows with `pgv key set {table} CONSTRAINT` "
            f"(usable: {', '.join(usable)})" if usable else
            "and no UNIQUE constraint over NOT NULL columns that could identify its rows"))
        return None
    cname, cols = choice
    if cands.get(cname) == (tuple(cols), True):
        return tuple(cols), cname                      # the chosen constraint is intact
    # The constraint was removed or changed: WARN (the user's amendment to decision 55), and keep
    # identifying rows by the recorded columns only while the data still allows it.
    what = ("was removed" if cname not in cands else
            f"now covers ({', '.join(cands[cname][0])})" if cands[cname][0] != tuple(cols) else
            "now allows NULL in one of its columns")
    warnings.append(f"table {table}: the UNIQUE constraint {cname} chosen as its versioning key {what}. pgv keeps "
                    f"identifying its rows by ({', '.join(cols)}) only while they stay unique and not NULL; "
                    f"restore the constraint, or choose another one with `pgv key set {table} CONSTRAINT`")
    present = {r[0] for r in conn.execute("SELECT attname::text FROM pg_attribute WHERE attrelid = %s "
                                          "AND attnum > 0 AND NOT attisdropped", (oid,))}
    if not set(cols) <= present:
        problems.append(f"table {table}: a column of its chosen key ({', '.join(cols)}) no longer exists; "
                        f"choose another key with `pgv key set {table} CONSTRAINT`")
        return None
    t = sql.Identifier(schema, table)
    key = sql.SQL(", ").join(map(sql.Identifier, cols))
    has_null = conn.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {} WHERE {})").format(
        t, sql.SQL(" OR ").join(sql.SQL("{} IS NULL").format(sql.Identifier(c)) for c in cols))).fetchone()[0]
    has_dup = conn.execute(sql.SQL("SELECT EXISTS (SELECT 1 FROM {} GROUP BY {} HAVING count(*) > 1)").format(
        t, key)).fetchone()[0]
    if has_null or has_dup:
        problems.append(f"table {table}: without its constraint {cname}, "
                        + ("two rows now share a key" if has_dup else "a key column now holds NULL")
                        + f" in ({', '.join(cols)}); pgv cannot tell those rows apart and will not guess. Fix "
                          f"the data and restore the constraint, or choose another key")
        return None
    return tuple(cols), cname


def _capture_columns(conn, oid: int, table: str, ns: int, enums, problems, warnings,
                     generated_out: list[GeneratedColumn] | None = None) -> list[Column] | None:
    """The data columns; generated ones (decision 70) go to `generated_out`, with their positions."""
    rows = conn.execute(f"""
        SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull, a.attidentity::text,
               a.attgenerated::text, pg_get_expr(d.adbin, d.adrelid),
               t.typname, t.typtype::text, t.typnamespace, (t.typcategory = 'A'),
               et.typname, et.typtype::text, et.typnamespace,
               a.attcollation <> t.typcollation, a.attstorage <> t.typstorage, a.attcompression <> '',
               -- PostgreSQL 18 stores an internal "pg_attver=<n>" entry in every column's options (it
               -- cannot be set by DDL and is not the user's): only the user's own options count
               EXISTS (SELECT 1 FROM unnest(a.attoptions) o WHERE o NOT LIKE 'pg\\_attver=%%'),
               a.attacl IS NOT NULL, col_description(a.attrelid, a.attnum) IS NOT NULL,
               {type_extension_sql('coalesce(et.oid, t.oid)')}
        FROM pg_attribute a
        JOIN pg_type t ON t.oid = a.atttypid
        LEFT JOIN pg_type et ON et.oid = t.typelem AND t.typcategory = 'A'
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum""", (oid,)).fetchall()
    cols: list[Column] = []
    ok = True
    pg_catalog = conn.execute("SELECT 'pg_catalog'::regnamespace::oid").fetchone()[0]
    for position, (col, type_sql, not_null, identity, generated, default, tname, tkind, tns, is_array,
                   ename, ekind, ens, collation, storage, compression, options, acl, comment,
                   extension) in enumerate(rows):
        where = f"column {table}.{col}"
        if generated and generated not in GENERATED_KINDS:
            problems.append(f"{where}: generated column kind {generated!r} is not supported")
            ok = False
        name, kind, nsp = (ename, ekind, ens) if is_array else (tname, tkind, tns)
        if extension is not None:
            if not _type_ok(name, kind, nsp, ns, pg_catalog, set(), extension):
                problems.append(f"{where}: type {type_sql} is not supported" + _extension_note(extension))
                ok = False
        elif kind == "e":
            if nsp != ns:
                problems.append(f"{where}: enum type {type_sql} is defined in another schema")
                ok = False
        elif kind == "d" and nsp == ns:
            pass                     # the domain itself is checked (and refused if needed) by _capture_domains
        elif kind in ("c", "r", "m") and nsp == ns and (kind != "c" or conn.execute(
                "SELECT c.relkind = 'c' FROM pg_type t JOIN pg_class c ON c.oid = t.typrelid "
                "WHERE t.typname = %s AND t.typnamespace = %s", (name, nsp)).fetchone()[0]):
            pass                     # a composite / range type of the schema: checked by objects.py (decision 56)
        elif not (nsp == pg_catalog and ((kind == "b" and name in SUPPORTED_BASE_TYPES)
                                         or (kind in ("r", "m") and name in SUPPORTED_RANGE_TYPES))):
            what = {"d": "domain", "c": "composite type", "r": "range type", "m": "multirange type",
                    "p": "pseudo-type"}.get(kind or "", "type")
            problems.append(f"{where}: {what} {type_sql} is not supported")
            ok = False
        if collation:
            problems.append(f"{where}: a non-default collation is not supported")
            ok = False
        if storage or compression:
            problems.append(f"{where}: a non-default STORAGE/COMPRESSION setting is not supported")
            ok = False
        if options:
            problems.append(f"{where}: column options (ALTER COLUMN ... SET (...)) are not supported")
            ok = False
        if acl:
            warnings.append(f"{where}: column GRANTs are not preserved")
        if generated in GENERATED_KINDS:
            if generated_out is not None:          # the formula, never the values (decision 70)
                generated_out.append(GeneratedColumn(col, type_sql, default, GENERATED_KINDS[generated], position,
                                                     bool(not_null)))
            continue
        cols.append(Column(col, type_sql, bool(not_null), None if identity else default,
                           IDENTITY_KINDS.get(identity) if identity else None))
    return cols if ok else None


def _generated_in_keys(conn, oid: int, table: str, gens: list[GeneratedColumn], pk: tuple[str, ...] | None,
                       source: str | None, problems: list[str]) -> bool:
    """Generated columns' values are not saved, so they cannot identify rows or link tables (decision 70)."""
    names = {g.name for g in gens}
    ok = True
    if pk and names & set(pk):
        what = f"its chosen key {source}" if source else "its primary key"
        problems.append(f"table {table}: {what} uses generated column(s) {sorted(names & set(pk))}, whose values "
                        f"pgv does not save")
        ok = False
    for con, other in conn.execute("""
            SELECT con.conname, con.conrelid::regclass::text FROM pg_constraint con
            JOIN pg_attribute a ON a.attnum = ANY (CASE WHEN con.conrelid = %(t)s THEN con.conkey ELSE con.confkey END)
                               AND a.attrelid = %(t)s
            WHERE con.contype = 'f' AND (con.conrelid = %(t)s OR con.confrelid = %(t)s) AND a.attgenerated <> ''
            GROUP BY 1, 2 ORDER BY 1""", {"t": oid}):
        problems.append(f"table {table}: foreign key {con} (on {other}) uses a generated column, whose values pgv "
                        f"does not save")
        ok = False
    return ok


def _primary_key(conn, oid: int) -> tuple[str, ...] | None:
    rows = conn.execute("""
        SELECT array_agg(a.attname::text ORDER BY k.ord), array_agg(t.typname::text ORDER BY k.ord)
        FROM pg_constraint con
        CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY k(attnum, ord)
        JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
        JOIN pg_type t ON t.oid = a.atttypid
        WHERE con.conrelid = %s AND con.contype = 'p' GROUP BY con.oid""", (oid,)).fetchall()
    if not rows:
        return None
    names, _types = rows[0]
    # Any key made of supported column types works (decisions 44, 45): one integer column is
    # chunked by key ranges, one uuid column by its leading bits, anything else by a hash of the key.
    # (The columns' types themselves are checked with all other columns.)
    return tuple(names)


def default_not_null_name(table: str, column: str) -> str:
    """The name PostgreSQL 18 gives `column NOT NULL` (ChooseConstraintName + makeObjectName): table_column_not_null,
    shortening the LONGER of table and column one character at a time until it fits in 63 bytes (whole UTF-8
    characters only).  (If that name is already taken PostgreSQL appends a number; pgv then refuses, see below.)"""
    label, room = "not_null", 63 - len("_not_null") - 1
    t, c = table.encode(), column.encode()
    tn, cn = len(t), len(c)
    while tn + cn > room:
        if tn > cn:
            tn -= 1
        else:
            cn -= 1

    def clip(b: bytes, n: int) -> str:
        return b[:n].decode("utf-8", "ignore")          # drop a split multi-byte character, like pg_mbcliplen
    return f"{clip(t, tn)}_{clip(c, cn)}_{label}"


def _capture_constraints(conn, oid: int, table: str, ns: int, problems: list[str]) -> list[Constraint]:
    out: list[Constraint] = []
    for name, kind, definition, validated, ref_ns, ref_table, column, no_inherit in conn.execute("""
            SELECT con.conname, con.contype::text, pg_get_constraintdef(con.oid), con.convalidated,
                   rc.relnamespace, rc.relname,
                   (SELECT a.attname FROM pg_attribute a WHERE a.attrelid = con.conrelid AND a.attnum = con.conkey[1]),
                   con.connoinherit
            FROM pg_constraint con LEFT JOIN pg_class rc ON rc.oid = con.confrelid
            WHERE con.conrelid = %s ORDER BY con.conname""", (oid,)):
        where = f"table {table}: constraint {name}"
        if kind == "n":
            # PostgreSQL 18 stores NOT NULL as a named constraint.  pgv records NOT NULL on the column and
            # recreates it with "column ... NOT NULL", which makes PostgreSQL create this constraint again,
            # so it is accepted when the restore gives back exactly the same thing (decision 69).
            if not validated:
                problems.append(f"{where}: NOT VALID constraints are not supported (validate it first)")
            elif no_inherit:
                problems.append(f"{where}: NOT NULL ... NO INHERIT is not supported")
            elif name != default_not_null_name(table, column):
                problems.append(f"{where}: a NOT NULL constraint with its own name is not supported (pgv would "
                                f"recreate it as {default_not_null_name(table, column)!r}; this also happens after "
                                f"a table or column rename). Rename it: ALTER TABLE {table} RENAME CONSTRAINT "
                                f"{name} TO {default_not_null_name(table, column)}")
            continue
        if kind not in CONSTRAINT_KINDS:
            problems.append(f"{where}: constraint type {kind!r} is not supported")
            continue
        if not validated:
            problems.append(f"{where}: NOT VALID constraints are not supported (validate it first)")
            continue
        if kind == "f" and ref_ns != ns:
            problems.append(f"{where}: references {ref_table} in another schema")
            continue
        out.append(Constraint(name, kind, definition))
    return out


def _capture_indexes(conn, oid: int, table: str, problems: list[str], warnings: list[str]) -> list[Index]:
    out: list[Index] = []
    for name, definition, valid, ready, clustered, owned_by_constraint, comment in conn.execute("""
            SELECT c.relname, pg_get_indexdef(i.indexrelid), i.indisvalid, i.indisready, i.indisclustered,
                   EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conindid = i.indexrelid
                           AND con.conrelid = i.indrelid AND con.contype IN ('p', 'u', 'x')),
                   obj_description(i.indexrelid, 'pg_class') IS NOT NULL
            FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
            WHERE i.indrelid = %s ORDER BY c.relname""", (oid,)):
        if not valid or not ready:
            problems.append(f"table {table}: index {name} is invalid (a failed CREATE INDEX CONCURRENTLY?); "
                            f"drop or REINDEX it first")
            continue
        if clustered:
            warnings.append(f"table {table}: the CLUSTER mark on index {name} is not preserved")
        if owned_by_constraint:
            continue                       # recreated by its constraint
        out.append(Index(name, definition))
    return out


def _extension_note(extension: str | None) -> str:
    if extension is None:
        return ""
    tested = sorted(f"{t} ({e})" for e, t in SUPPORTED_EXTENSION_TYPES)
    return (f" (it is a type of extension {extension}; pgv only accepts extension types whose values it has "
            f"tested to round-trip exactly: {', '.join(tested)})")


def order_extensions(extensions: dict[str, Extension]) -> dict[str, Extension]:
    """Creation order: every extension after the ones it requires (stable: by name).  Used after a merge,
    which combines extensions from two branches."""
    out: dict[str, Extension] = {}

    def place(n: str, path: tuple[str, ...] = ()) -> None:
        if n in out or n in path or n not in extensions:
            return
        for r in extensions[n].requires:
            place(r, path + (n,))
        out[n] = extensions[n]
    for n in sorted(extensions):
        place(n)
    return out


def extension_members_digest(conn, name: str) -> str:
    """SHA-256 of the sorted identities of every object extension `name` owns (Extension.members)."""
    import hashlib
    rows = conn.execute("""
        SELECT (pg_identify_object(d.classid, d.objid, d.objsubid)).identity || ' (' ||
               (pg_identify_object(d.classid, d.objid, d.objsubid)).type || ')'
        FROM pg_depend d JOIN pg_extension x ON x.oid = d.refobjid
        WHERE d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e' AND x.extname = %s""", (name,)).fetchall()
    h = hashlib.sha256()
    for (line,) in sorted(rows):              # sorted by Python, never by a collation
        h.update(line.encode() + b"\n")
    return h.hexdigest()


def _encode_partition(p: Partition) -> dict:
    return {"name": p.name, "parent": p.parent, "bound": p.bound, "partition_by": p.partition_by,
            "not_null_names": [list(x) for x in p.not_null_names], "attached": [list(x) for x in p.attached],
            "constraints": [{"name": c.name, "kind": c.kind, "definition": c.definition} for c in p.constraints],
            "indexes": [{"name": i.name, "definition": i.definition} for i in p.indexes]}


def _decode_partition(x: object, table: str) -> Partition:
    where = f"partition of {table}"
    require_fields(x, {"name", "parent", "bound", "partition_by", "not_null_names", "attached", "constraints",
                       "indexes"}, where)

    def pairs(v, n: int, what: str) -> tuple:
        out = []
        for item in req_list(v, what):
            item = req_list(item, what)
            if len(item) != n:
                raise ManifestFormatError(f"{where}: each {what} entry has {n} parts")
            out.append(tuple(req_str(s, what) for s in item))
        return tuple(out)
    attached = pairs(x["attached"], 4, "attached object")
    if any(a[0] not in ("key", "index") for a in attached):
        raise ManifestFormatError(f"{where}: an attached object is a key or an index")
    cons = []
    for c in req_list(x["constraints"], f"{where} constraints"):
        require_fields(c, {"name", "kind", "definition"}, f"constraint of a {where}")
        if c["kind"] not in CONSTRAINT_KINDS:
            raise ManifestFormatError(f"constraint kind {c['kind']!r} is not one of {CONSTRAINT_KINDS}")
        cons.append(Constraint(req_str(c["name"], "constraint name"), c["kind"],
                               req_str(c["definition"], "constraint definition")))
    idx = [Index(req_str(i["name"], "index name"), req_str(i["definition"], "index definition"))
           for i in (require_fields(i, {"name", "definition"}, f"index of a {where}")
                     for i in req_list(x["indexes"], f"{where} indexes"))]
    return Partition(req_str(x["name"], "partition name"), req_str(x["parent"], "partition parent"),
                     req_str(x["bound"], "partition bound"), _opt_str(x["partition_by"], "partition key"),
                     pairs(x["not_null_names"], 2, "NOT NULL name"), attached, tuple(cons), tuple(idx))


def _check_partition_tree(t: Table) -> None:
    """Every partition's parent comes before it (the root first), names are unique."""
    known = {t.name: t.partition_by}
    for p in t.partitions:
        if p.name in known:
            raise ManifestFormatError(f"table {t.name}: partition {p.name} appears twice")
        if known.get(p.parent, None) is None:
            raise ManifestFormatError(f"table {t.name}: partition {p.name} comes before its parent {p.parent}, "
                                      f"or its parent is not partitioned")
        known[p.name] = p.partition_by


_COLUMN_SHAPE = """
    SELECT a.attname::text, format_type(a.atttypid, a.atttypmod), a.attnotnull, a.attidentity::text,
           a.attgenerated::text, pg_get_expr(d.adbin, d.adrelid)
    FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum"""


def _capture_partitions(conn, root: int, table: str, ns: int, cols: list[Column],
                        problems: list[str]) -> tuple[str, tuple[Partition, ...]]:
    """The partition tree of `root` (decision 72): parents before their partitions, then by name."""
    (partition_by,) = conn.execute("SELECT pg_get_partkeydef(%s)", (root,)).fetchone()
    if any(c.identity for c in cols):
        problems.append(f"table {table}: an identity column in a partitioned table is not supported (use a "
                        f"sequence DEFAULT, like serial)")
    shape = conn.execute(_COLUMN_SHAPE, (root,)).fetchall()
    rows = conn.execute("""
        WITH RECURSIVE tree(oid, parent, depth) AS (
            SELECT i.inhrelid, i.inhparent, 1 FROM pg_inherits i WHERE i.inhparent = %s
            UNION ALL
            SELECT i.inhrelid, i.inhparent, t.depth + 1 FROM pg_inherits i JOIN tree t ON i.inhparent = t.oid)
        SELECT c.oid, c.relname, p.relname, c.relkind::text, pg_get_expr(c.relpartbound, c.oid),
               CASE WHEN c.relkind = 'p' THEN pg_get_partkeydef(c.oid) END
        FROM tree t JOIN pg_class c ON c.oid = t.oid JOIN pg_class p ON p.oid = t.parent
        ORDER BY t.depth, c.relname""", (root,)).fetchall()
    leaves: dict[str, set[str]] = {}            # leaf partition -> definitions of the foreign keys it has
    inherited_fks: dict[str, set[str]] = {table: set()}
    out: list[Partition] = []
    for oid, name, parent, kind, bound, sub_by in rows:
        where = f"partition {name} of {table}"
        if conn.execute(_COLUMN_SHAPE, (oid,)).fetchall() != shape:
            problems.append(f"{where}: its columns (order, types, NOT NULL, defaults or generated expressions) "
                            f"differ from {table}'s (was it attached from another table?): not supported")
            continue
        not_null, attached, cons, own_fks = [], [], [], set()
        for (cname, ckind, cdef, validated, local, inherited, parent_con, column, no_inherit,
             parent_con_name) in conn.execute("""
                SELECT con.conname, con.contype::text, pg_get_constraintdef(con.oid), con.convalidated,
                       con.conislocal, con.coninhcount > 0, con.conparentid <> 0,
                       (SELECT a.attname FROM pg_attribute a WHERE a.attrelid = con.conrelid
                        AND a.attnum = con.conkey[1]), con.connoinherit,
                       (SELECT pc.conname FROM pg_constraint pc WHERE pc.oid = con.conparentid)
                FROM pg_constraint con WHERE con.conrelid = %s ORDER BY con.conname""", (oid,)):
            what = f"{where}: constraint {cname}"
            if not validated:
                problems.append(f"{what}: NOT VALID constraints are not supported (validate it first)")
            elif ckind == "n":                          # PostgreSQL 18: its name is kept (decision 72)
                if no_inherit:
                    problems.append(f"{what}: NOT NULL ... NO INHERIT is not supported")
                not_null.append((column, cname))
            elif parent_con and ckind in ("p", "u", "x"):
                attached.append(("key", parent_con_name, cname, cdef))
            elif parent_con and ckind == "f":
                if cname != parent_con_name:
                    problems.append(f"{what}: a copy of {parent_con_name} under another name is not supported")
            elif inherited:
                pass                                    # a CHECK of the parent: comes back with it
            elif ckind not in CONSTRAINT_KINDS:
                problems.append(f"{what}: constraint type {ckind!r} is not supported")
            elif ckind == "f" and conn.execute("SELECT c.relnamespace <> %s FROM pg_constraint con JOIN pg_class c "
                                               "ON c.oid = con.confrelid WHERE con.conrelid = %s AND con.conname = %s",
                                               (ns, oid, cname)).fetchone()[0]:
                problems.append(f"{what}: references a table in another schema")
            else:
                cons.append(Constraint(cname, ckind, cdef))
                if ckind == "f":
                    own_fks.add(cdef)
        idx = []
        for iname, idef, valid, parent_index, by_constraint in conn.execute("""
                SELECT c.relname, pg_get_indexdef(i.indexrelid), i.indisvalid AND i.indisready,
                       (SELECT pc.relname FROM pg_inherits h JOIN pg_class pc ON pc.oid = h.inhparent
                        WHERE h.inhrelid = i.indexrelid),
                       EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conindid = i.indexrelid
                               AND con.conrelid = i.indrelid AND con.contype IN ('p', 'u', 'x'))
                FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                WHERE i.indrelid = %s ORDER BY c.relname""", (oid,)):
            if not valid and kind != "p":
                problems.append(f"{where}: index {iname} is invalid; drop or REINDEX it first")
            elif by_constraint:
                pass                                    # recreated by its key
            elif parent_index is not None:
                attached.append(("index", parent_index, iname, idef))
            else:
                idx.append(Index(iname, idef))
        inherited_fks[name] = inherited_fks.get(parent, set()) | own_fks
        if kind == "r":
            leaves[name] = inherited_fks[name]
        out.append(Partition(name, parent, bound, sub_by, tuple(sorted(not_null)), tuple(sorted(attached)),
                             tuple(cons), tuple(idx)))
    every = set.intersection(*leaves.values()) if leaves else set()
    for definition in sorted(set().union(*leaves.values()) - every if leaves else ()):
        missing = sorted(n for n, fks in leaves.items() if definition not in fks)
        problems.append(f"table {table}: the foreign key {definition} exists on some of its partitions but not on "
                        f"{', '.join(missing[:3])}{' ...' if len(missing) > 3 else ''}; merge could not renumber the "
                        f"ids it references safely: add it to every partition (or to {table} itself)")
    return partition_by, tuple(out)


def order_partitions(root: str, partitions) -> tuple[Partition, ...]:
    """Parents before their partitions, then by name (how capture orders them; used after a merge).  A
    partition whose parent is missing is left out here; the merge reports it (see schema_merge)."""
    children: dict[str, list[Partition]] = {}
    for p in partitions:
        children.setdefault(p.parent, []).append(p)
    out: list[Partition] = []
    level = [root]
    while level:
        nxt = []
        for parent in level:
            for p in children.get(parent, []):
                out.append(p)
                nxt.append(p.name)
        level = nxt
    return tuple(sorted(out, key=lambda p: (_depth(p, {x.name: x for x in partitions}), p.name)))


def _depth(p: Partition, by_name: dict) -> int:
    d = 1
    while p.parent in by_name:
        p, d = by_name[p.parent], d + 1
    return d
