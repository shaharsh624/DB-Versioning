"""Rebuilding a commit into an EMPTY database, all or nothing.

Reads only the requested commit's own objects (commit -> manifest -> schema ->
chunks).  It never opens a parent commit and never needs the metadata
database: a commit is self-contained (plan 6: no replay of history).

Everything runs in ONE transaction.  PostgreSQL DDL is transactional: if any
step fails, CREATE TABLE, the loaded rows, the constraints, even CREATE SCHEMA
are all undone, and the target is exactly as empty as before.

Steps
  1. refuse a non-empty target;
  2. pre-data DDL: bare tables (decision 15);
  3. COPY each table, feeding every chunk's lines straight to COPY FROM (no
     parsing in Python); check each chunk's row count and key range against
     the manifest, and the running fingerprint against the manifest's digest;
  4. post-data DDL: keys, indexes, CHECKs, foreign keys.  Adding them makes
     PostgreSQL re-check every loaded row;
  5. setval() every sequence to its captured state;
  6. VERIFY against the database itself before committing: re-read every table
     and compare fingerprints, re-capture the schema and compare bytes, compare
     sequence states.  This also catches the case where a different PostgreSQL
     version prints the same values differently (decision 17).
"""
from __future__ import annotations

import hashlib

from dataclasses import dataclass, field

import psycopg
from psycopg import sql

from pgv.core.chunks import LineDigest, bucket_range, decode_chunk
from pgv.core.manifest import Commit, Manifest, decode_commit, decode_manifest
from pgv.errors import DataIntegrityError, ManifestFormatError, RestoreTargetNotEmptyError
from pgv.postgres.connection import ensure_pinned, server_major
from pgv.postgres.ddl import check_extension_members, post_data, pre_data, require_server_features
from pgv.postgres.schema import (
    Schema, capture_schema, chosen_keys_of, decode_schema, encode_schema, not_member, pin_search_path,
)
from pgv.storage.object_store import ObjectKind, ObjectStore

_SYSTEM_SCHEMAS = "('pg_catalog', 'information_schema')"


@dataclass(frozen=True)
class LoadedCommit:
    commit_hash: str
    commit: Commit
    manifest: Manifest
    schema: Schema
    schema_blob: bytes


@dataclass
class RestoreResult:
    commit: str
    tables: int
    rows: int
    warnings: list[str] = field(default_factory=list)


def load_commit(store: ObjectStore, commit_hash: str) -> LoadedCommit:
    """Read and cross-check a commit's commit, manifest and schema objects."""
    commit = decode_commit(store.get(commit_hash, ObjectKind.COMMIT))
    manifest = decode_manifest(store.get(commit.manifest, ObjectKind.MANIFEST))
    schema_blob = store.get(manifest.schema, ObjectKind.SCHEMA)
    schema = decode_schema(schema_blob)
    expected_tables = {schema.qualified(t) for t in schema.tables}
    if set(manifest.tables) != expected_tables:
        raise ManifestFormatError(f"manifest tables {sorted(manifest.tables)} do not match the schema's "
                                  f"{sorted(expected_tables)}")
    for name, t in schema.tables.items():
        entry = manifest.tables[schema.qualified(name)]
        if entry.pk != t.pk or entry.key_kind != t.key_kind or entry.columns != tuple(c.name for c in t.columns):
            raise ManifestFormatError(f"manifest entry for {name} does not match its schema (key or columns)")
    if set(manifest.sequences) != {schema.qualified(s) for s in schema.sequences}:
        raise ManifestFormatError("manifest sequences do not match the schema's sequences")
    return LoadedCommit(commit_hash, commit, manifest, schema, schema_blob)


def assert_empty(conn: psycopg.Connection, schema: Schema | None = None) -> None:
    """Nothing of the user's in the database.  An extension's own objects do not count when `schema` (the
    commit's) records that extension (decision 71: a superuser may have installed it, there or in
    template1); any other extension does."""
    expected = sorted(schema.extensions) if schema is not None else []
    rows = conn.execute(f"""
        SELECT what, count(*) FROM (
            SELECT 'relation' AS what FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname NOT IN {_SYSTEM_SCHEMAS} AND n.nspname NOT LIKE 'pg\\_toast%%'
               AND n.nspname NOT LIKE 'pg\\_temp\\_%%' AND {not_member('pg_class', 'c.oid')}
            UNION ALL SELECT 'type' FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
             WHERE n.nspname NOT IN {_SYSTEM_SCHEMAS} AND n.nspname NOT LIKE 'pg\\_toast%%'
               AND n.nspname NOT LIKE 'pg\\_temp\\_%%' AND {not_member('pg_type', 't.oid')}
               -- the array type of an extension's type belongs to that type, not to the extension
               AND NOT (t.typcategory = 'A' AND t.typelem <> 0 AND NOT {not_member('pg_type', 't.typelem')})
            UNION ALL SELECT 'function' FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname NOT IN {_SYSTEM_SCHEMAS} AND {not_member('pg_proc', 'p.oid')}
            UNION ALL SELECT 'extension' FROM pg_extension x
             WHERE x.extname <> 'plpgsql' AND x.extname <> ALL (%s::text[])) x
        GROUP BY what ORDER BY what""", (expected,)).fetchall()
    if rows:
        found = ", ".join(f"{n} {w}(s)" for w, n in rows)
        raise RestoreTargetNotEmptyError(f"restore target is not empty ({found}); restore only into a new, "
                                         f"empty database")


def restore(store: ObjectStore, commit_hash: str, conn: psycopg.Connection) -> RestoreResult:
    """Restore `commit_hash` into the (empty) database behind `conn`."""
    ensure_pinned(conn)
    loaded = load_commit(store, commit_hash)
    schema, manifest = loaded.schema, loaded.manifest
    result = RestoreResult(commit_hash, len(manifest.tables), 0)
    if server_major(conn) != loaded.commit.pg_major:
        result.warnings.append(
            f"commit was made on PostgreSQL {loaded.commit.pg_major}, target is {server_major(conn)}; "
            f"the restore is verified value by value and is rolled back if anything prints differently")
    conn.commit()                                    # start from a clean transaction state
    try:
        with conn.transaction():
            assert_empty(conn, schema)
            require_server_features(conn, schema)
            pin_search_path(conn, schema.name)
            for stmt in pre_data(schema):
                conn.execute(stmt)
            check_extension_members(conn, schema)      # decision 71
            for qname, entry in manifest.tables.items():
                result.rows += load_table(conn, store, schema, qname, entry)
            for stmt in post_data(schema):
                conn.execute(stmt)                   # re-validates every row against every constraint
            for qname, state in manifest.sequences.items():
                conn.execute("SELECT setval(format('%%I.%%I', %s::text, %s::text)::regclass, %s, %s)",
                             (schema.name, qname.split(".", 1)[1], state.last_value, state.is_called))
            verify_loaded(conn, loaded)
    except Exception:
        conn.rollback()
        raise
    return result


def load_table(conn: psycopg.Connection, store: ObjectStore, schema: Schema, qname: str, entry) -> int:
    table = qname.split(".", 1)[1]
    query = sql.SQL("COPY {} ({}) FROM STDIN").format(
        sql.Identifier(schema.name, table), sql.SQL(", ").join(sql.Identifier(c) for c in entry.columns))
    digest = LineDigest()
    spec = entry.key_spec()
    with conn.cursor() as cur, cur.copy(query) as copy:
        for ref in entry.chunks:
            chunk = decode_chunk(store.get(ref.hash, ObjectKind.CHUNK))
            if chunk.rows != ref.rows:
                raise DataIntegrityError(f"{qname}: chunk {ref.hash[:12]} holds {chunk.rows} rows, "
                                         f"manifest says {ref.rows}")
            if ref.digest is not None and hashlib.sha256(chunk.data).hexdigest() != ref.digest:
                raise DataIntegrityError(f"{qname}: chunk {ref.hash[:12]}'s rows do not match the digest the "
                                         f"manifest records")
            if not _keys_in_bucket(spec, chunk.keys, ref.bucket):
                raise DataIntegrityError(f"{qname}: chunk {ref.hash[:12]} holds keys outside its range "
                                         f"(bucket {ref.bucket})")
            digest.update(chunk.data, chunk.rows)
            copy.write(chunk.data)
    if digest.rows != entry.rows or digest.hexdigest() != entry.digest:
        raise DataIntegrityError(f"{qname}: stored chunks do not add up to the manifest's fingerprint")
    return digest.rows


def _keys_in_bucket(spec, keys, bucket: int) -> bool:
    if spec.kind == "int":                       # ranges: the first and last key decide
        lo, hi = bucket_range(bucket, spec.param)
        return lo <= keys[0] and keys[-1] <= hi
    return all(spec.bucket(k) == bucket for k in keys)


def verify_loaded(conn: psycopg.Connection, loaded: LoadedCommit) -> None:
    schema, manifest = loaded.schema, loaded.manifest
    for qname, entry in manifest.tables.items():
        table = qname.split(".", 1)[1]
        spec = entry.key_spec()
        query = spec.copy_query(sql.Identifier(schema.name, table), entry.columns)   # in chunk order
        digest = LineDigest()
        with conn.cursor() as cur, cur.copy(query) as copy:
            for message in copy:
                digest.update(spec.split_line(bytes(message))[1], 1)
        if digest.rows != entry.rows or digest.hexdigest() != entry.digest:
            raise DataIntegrityError(f"{qname}: data read back after restore differs from the commit")
    if encode_schema(capture_schema(conn, schema.name, chosen_keys=chosen_keys_of(schema)).schema) \
            != loaded.schema_blob:
        raise DataIntegrityError("schema read back after restore differs from the commit")
    for qname, want in manifest.sequences.items():
        got = conn.execute(sql.SQL("SELECT last_value, is_called FROM {}").format(
            sql.Identifier(schema.name, qname.split(".", 1)[1]))).fetchone()
        if (int(got[0]), bool(got[1])) != (want.last_value, want.is_called):
            raise DataIntegrityError(f"sequence {qname}: state after restore differs from the commit")
