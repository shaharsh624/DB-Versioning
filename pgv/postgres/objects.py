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

PHASES = ("first", "before tables", "after tables", "after data")
KINDS = ("function", "view", "materialized view", "matview index", "row security", "policy", "trigger", "comment")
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
    rel = conn.execute("SELECT oid, relname, relkind::text FROM pg_class WHERE relnamespace = %s "
                       "AND relkind IN ('r', 'v', 'm')", (ns,)).fetchall()
    for oid, name, kind in rel:
        keys[("pg_class", oid)] = {"r": "table", "v": "view", "m": "materialized view"}[kind] + f":{name}"

    funcs = conn.execute("""
        SELECT p.oid, p.oid::regprocedure::text, p.prokind::text, l.lanname, p.prosqlbody IS NOT NULL,
               p.proacl IS NOT NULL
        FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang
        WHERE p.pronamespace = %s ORDER BY 2""", (ns,)).fetchall()
    for oid, sig, _, _, _, _ in funcs:
        keys[("pg_proc", oid)] = f"function:{sig}"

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

    # functions and procedures
    for oid, sig, kind, lang, atomic, acl in funcs:
        what = {"f": "function", "p": "procedure", "a": "aggregate", "w": "window function"}.get(kind, "routine")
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
        phase = "after tables" if atomic else ("before tables" if uses_domain else "first")
        objs.append(SchemaObject("function", sig, phase, (definition,),
                                 (f"DROP {'PROCEDURE' if kind == 'p' else 'FUNCTION'} {sig}",),
                                 deps_of("pg_proc", oid) if atomic else ()))

    # views and materialized views
    for oid, name, kind, definition, options, populated, has_default in conn.execute("""
            SELECT c.oid, c.relname, c.relkind::text, pg_get_viewdef(c.oid), c.reloptions, c.relispopulated,
                   EXISTS (SELECT 1 FROM pg_attrdef d WHERE d.adrelid = c.oid)
            FROM pg_class c WHERE c.relnamespace = %s AND c.relkind IN ('v', 'm') ORDER BY c.relname""", (ns,)):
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
            WHERE relnamespace = %s AND relkind = 'r' AND (relrowsecurity OR relforcerowsecurity)
            ORDER BY relname""", (ns,)):
        on = ([f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"] if rls else []) + \
             ([f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"] if force else [])
        off = ([f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY"] if rls else []) + \
              ([f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY"] if force else [])
        objs.append(SchemaObject("row security", tname, "after data", tuple(on), tuple(off), (f"table:{tname}",)))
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
                                 tuple(sorted({f"table:{tname}", *deps_of("pg_policy", poid)}))))

    # triggers (not the internal ones PostgreSQL creates for foreign keys)
    for oid, table, tname, trig, enabled, relkind in conn.execute("""
            SELECT t.oid, quote_ident(c.relname), c.relname, quote_ident(t.tgname), t.tgenabled::text, c.relkind::text
            FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
            WHERE c.relnamespace = %s AND NOT t.tgisinternal
              -- pgv's own identity-tracking triggers (Phase 4d) are never versioned
              AND NOT (t.tgname IN ('pgv_track', 'pgv_track_truncate') AND EXISTS (SELECT 1 FROM pg_proc tp WHERE tp.oid = t.tgfoid AND tp.pronamespace = to_regnamespace('pgv_track')))
            ORDER BY c.relname, t.tgname""", (ns,)):
        (definition,) = conn.execute("SELECT pg_get_triggerdef(%s)", (oid,)).fetchone()
        create = [definition]
        if enabled != "O":
            if relkind != "r":
                problems.append(f"trigger {trig} on {tname}: a disabled trigger on a view is not supported")
                continue
            create.append(f"ALTER TABLE {table} " + {"D": "DISABLE TRIGGER", "R": "ENABLE REPLICA TRIGGER",
                                                     "A": "ENABLE ALWAYS TRIGGER"}[enabled] + f" {trig}")
        on = f"table:{tname}" if relkind == "r" else f"{'view' if relkind == 'v' else 'materialized view'}:{tname}"
        objs.append(SchemaObject("trigger", f"{tname}.{trig}", "after data", tuple(create),
                                 (f"DROP TRIGGER {trig} ON {table}",), tuple(sorted({on, *deps_of("pg_trigger", oid)}))))

    # comments on anything inside the schema (the schema's own comment is not part of it)
    for otype, identity, text in conn.execute("""
            SELECT o.type, o.identity, quote_literal(d.description)
            FROM pg_description d, LATERAL pg_identify_object(d.classoid, d.objoid, d.objsubid) o
            WHERE (o.schema = %s AND d.classoid <> 'pg_namespace'::regclass)
               -- triggers and policies have no schema of their own: they belong to their table's
               OR (d.classoid = 'pg_trigger'::regclass AND EXISTS (SELECT 1 FROM pg_trigger t
                   JOIN pg_class c ON c.oid = t.tgrelid WHERE t.oid = d.objoid AND c.relnamespace = %s))
               OR (d.classoid = 'pg_policy'::regclass AND EXISTS (SELECT 1 FROM pg_policy p
                   JOIN pg_class c ON c.oid = p.polrelid WHERE p.oid = d.objoid AND c.relnamespace = %s))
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


_COMMENT_TARGET = {"table": "TABLE", "table column": "COLUMN", "view": "VIEW", "view column": "COLUMN",
                   "materialized view": "MATERIALIZED VIEW", "materialized view column": "COLUMN",
                   "index": "INDEX", "sequence": "SEQUENCE", "function": "FUNCTION", "procedure": "PROCEDURE",
                   "type": "TYPE", "domain": "DOMAIN", "table constraint": "CONSTRAINT",
                   "domain constraint": "CONSTRAINT", "trigger": "TRIGGER", "policy": "POLICY"}
