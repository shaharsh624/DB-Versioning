"""Schema objects beyond tables (Phase 4c, decision 49): functions, procedures, views,
materialized views, triggers, row-level security, policies and comments.

Every one of them is described the same way, so diff, merge and reset need no special
code per kind (decision 49: "merged as whole objects"):

    SchemaObject(kind, name, phase, create statements, drop statements, depends)

The definitions are printed by PostgreSQL itself (pg_get_functiondef, pg_get_viewdef,
pg_get_triggerdef, pg_get_expr, pg_get_indexdef), with search_path pinned to the schema,
exactly like table constraints.

When each kind is created (the "phase"), and why:

  first          functions and procedures, BEFORE domains and tables: a column default, a
                 CHECK or a domain rule may call them.  Their bodies are not checked at
                 creation (check_function_bodies = off, as pg_dump does), so a body may
                 mention tables that do not exist yet.
  before tables  functions whose ARGUMENT or RESULT type is a domain of the schema: they
                 need the domain first.
  after tables   views, materialized views (created WITH NO DATA) and functions with a
                 SQL-standard body (BEGIN ATOMIC), whose body PostgreSQL parses at
                 creation, so the tables (and views) they use must exist.  Ordered by
                 their dependencies.
  after data     matview refresh, then matview indexes, row-level security switches,
                 policies, triggers (so they never fire on restored rows) and comments.

The order inside a phase is computed again from `depends` whenever SQL is generated, because
a merged schema mixes objects from two branches.

Not versioned (still refused or warned about): aggregates, window functions, functions in
other languages than SQL and PL/pgSQL, rules, event triggers, GRANTs and roles.  A policy
that names roles needs those roles to exist where it is restored (warned).
Honest limit: dependencies INSIDE a non-SQL-standard function body are invisible to
PostgreSQL (and to pgv); a function body that uses another schema is not detected.
"""
from __future__ import annotations

from dataclasses import dataclass

import psycopg

from pgv.core.canonical import req_list, req_str, require_fields
from pgv.errors import ManifestFormatError
from pgv.postgres.serialization import SUPPORTED_BASE_TYPES, SUPPORTED_EXTENSION_TYPES, SUPPORTED_RANGE_TYPES

PHASES = ("types", "first", "before tables", "after tables", "after data")
KINDS = ("type", "function", "aggregate", "view", "materialized view", "matview index", "row security", "policy",
         "trigger", "comment")
# creation order inside the "after data" phase (after the refreshes)
_LATE_ORDER = {"matview index": 0, "row security": 1, "policy": 2, "trigger": 3, "comment": 4}


@dataclass(frozen=True)
class SchemaObject:
    kind: str
    name: str                              # unique within its kind
    phase: str
    create: tuple[str, ...]                # run in `phase`, search_path = the schema
    drop: tuple[str, ...] = ()             # undoes `create` (comments need none)
    depends: tuple[str, ...] = ()          # keys ("kind:name", or "table:name") that must exist first
    refresh: tuple[str, ...] = ()          # materialized views: run after the data is loaded

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.name}"


def encode_objects(objects: dict[str, SchemaObject]) -> list[dict]:
    return [{"kind": o.kind, "name": o.name, "phase": o.phase, "create": list(o.create), "drop": list(o.drop),
             "depends": list(o.depends), "refresh": list(o.refresh)} for o in objects.values()]


def decode_objects(raw: object) -> dict[str, SchemaObject]:
    out: dict[str, SchemaObject] = {}
    for x in req_list(raw, "objects"):
        require_fields(x, {"kind", "name", "phase", "create", "drop", "depends", "refresh"}, "schema object")
        kind, phase = req_str(x["kind"], "object kind"), req_str(x["phase"], "object phase")
        if kind not in KINDS or phase not in PHASES:
            raise ManifestFormatError(f"unknown schema object kind/phase {kind!r}/{phase!r}")
        o = SchemaObject(kind, req_str(x["name"], "object name"), phase,
                         *(tuple(req_str(s, f"{kind} {f}") for s in req_list(x[f], f"{kind} {f}"))
                           for f in ("create", "drop", "depends", "refresh")))
        if o.key in out:
            raise ManifestFormatError(f"schema object {o.key} appears twice")
        out[o.key] = o
    return out


def ordered(objects: dict[str, SchemaObject], phase: str) -> list[SchemaObject]:
    """The objects of `phase` in an order where every dependency comes first (stable: by key)."""
    mine = {k: o for k, o in objects.items() if o.phase == phase}
    if phase == "after data":
        return sorted(mine.values(), key=lambda o: (_LATE_ORDER[o.kind], o.name))
    out: list[SchemaObject] = []
    done: set[str] = set()

    def visit(k: str, path: frozenset[str]) -> None:
        if k in done or k not in mine:
            return
        if k in path:
            raise ManifestFormatError(f"schema objects depend on each other in a cycle ({k})")
        for d in sorted(mine[k].depends):
            visit(d, path | {k})
        done.add(k)
        out.append(mine[k])
    for k in sorted(mine):
        visit(k, frozenset())
    return out


# -- capture --------------------------------------------------------------------------------

def capture_objects(conn: psycopg.Connection, ns: int, schema: str, domains: set[str],
                    problems: list[str], warnings: list[str]) -> dict[str, SchemaObject]:
    objs: list[SchemaObject] = []
    keys: dict[tuple[str, int], str] = {}          # (catalog, oid) -> object key, for dependencies
    # a partition counts as its partitioned table (decision 72: one logical table, by its root's name)
    rel = conn.execute("SELECT c.oid, coalesce((SELECT r.relname FROM pg_class r WHERE r.oid = pg_partition_root(c.oid)), "
                       "c.relname), c.relkind::text FROM pg_class c WHERE c.relnamespace = %s "
                       "AND c.relkind IN ('r', 'p', 'v', 'm')", (ns,)).fetchall()
    root_of: dict[str, str] = {}
    for oid, name, kind in rel:
        keys[("pg_class", oid)] = {"r": "table", "p": "table", "v": "view", "m": "materialized view"}[kind] + f":{name}"
    for name, root in conn.execute("SELECT c.relname, r.relname FROM pg_class c JOIN pg_class r "
                                   "ON r.oid = pg_partition_root(c.oid) WHERE c.relnamespace = %s", (ns,)):
        root_of[name] = root

    funcs = conn.execute("""
        SELECT p.oid, p.oid::regprocedure::text, p.prokind::text, l.lanname, p.prosqlbody IS NOT NULL,
               p.proacl IS NOT NULL
        FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang
        WHERE p.pronamespace = %s
          -- functions PostgreSQL made itself as part of another object (a range type's constructors):
          -- they come back with that object
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid
                          AND d.deptype IN ('i', 'e'))      -- 'e': an extension's own (decision 71)
        ORDER BY 2""", (ns,)).fetchall()
    for oid, sig, kind, _, _, _ in funcs:
        keys[("pg_proc", oid)] = f"{'aggregate' if kind == 'a' else 'function'}:{sig}"
    for oid, name in conn.execute("""
            SELECT t.oid, t.typname FROM pg_type t LEFT JOIN pg_class c ON c.oid = t.typrelid
            WHERE t.typnamespace = %s AND (t.typtype = 'r' OR (t.typtype = 'c' AND c.relkind = 'c'))
              AND NOT EXISTS (SELECT 1 FROM pg_depend x WHERE x.classid = 'pg_type'::regclass AND x.objid = t.oid
                              AND x.deptype = 'e')""", (ns,)):
        keys[("pg_type", oid)] = f"type:{name}"
    pg_catalog = conn.execute("SELECT 'pg_catalog'::regnamespace::oid").fetchone()[0]

    def deps_of(catalog: str, oid: int, via_rewrite: bool = False) -> tuple[str, ...]:
        if via_rewrite:                            # a view's dependencies hang off its rewrite rule
            rows = conn.execute("""
                SELECT DISTINCT d.refclassid::regclass::text, d.refobjid FROM pg_depend d
                JOIN pg_rewrite r ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid
                WHERE r.ev_class = %s AND d.refobjid <> %s""", (oid, oid)).fetchall()
        else:
            rows = conn.execute("""
                SELECT DISTINCT d.refclassid::regclass::text, d.refobjid FROM pg_depend d
                WHERE d.classid = %s::regclass AND d.objid = %s AND d.deptype = 'n'""", (catalog, oid)).fetchall()
        me = keys.get((catalog, oid))
        return tuple(sorted({keys[r] for r in rows if r in keys and keys[r] != me}))

    def type_ok(typoid: int) -> bool:
        """Can a field/subtype of this type be saved and recreated exactly (and created in time)?"""
        name, kind, nsp, relkind, extension = conn.execute("""
            SELECT coalesce(et.typname, t.typname), coalesce(et.typtype, t.typtype)::text,
                   coalesce(et.typnamespace, t.typnamespace), coalesce(ec.relkind, c.relkind)::text,
                   (SELECT x.extname FROM pg_depend xt JOIN pg_extension x ON x.oid = xt.refobjid
                    WHERE xt.classid = 'pg_type'::regclass AND xt.objid = coalesce(et.oid, t.oid)
                      AND xt.deptype = 'e' AND xt.refclassid = 'pg_extension'::regclass)
            FROM pg_type t
            LEFT JOIN pg_type et ON et.oid = t.typelem AND t.typcategory = 'A'
            LEFT JOIN pg_class c ON c.oid = t.typrelid LEFT JOIN pg_class ec ON ec.oid = et.typrelid
            WHERE t.oid = %s""", (typoid,)).fetchone()
        if extension is not None:                  # decision 71: only the tested extension types
            return kind == "b" and (extension, name) in SUPPORTED_EXTENSION_TYPES
        if nsp == pg_catalog:
            return (kind == "b" and name in SUPPORTED_BASE_TYPES) or (kind in ("r", "m") and name in SUPPORTED_RANGE_TYPES)
        return nsp == ns and (kind == "e" or kind in ("r", "m") or (kind == "c" and relkind == "c"))

    # composite types (CREATE TYPE x AS (...)): created right after the enums (decision 56)
    for oid, name, relid, ident in conn.execute("""
            SELECT t.oid, t.typname, t.typrelid, quote_ident(t.typname) FROM pg_type t
            JOIN pg_class c ON c.oid = t.typrelid
            WHERE t.typnamespace = %s AND t.typtype = 'c' AND c.relkind = 'c'
              AND NOT EXISTS (SELECT 1 FROM pg_depend x WHERE x.classid = 'pg_type'::regclass AND x.objid = t.oid
                              AND x.deptype = 'e')
            ORDER BY t.typname""", (ns,)):
        attrs = conn.execute("""
            SELECT quote_ident(a.attname), format_type(a.atttypid, a.atttypmod), a.atttypid,
                   a.attcollation <> t.typcollation
            FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
            WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum""", (relid,)).fetchall()
        bad = [f"{a} {t}" for a, t, toid, coll in attrs if coll or not type_ok(toid)]
        if bad:
            problems.append(f"composite type {name}: field(s) {', '.join(bad)} cannot be versioned (unsupported type, "
                            f"a domain, or a non-default collation)")
            continue
        objs.append(SchemaObject("type", name, "types",
                                 (f"CREATE TYPE {ident} AS ({', '.join(f'{a} {t}' for a, t, _, _ in attrs)})",),
                                 (f"DROP TYPE {ident}",), deps_of("pg_class", relid)))

    # user-defined range types (CREATE TYPE r AS RANGE (...))
    for (oid, name, ident, subtype, suboid, opc, opc_default, collation, canonical, subdiff, subdiff_ns,
         multi) in conn.execute("""
            SELECT t.oid, t.typname, quote_ident(t.typname), format_type(r.rngsubtype, NULL), r.rngsubtype,
                   quote_ident(opc.opcname), opc.opcdefault, r.rngcollation <> st.typcollation,
                   r.rngcanonical <> 0, r.rngsubdiff::regproc::text, sd.pronamespace, quote_ident(mt.typname)
            FROM pg_range r JOIN pg_type t ON t.oid = r.rngtypid JOIN pg_type st ON st.oid = r.rngsubtype
            JOIN pg_opclass opc ON opc.oid = r.rngsubopc
            LEFT JOIN pg_proc sd ON sd.oid = r.rngsubdiff
            JOIN pg_type mt ON mt.oid = r.rngmultitypid
            WHERE t.typnamespace = %s
              AND NOT EXISTS (SELECT 1 FROM pg_depend x WHERE x.classid = 'pg_type'::regclass AND x.objid = t.oid
                              AND x.deptype = 'e')
            ORDER BY t.typname""", (ns,)):
        if canonical:
            problems.append(f"range type {name}: a CANONICAL function is not supported (it must be written in C)")
            continue
        if not type_ok(suboid) or collation:
            problems.append(f"range type {name}: its subtype {subtype} cannot be versioned")
            continue
        if subdiff != "-" and subdiff_ns != pg_catalog:
            problems.append(f"range type {name}: a SUBTYPE_DIFF function of the schema is not supported "
                            f"(built-in ones such as float8mi are)")
            continue
        opts = [f"SUBTYPE = {subtype}"] + ([] if opc_default else [f"SUBTYPE_OPCLASS = {opc}"]) \
            + ([f"SUBTYPE_DIFF = {subdiff}"] if subdiff != "-" else []) + [f"MULTIRANGE_TYPE_NAME = {multi}"]
        objs.append(SchemaObject("type", name, "types", (f"CREATE TYPE {ident} AS RANGE ({', '.join(opts)})",),
                                 (f"DROP TYPE {ident}",), deps_of("pg_type", oid)))

    # functions, procedures and aggregates
    for oid, sig, kind, lang, atomic, acl in funcs:
        what = {"f": "function", "p": "procedure", "a": "aggregate", "w": "window function"}.get(kind, "routine")
        if kind == "a":
            agg = _aggregate(conn, oid, sig, pg_catalog, problems)
            if agg is not None:
                objs.append(SchemaObject("aggregate", sig, "before tables", (agg,), (f"DROP AGGREGATE {_agg_sig(sig)}",),
                                         deps_of("pg_proc", oid)))
            continue
        if kind not in ("f", "p"):
            problems.append(f"{what} {sig}: {what}s are not supported")
            continue
        if lang not in ("sql", "plpgsql"):
            problems.append(f"{what} {sig}: language {lang} is not supported (only SQL and PL/pgSQL)")
            continue
        if acl:
            warnings.append(f"{what} {sig}: GRANTs are not preserved")
        (definition,) = conn.execute("SELECT pg_get_functiondef(%s)", (oid,)).fetchone()
        uses_domain = conn.execute("""
            SELECT EXISTS (SELECT 1 FROM pg_depend d JOIN pg_type t ON t.oid = d.refobjid
                           WHERE d.classid = 'pg_proc'::regclass AND d.objid = %s
                             AND d.refclassid = 'pg_type'::regclass AND t.typtype = 'd'
                             AND t.typnamespace = %s)""", (oid, ns)).fetchone()[0]
        if atomic:
            used = conn.execute("""
                SELECT count(*) FROM pg_depend d WHERE d.refclassid = 'pg_proc'::regclass AND d.refobjid = %s
                  AND d.classid IN ('pg_attrdef'::regclass, 'pg_constraint'::regclass, 'pg_class'::regclass,
                                    'pg_type'::regclass)""", (oid,)).fetchone()[0]
            if used:
                problems.append(f"{what} {sig} has a SQL-standard body (BEGIN ATOMIC) and is used by a table, "
                                f"index or domain: not supported (write it with a quoted body, AS $$ ... $$)")
                continue
        # Pagila trial T13: a signature that uses a table's or view's ROW TYPE (RETURNS SETOF customer) can
        # only be created once that relation exists, so such a function comes after the tables
        row_types = tuple(sorted({keys[("pg_class", r)] for (r,) in conn.execute("""
            SELECT DISTINCT c.oid FROM pg_depend d
            JOIN pg_type t ON t.oid = d.refobjid
            LEFT JOIN pg_type et ON et.oid = t.typelem AND t.typcategory = 'A'
            JOIN pg_class c ON c.oid = coalesce(nullif(et.typrelid, 0), t.typrelid)
            WHERE d.classid = 'pg_proc'::regclass AND d.objid = %s AND d.refclassid = 'pg_type'::regclass
              AND c.relnamespace = %s AND c.relkind IN ('r', 'p', 'v', 'm')""", (oid, ns))
            if ("pg_class", r) in keys}))
        if row_types and not atomic:
            used = conn.execute("""
                SELECT count(*) FROM pg_depend d WHERE d.refclassid = 'pg_proc'::regclass AND d.refobjid = %s
                  AND d.classid IN ('pg_attrdef'::regclass, 'pg_constraint'::regclass, 'pg_class'::regclass,
                                    'pg_type'::regclass)""", (oid,)).fetchone()[0]
            if used:
                problems.append(f"{what} {sig} uses the row type of {', '.join(row_types)} and is itself used by a "
                                f"table, index or domain: pgv cannot order that (the table needs the function and "
                                f"the function needs the table): not supported")
                continue
        phase = "after tables" if atomic or row_types else ("before tables" if uses_domain else "first")
        deps = deps_of("pg_proc", oid) if atomic else ()
        objs.append(SchemaObject("function", sig, phase, (definition,),
                                 (f"DROP {'PROCEDURE' if kind == 'p' else 'FUNCTION'} {sig}",),
                                 tuple(sorted(set(deps) | set(row_types)))))

    # views and materialized views
    for oid, name, kind, definition, options, populated, has_default in conn.execute("""
            SELECT c.oid, c.relname, c.relkind::text, pg_get_viewdef(c.oid), c.reloptions, c.relispopulated,
                   EXISTS (SELECT 1 FROM pg_attrdef d WHERE d.adrelid = c.oid)
            FROM pg_class c WHERE c.relnamespace = %s AND c.relkind IN ('v', 'm')
              AND NOT EXISTS (SELECT 1 FROM pg_depend x WHERE x.classid = 'pg_class'::regclass AND x.objid = c.oid
                              AND x.deptype = 'e')
            ORDER BY c.relname""", (ns,)):
        ident = conn.execute("SELECT quote_ident(%s)", (name,)).fetchone()[0]
        body = definition.strip().rstrip(";")
        if has_default:
            problems.append(f"view {name}: column defaults on a view are not supported")
            continue
        if kind == "v":
            with_ = f" WITH ({', '.join(options)})" if options else ""
            objs.append(SchemaObject("view", name, "after tables", (f"CREATE VIEW {ident}{with_} AS {body}",),
                                     (f"DROP VIEW {ident}",), deps_of("pg_class", oid, via_rewrite=True)))
        else:
            if options:
                problems.append(f"materialized view {name}: storage parameters {options} are not supported")
                continue
            objs.append(SchemaObject("materialized view", name, "after tables",
                                     (f"CREATE MATERIALIZED VIEW {ident} AS {body} WITH NO DATA",),
                                     (f"DROP MATERIALIZED VIEW {ident}",), deps_of("pg_class", oid, via_rewrite=True),
                                     (f"REFRESH MATERIALIZED VIEW {ident}",) if populated else ()))
            for iname, idef in conn.execute("""
                    SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i
                    JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = %s ORDER BY 1""", (oid,)):
                iident = conn.execute("SELECT quote_ident(%s)", (iname,)).fetchone()[0]
                objs.append(SchemaObject("matview index", iname, "after data", (idef,), (f"DROP INDEX {iident}",),
                                         (f"materialized view:{name}",)))

    # row-level security switches and policies
    for table, tname, rls, force in conn.execute("""
            SELECT quote_ident(relname), relname, relrowsecurity, relforcerowsecurity FROM pg_class
            WHERE relnamespace = %s AND relkind IN ('r', 'p') AND (relrowsecurity OR relforcerowsecurity)
            ORDER BY relname""", (ns,)):
        on = ([f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"] if rls else []) + \
             ([f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"] if force else [])
        off = ([f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY"] if rls else []) + \
              ([f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY"] if force else [])
        objs.append(SchemaObject("row security", tname, "after data", tuple(on), tuple(off),
                                 (f"table:{root_of.get(tname, tname)}",)))
    for poid, table, tname, pname, permissive, cmd, roles, qual, check in conn.execute("""
            SELECT p.oid, quote_ident(c.relname), c.relname, quote_ident(p.polname), p.polpermissive, p.polcmd::text,
                   ARRAY(SELECT CASE WHEN r = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(r)) END
                         FROM unnest(p.polroles) r ORDER BY 1),
                   pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid)
            FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid WHERE c.relnamespace = %s
            ORDER BY c.relname, p.polname""", (ns,)):
        if roles != ["PUBLIC"]:
            warnings.append(f"policy {pname} on {tname} names roles {roles}: they must exist where it is restored")
        stmt = (f"CREATE POLICY {pname} ON {table} AS {'PERMISSIVE' if permissive else 'RESTRICTIVE'} "
                f"FOR {({'*': 'ALL', 'r': 'SELECT', 'a': 'INSERT', 'w': 'UPDATE', 'd': 'DELETE'})[cmd]} "
                f"TO {', '.join(roles)}" + (f" USING ({qual})" if qual else "")
                + (f" WITH CHECK ({check})" if check else ""))
        objs.append(SchemaObject("policy", f"{tname}.{pname}", "after data", (stmt,),
                                 (f"DROP POLICY {pname} ON {table}",),
                                 tuple(sorted({f"table:{root_of.get(tname, tname)}", *deps_of("pg_policy", poid)}))))

    # triggers (not the internal ones PostgreSQL creates for foreign keys)
    for oid, table, tname, trig, enabled, relkind in conn.execute("""
            SELECT t.oid, quote_ident(c.relname), c.relname, quote_ident(t.tgname), t.tgenabled::text, c.relkind::text
            FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
            WHERE c.relnamespace = %s AND NOT t.tgisinternal
              AND t.tgparentid = 0      -- a partition's copy of its parent's trigger comes back with it
              -- pgv's own identity-tracking triggers (Phase 4d) are never versioned
              AND NOT (t.tgname IN ('pgv_track', 'pgv_track_truncate') AND EXISTS (SELECT 1 FROM pg_proc tp WHERE tp.oid = t.tgfoid AND tp.pronamespace = to_regnamespace('pgv_track')))
            ORDER BY c.relname, t.tgname""", (ns,)):
        (definition,) = conn.execute("SELECT pg_get_triggerdef(%s)", (oid,)).fetchone()
        create = [definition]
        if enabled != "O":
            if relkind not in ("r", "p"):
                problems.append(f"trigger {trig} on {tname}: a disabled trigger on a view is not supported")
                continue
            create.append(f"ALTER TABLE {table} " + {"D": "DISABLE TRIGGER", "R": "ENABLE REPLICA TRIGGER",
                                                     "A": "ENABLE ALWAYS TRIGGER"}[enabled] + f" {trig}")
        on = (f"table:{root_of.get(tname, tname)}" if relkind in ("r", "p") else
              f"{'view' if relkind == 'v' else 'materialized view'}:{tname}")
        objs.append(SchemaObject("trigger", f"{tname}.{trig}", "after data", tuple(create),
                                 (f"DROP TRIGGER {trig} ON {table}",), tuple(sorted({on, *deps_of("pg_trigger", oid)}))))

    # comments on anything inside the schema (the schema's own comment is not part of it)
    for otype, identity, text in conn.execute("""
            SELECT o.type, o.identity, quote_literal(d.description)
            FROM pg_description d, LATERAL pg_identify_object(d.classoid, d.objoid, d.objsubid) o
            WHERE NOT EXISTS (SELECT 1 FROM pg_depend x WHERE x.classid = d.classoid AND x.objid = d.objoid
                              AND x.deptype = 'e')      -- an extension's comments come back with it
              AND ((o.schema = %s AND d.classoid <> 'pg_namespace'::regclass)
               -- triggers and policies have no schema of their own: they belong to their table's
               OR (d.classoid = 'pg_trigger'::regclass AND EXISTS (SELECT 1 FROM pg_trigger t
                   JOIN pg_class c ON c.oid = t.tgrelid WHERE t.oid = d.objoid AND c.relnamespace = %s))
               OR (d.classoid = 'pg_policy'::regclass AND EXISTS (SELECT 1 FROM pg_policy p
                   JOIN pg_class c ON c.oid = p.polrelid WHERE p.oid = d.objoid AND c.relnamespace = %s)))
            ORDER BY 1, 2""", (schema, ns, ns)):
        target = _COMMENT_TARGET.get(otype)
        if target is None:
            warnings.append(f"{otype} {identity}: its comment is not preserved")
            continue
        if otype == "domain constraint":
            cname, _, dom = identity.partition(" on ")
            target_text = f"CONSTRAINT {cname} ON DOMAIN {dom}"
        else:
            target_text = f"{target} {identity}"
        objs.append(SchemaObject("comment", f"{otype} {identity}", "after data",
                                 (f"COMMENT ON {target_text} IS {text}",)))

    out = {o.key: o for o in objs}
    for o in out.values():                         # a dependency on something not versioned is not ordering
        missing = [d for d in o.depends if d not in out and not d.startswith("table:")]
        if missing:
            problems.append(f"{o.kind} {o.name} depends on {', '.join(missing)}, which is not versioned")
    return dict(sorted(out.items()))


def _agg_sig(sig: str) -> str:
    return sig[:-2] + "(*)" if sig.endswith("()") else sig       # a zero-argument aggregate is agg(*)


def _aggregate(conn, oid: int, sig: str, pg_catalog: int, problems: list[str]) -> str | None:
    """CREATE AGGREGATE for an ordinary aggregate built from SQL/PL/pgSQL or built-in functions."""
    (kind, mtrans, serial, deserial, sortop, trans, final, combine, stype, sspace, init, extra, modify,
     parallel) = conn.execute("""
        SELECT a.aggkind::text, a.aggmtransfn <> 0, a.aggserialfn <> 0, a.aggdeserialfn <> 0, a.aggsortop <> 0,
               a.aggtransfn::regproc::text, a.aggfinalfn::regproc::text, a.aggcombinefn::regproc::text,
               format_type(a.aggtranstype, NULL), a.aggtransspace, quote_literal(a.agginitval), a.aggfinalextra,
               a.aggfinalmodify::text, p.proparallel::text
        FROM pg_aggregate a JOIN pg_proc p ON p.oid = a.aggfnoid WHERE a.aggfnoid = %s""", (oid,)).fetchone()
    if kind != "n" or mtrans or serial or deserial or sortop:
        problems.append(f"aggregate {sig}: only ordinary aggregates are supported (no ordered-set, moving-window, "
                        f"serialising or sort-operator aggregates)")
        return None
    opts = [f"SFUNC = {trans}", f"STYPE = {stype}"]
    if final != "-":
        opts.append(f"FINALFUNC = {final}")
        if extra:
            opts.append("FINALFUNC_EXTRA")
        if modify != "r":
            opts.append("FINALFUNC_MODIFY = " + {"s": "SHAREABLE", "w": "READ_WRITE"}[modify])
    if combine != "-":
        opts.append(f"COMBINEFUNC = {combine}")
    if sspace:
        opts.append(f"SSPACE = {sspace}")
    if init is not None:
        opts.append(f"INITCOND = {init}")
    if parallel != "u":
        opts.append("PARALLEL = " + {"s": "SAFE", "r": "RESTRICTED"}[parallel])
    return f"CREATE AGGREGATE {_agg_sig(sig)} ({', '.join(opts)})"


_COMMENT_TARGET = {"table": "TABLE", "composite type": "TYPE", "aggregate": "AGGREGATE", "table column": "COLUMN", "view": "VIEW", "view column": "COLUMN",
                   "materialized view": "MATERIALIZED VIEW", "materialized view column": "COLUMN",
                   "index": "INDEX", "sequence": "SEQUENCE", "function": "FUNCTION", "procedure": "PROCEDURE",
                   "type": "TYPE", "domain": "DOMAIN", "table constraint": "CONSTRAINT",
                   "domain constraint": "CONSTRAINT", "trigger": "TRIGGER", "policy": "POLICY"}
