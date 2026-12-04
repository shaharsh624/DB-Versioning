"""The `pgv` command line: a thin layer over the core (Repository, Workspace).

This module only parses options, calls the core and prints results; all the
logic (and all the safety) lives in the core, so a future API or UI gets
exactly the same behaviour.

A folder is bound to ONE working database (its "worktree", named after its
branch), like a git checkout.  `commit`, `status` and `diff` act on it;
`checkout` switches the folder to another branch's database.

Exit codes
  0  success
  1  refused or not possible: unsupported database, nothing to commit, branch
     moved, non-empty restore target, uncommitted work, bad configuration,
     cannot connect, diff too large
  2  stored data is damaged or missing (verify found problems, corrupt or
     missing objects, a restore that failed its integrity checks)

Connection strings are never printed with their password (mask_dsn), and are
written to .pgv/config.toml only when they contain no password.
"""
from __future__ import annotations

import getpass
from datetime import timedelta
from collections.abc import Callable
from pathlib import Path
from typing import Optional, TypeVar

import psycopg
import typer

from pgv.cli import config as cfgmod
from pgv.cli.render import render_diff
from pgv.core.diff import DEFAULT_DIFF_ROW_LIMIT, commit_side, diff, working_side
from pgv.core import remote as rm
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import load_commit
from pgv.core.doctor import doctor as run_doctor
from pgv.core.gc import collect_garbage
from pgv.core.worktrees import Workspace
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.errors import (
    ChunkFormatError, DataIntegrityError, ManifestFormatError, ObjectCorruptError, ObjectNotFoundError, PgvError,
    UnsupportedSchemaError,
)
from pgv.postgres.connection import connect, mask_dsn
from pgv.storage.lazy import LazyObjectStore
from pgv.storage.local import LocalObjectStore

app = typer.Typer(help="Git-like version control for PostgreSQL schema and data.", no_args_is_help=True,
                  add_completion=False)
worktree_app = typer.Typer(help="List or remove working databases.", no_args_is_help=True)
app.add_typer(worktree_app, name="worktree")
track_app = typer.Typer(help="Exact identity tracking (opt-in): follow key changes, tell re-inserts apart.",
                        no_args_is_help=True)
app.add_typer(track_app, name="track")
server_app = typer.Typer(help="The team server (Phase 5).", no_args_is_help=True)
app.add_typer(server_app, name="server")
key_app = typer.Typer(help="Tables without a primary key: choose the UNIQUE constraint that identifies "
                             "their rows.", no_args_is_help=True)
app.add_typer(key_app, name="key")
remote_app = typer.Typer(help="Remote repositories (an object store plus a metadata database).",
                         no_args_is_help=True)
app.add_typer(remote_app, name="remote")

# Documented exit codes (decision 67; README of the CLI):
#   0 ok   1 refused or failed   2 damaged stored data   3 merge conflicts (merge, merge --dry-run)
EXIT_OK, EXIT_REFUSED, EXIT_DAMAGED, EXIT_CONFLICTS = 0, 1, 2, 3
_DAMAGED = (ObjectNotFoundError, ObjectCorruptError, ChunkFormatError, ManifestFormatError, DataIntegrityError)
T = TypeVar("T")
SERVER_ENVS = (cfgmod.ENV_SERVER, cfgmod.ENV_SOURCE)


def exit_code_for(exc: BaseException) -> int:
    return EXIT_DAMAGED if isinstance(exc, _DAMAGED) else EXIT_REFUSED


def _guard(fn: Callable[[], T]) -> T:
    """Run a command; turn known errors into a message on stderr + exit code."""
    try:
        return fn()
    except (PgvError, psycopg.Error) as exc:
        # psycopg messages never contain the password; they can name host and user.
        code = exit_code_for(exc)
        if state.json:
            _json({"error": str(exc), "error_type": type(exc).__name__, "exit_code": code,
                   # a refusal: every problem one by one (the message groups repeats, Pagila trial T8)
                   **({"problems": exc.problems} if isinstance(exc, UnsupportedSchemaError) else {})})
        else:
            typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code) from None


def _json(obj) -> None:
    """`pgv --json ...`: ONE JSON document on stdout (progress and notes go to stderr)."""
    import json
    typer.echo(json.dumps(obj, default=str, sort_keys=True))


def _conflicts_json(conflicts) -> list[dict]:
    return [{"kind": getattr(c, "kind", None) or getattr(c, "what", None),
             "table": getattr(c, "table", None) or getattr(c, "name", None),
             "record": str(c.record) if getattr(c, "record", None) else None,
             "columns": list(getattr(c, "columns", ()) or ()), "message": str(c)} for c in conflicts]


class _State:
    repo_dir: Path = Path(".")
    json: bool = False


state = _State()


@app.callback()
def _main(repo_dir: Path = typer.Option(Path("."), "--repo-dir", "-C",
                                        help="Folder that holds .pgv/ (default: current folder)."),
          json_output: bool = typer.Option(False, "--json", help="Machine-readable output: one JSON document on "
                                                                  "stdout (status, log, diff, merge, verify, commit, "
                                                                  "push, fetch); errors too.")) -> None:
    state.repo_dir = repo_dir
    state.json = json_output


ServerOpt = typer.Option(None, "--server", "--source", "-s",
                         help=f"Connection to the server of the working databases (or set {cfgmod.ENV_SERVER}).")
MetaOpt = typer.Option(None, "--meta", help=f"Metadata database (or set {cfgmod.ENV_META}).")


class Ctx:
    """Configuration + repository for one command; the server connection
    string is only demanded by commands that touch a working database."""

    def __init__(self, meta_flag: str | None, server_flag: str | None = None) -> None:
        self.cfg = cfgmod.load(state.repo_dir)
        meta = MetadataStore(cfgmod.pick_dsn(meta_flag, cfgmod.ENV_META, self.cfg.metadata_dsn, "metadata database"))
        self.repo = Repository.open(meta, LocalObjectStore(self.cfg.store_path), self.cfg.name)
        if self.cfg.lazy_remote:                 # a partial clone: missing objects come from the remote
            self.repo.store = LazyObjectStore(self.repo.store, rm.remote_store(self.repo, self.cfg.lazy_remote))
        self._server_flag = server_flag

    @property
    def branch(self) -> str:
        return self.cfg.worktree

    def workspace(self) -> Workspace:
        server = cfgmod.pick_dsn(self._server_flag, SERVER_ENVS, self.cfg.server_dsn, "server")
        ws = Workspace(self.repo, server)
        if self.branch == "main" and not ws.worktrees():
            # A Phase 1 repository: register its database as the working database of main.
            ws.adopt("main", server)
            typer.echo(f"note: registered {mask_dsn(server)} as the working database of branch main",
                       err=state.json)
        return ws



def _progress(table: str, rows: int) -> None:
    """One line per table, overwritten in place, on stderr (keeps stdout clean for scripts)."""
    typer.echo(f"\r  reading {table}: {rows:,} rows", err=True, nl=False)


def _short(h: str | None) -> str:
    return h[:12] if h else "none"


# -- init / commit / status / log / restore / verify --------------------------------

@app.command()
def init(name: str = typer.Option(..., "--name", help="Repository name."),
         server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt,
         schema: str = typer.Option("public", "--schema", help="Schema to version."),
         store: str = typer.Option("store", "--store", help="Object-store folder (relative to .pgv/).")) -> None:
    """Start versioning a database.  Inspects it first; creates nothing if it cannot be versioned."""
    def run() -> None:
        root = state.repo_dir
        if (root / cfgmod.CONFIG_DIR / cfgmod.CONFIG_FILE).exists():
            raise cfgmod.ConfigError(f"{root / cfgmod.CONFIG_DIR} already holds a pgv configuration")
        src = cfgmod.pick_dsn(server, SERVER_ENVS, None, "database")
        met = cfgmod.pick_dsn(meta, cfgmod.ENV_META, None, "metadata database")
        cfg = cfgmod.Config(root, name, schema, store,
                            None if cfgmod.has_password(src) else src, None if cfgmod.has_password(met) else met)
        repo, warnings = Repository.init(MetadataStore(met), LocalObjectStore(cfg.store_path), name, src, schema,
                                         store_uri=str(cfg.store_path))
        cfgmod.save(cfg)
        typer.echo(f"initialised repository {name!r} for schema {schema!r} of {mask_dsn(src)}")
        typer.echo(f"objects: {cfg.store_path}; this folder works on branch main")
        for what, dsn, env in (("server", src, cfgmod.ENV_SERVER), ("metadata", met, cfgmod.ENV_META)):
            if cfgmod.has_password(dsn):
                typer.echo(f"note: the {what} connection string has a password, so it was not saved; "
                           f"pass it with an option or set {env} for later commands")
        for w in warnings:
            typer.echo(f"warning: {w}")
    _guard(run)


@app.command()
def commit(message: str = typer.Option(..., "--message", "-m", help="Commit message."),
           author: Optional[str] = typer.Option(None, "--author", help="Default: your login name."),
           allow_empty: bool = typer.Option(False, "--allow-empty", help="Commit even if nothing changed."),
           timeout: Optional[str] = typer.Option(None, "--timeout",
                                                 help="Cancel the capture after this long, e.g. 30min."),
           quiet: bool = typer.Option(False, "--quiet", "-q", help="No progress output."),
           server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Commit this folder's working database to its branch."""
    def run() -> None:
        ctx = Ctx(meta, server)
        r = ctx.workspace().commit(ctx.branch, message, author or getpass.getuser(), allow_empty=allow_empty,
                                   timeout=timeout, progress=None if quiet or state.json else _progress)
        if state.json:
            return _json({"commit": r.commit, "parent": r.parent, "branch": ctx.branch, "warnings": r.warnings,
                          "objects_written": r.objects_written, "bytes_written": r.bytes_written,
                          "tables": {t: s.__dict__ for t, s in r.tables.items()}})
        typer.echo(f"committed {_short(r.commit)} on {ctx.branch} (parent {_short(r.parent)})")
        for t, s in r.tables.items():
            typer.echo(f"  {t}: {s.rows} rows (+{s.inserted} ~{s.updated} -{s.deleted}), "
                       f"{s.chunks} chunks, {s.chunks_written} written")
        typer.echo(f"objects written: {r.objects_written} ({r.bytes_written / 1024:.1f} KB)")
        for w in r.warnings:
            typer.echo(f"warning: {w}")
    _guard(run)


@app.command()
def status(server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Show what a commit would change (reads the database, writes nothing)."""
    def run() -> None:
        ctx = Ctx(meta, server)
        ws = ctx.workspace()
        w = ws.worktree(ctx.branch)
        s = ws.status(ctx.branch)
        head = ctx.repo.head(ctx.branch)
        if state.json:
            return _json({"branch": ctx.branch, "database": w.database, "base": w.base_commit, "head": head,
                          "behind": head != w.base_commit, "clean": s.clean, "schema_changed": s.schema_changed,
                          "tables_added": s.tables_added, "tables_removed": s.tables_removed,
                          "tables": {t: {"inserted": x.inserted, "updated": x.updated, "deleted": x.deleted}
                                     for t, x in s.tables.items()},
                          "sequences_changed": s.sequences_changed, "warnings": s.warnings})
        typer.echo(f"on branch {ctx.branch} (database {w.database}), base {_short(w.base_commit)}")
        if head != w.base_commit:
            typer.echo(f"warning: branch {ctx.branch} is at {_short(head)}, ahead of this database; committing "
                       f"is refused until it is brought up to date (merge, Phase 3)")
        if s.clean:
            typer.echo("nothing to commit: the database matches its base")
            return
        if s.head and s.schema_changed:
            typer.echo("schema changed (see `pgv diff --schema-only`)")
        for t in s.tables_added:
            typer.echo(f"  new table {t}")
        for t in s.tables_removed:
            typer.echo(f"  table {t} removed")
        for t, st in s.tables.items():
            typer.echo(f"  {t}: +{st.inserted} ~{st.updated} -{st.deleted} rows")
        if s.sequences_changed:
            typer.echo(f"  sequences changed: {', '.join(s.sequences_changed)}")
        for warning in s.warnings:
            typer.echo(f"warning: {warning}")
    _guard(run)


@app.command()
def log(ref: Optional[str] = typer.Argument(None, help="Branch or commit (default: this folder's branch)."),
        meta: Optional[str] = MetaOpt) -> None:
    """List the history reachable from a branch or commit, newest first."""
    def run() -> None:
        ctx = Ctx(meta)
        if state.json:
            return _json([{"id": h, "parents": list(c.parents), "author": c.author, "time": c.time.isoformat(),
                           "message": c.message, "pg_major": c.pg_major} for h, c in ctx.repo.log(ref or ctx.branch)])
        for h, c in ctx.repo.log(ref or ctx.branch):
            typer.echo(f"commit {h}")
            if len(c.parents) > 1:
                typer.echo(f"Merge:  {' '.join(_short(p) for p in c.parents)}")
            typer.echo(f"Author: {c.author}")
            typer.echo(f"Date:   {c.time.strftime('%Y-%m-%d %H:%M:%S')} UTC   (PostgreSQL {c.pg_major})")
            typer.echo("")
            for line in c.message.splitlines() or [""]:
                typer.echo(f"    {line}")
            typer.echo("")
    _guard(run)


@app.command()
def restore(ref: str = typer.Argument(..., help="Branch name or commit id."),
            target: str = typer.Option(..., "--target", "-t", help="EMPTY database to restore into."),
            meta: Optional[str] = MetaOpt) -> None:
    """Rebuild a commit into an empty database, verified before it is kept."""
    def run() -> None:
        r = Ctx(meta).repo.restore(ref, target)
        typer.echo(f"restored {_short(r.commit)} into {mask_dsn(target)}: {r.tables} tables, {r.rows} rows, verified")
        for w in r.warnings:
            typer.echo(f"warning: {w}")
    _guard(run)


@app.command()
def verify(ref: Optional[str] = typer.Argument(None, help="Branch or commit (default: this folder's branch)."),
           meta: Optional[str] = MetaOpt) -> None:
    """Check a commit's stored objects (no database needed except metadata to resolve names)."""
    def run() -> None:
        ctx = Ctx(meta)
        report = ctx.repo.verify(ref or ctx.branch)
        if state.json:
            _json({"commit": report.commit, "ok": report.ok, "problems": report.problems,
                   "chunks_checked": report.chunks_checked, "rows_checked": report.rows_checked})
            if not report.ok:
                raise typer.Exit(EXIT_DAMAGED)
            return
        if report.ok:
            typer.echo(f"ok: {_short(report.commit)}: {report.chunks_checked} chunks, {report.rows_checked} rows checked")
            return
        typer.echo(f"commit {_short(report.commit)} has {len(report.problems)} problem(s):", err=True)
        for p in report.problems:
            typer.echo(f"  - {p}", err=True)
        raise typer.Exit(EXIT_DAMAGED)
    _guard(run)


# -- diff / show ------------------------------------------------------------------------

@app.command("diff")
def diff_cmd(old: Optional[str] = typer.Argument(None, help="Commit or branch (default: this database's base)."),
             new: Optional[str] = typer.Argument(None, help="Commit or branch (default: this working database)."),
             schema_only: bool = typer.Option(False, "--schema-only"),
             data_only: bool = typer.Option(False, "--data-only"),
             stat: bool = typer.Option(False, "--stat", help="Counts only (bounded memory)."),
             table: Optional[list[str]] = typer.Option(None, "--table", "-t", help="Limit the data diff to tables."),
             limit: int = typer.Option(20, "--limit", help="Rows shown per table."),
             max_rows: int = typer.Option(DEFAULT_DIFF_ROW_LIMIT, "--max-rows",
                                          help="Stop if more changed rows than this would be held in memory."),
             server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Show schema and row differences, matched by record identity.

    No refs: working database vs its base.  One ref: that ref vs the working
    database.  Two refs: OLD vs NEW."""
    def run() -> None:
        if schema_only and data_only:
            raise cfgmod.ConfigError("--schema-only and --data-only exclude each other")
        ctx = Ctx(meta, server)
        tables = {t if "." in t else f"{ctx.repo.info.schema_name}.{t}" for t in table} if table else None
        opts = dict(tables=tables, limit=max_rows, stat=stat, include_schema=not data_only,
                    include_data=not schema_only)
        if new is not None:
            d = diff(commit_side(ctx.repo.store, ctx.repo.resolve(old)),
                     commit_side(ctx.repo.store, ctx.repo.resolve(new)), **opts)
        else:
            ws = ctx.workspace()
            w, dsn = ws.bound_dsn(ctx.branch)
            base = ctx.repo.resolve(old) if old else w.base_commit
            if base is None:
                raise cfgmod.ConfigError("nothing to compare with: this branch has no commits yet (try `pgv status`)")
            parent = load_commit(ctx.repo.store, w.base_commit).manifest if w.base_commit else None
            with connect(dsn) as conn, working_side(conn, ctx.repo.store, ctx.repo.info.schema_name, parent,
                                                    ctx.repo.chosen_keys(w.base_commit)) as live:
                d = diff(commit_side(ctx.repo.store, base), live, **opts)
        if state.json:
            from pgv.core.diff import diff_to_json
            return _json(diff_to_json(d, True))
        for line in render_diff(d, rows=limit, stat=stat):
            typer.echo(line)
    _guard(run)


@app.command()
def show(ref: Optional[str] = typer.Argument(None, help="Commit or branch (default: this folder's branch)."),
         limit: int = typer.Option(20, "--limit", help="Rows shown per table."),
         meta: Optional[str] = MetaOpt) -> None:
    """Show one commit and what it changed compared with its first parent."""
    def run() -> None:
        ctx = Ctx(meta)
        h = ctx.repo.resolve(ref or ctx.branch)
        loaded = load_commit(ctx.repo.store, h)
        c = loaded.commit
        typer.echo(f"commit {h}")
        typer.echo(f"Author: {c.author}")
        typer.echo(f"Date:   {c.time.strftime('%Y-%m-%d %H:%M:%S')} UTC   (PostgreSQL {c.pg_major})")
        typer.echo(f"Parents: {' '.join(_short(p) for p in c.parents) or 'none (first commit)'}")
        typer.echo("")
        for line in c.message.splitlines() or [""]:
            typer.echo(f"    {line}")
        typer.echo("")
        if not c.parents:
            for t, e in loaded.manifest.tables.items():
                typer.echo(f"table {t}: {e.rows} rows")
            return
        for line in render_diff(diff(commit_side(ctx.repo.store, c.parents[0]), commit_side(ctx.repo.store, h)),
                                rows=limit):
            typer.echo(line)
    _guard(run)


# -- branches, checkout, worktrees -------------------------------------------------------

@app.command()
def branch(name: Optional[str] = typer.Argument(None, help="Branch to create (or delete with -d)."),
           start: Optional[str] = typer.Option(None, "--from", help="Start point (default: this folder's branch)."),
           delete: bool = typer.Option(False, "-d", "--delete", help="Delete the branch."),
           force: bool = typer.Option(False, "--force", help="With -d: delete even if its commits become unreachable."),
           meta: Optional[str] = MetaOpt) -> None:
    """List branches, create one, or delete one."""
    def run() -> None:
        ctx = Ctx(meta)
        ws = Workspace(ctx.repo, "")          # branch bookkeeping needs no server connection
        if name is None:
            for b in ws.branches():
                mark = "*" if b.name == ctx.branch else " "
                where = f"  database {b.worktree.database}" if b.worktree else ""
                typer.echo(f"{mark} {b.name:20} {_short(b.head)}{where}")
            return
        if delete:
            ws.delete_branch(name, force=force)
            typer.echo(f"deleted branch {name}")
            return
        head = ws.create_branch(name, start or ctx.branch)
        typer.echo(f"created branch {name} at {_short(head)} (no database yet: `pgv checkout {name}` makes one)")
    _guard(run)


@app.command()
def checkout(target: str = typer.Argument(..., help="Branch to switch to."),
             create: bool = typer.Option(False, "-b", help="Create the branch first."),
             start: Optional[str] = typer.Option(None, "--from", help="With -b: start point (default: this branch)."),
             database: Optional[str] = typer.Option(None, "--database", help="Name for a new working database."),
             no_check: bool = typer.Option(False, "--no-check",
                                           help="Skip checking the current database for uncommitted changes."),
             server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Switch this folder to another branch's working database (created the first time)."""
    def run() -> None:
        ctx = Ctx(meta, server)
        ws = ctx.workspace()
        leaving = ctx.branch
        if not no_check and leaving != target and leaving in ws.worktrees() and not ws.status(leaving).clean:
            typer.echo(f"note: {leaving}'s database has uncommitted changes; they stay there until you come back")
        w, created = ws.checkout(target, create=create, from_ref=(start or leaving) if create else None,
                                 database=database)
        ctx.cfg.worktree = target
        cfgmod.save(ctx.cfg)
        made = f" (new database, restored from {_short(w.base_commit)})" if created else ""
        typer.echo(f"switched to branch {target}: database {w.database}{made}")
    _guard(run)


@app.command()
def merge(source: str = typer.Argument(..., help="Branch or commit to merge into this folder's branch."),
          message: Optional[str] = typer.Option(None, "--message", "-m", help="Merge commit message."),
          author: Optional[str] = typer.Option(None, "--author", help="Default: your login name."),
          prefer: Optional[str] = typer.Option(None, "--prefer",
                                               help="Resolve ROW conflicts by taking 'ours' or 'theirs'."),
          no_ff: bool = typer.Option(False, "--no-ff", help="Make a merge commit even when a fast-forward is possible."),
          dry_run: bool = typer.Option(False, "--dry-run", help="Check everything, publish nothing."),
          max_rows: int = typer.Option(DEFAULT_DIFF_ROW_LIMIT, "--max-rows",
                                       help="Stop if more changed rows than this would be held in memory."),
          resolutions: Optional[Path] = typer.Option(None, "--resolutions", help="A JSON file resolving conflicts one "
                                                     "by one (see `pgv merge --help` and docs/PHASE5_SPEC.md 5e)."),
          server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Merge another branch into this folder's branch (three-way, by record identity)."""
    def run() -> None:
        if prefer not in (None, "ours", "theirs"):
            raise cfgmod.ConfigError("--prefer must be 'ours' or 'theirs'")
        import json
        from pgv.merge.three_way import resolutions_from_json
        res = None
        if resolutions is not None:
            try:
                res = resolutions_from_json(json.loads(resolutions.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                raise cfgmod.ConfigError(f"cannot read {resolutions} ({type(exc).__name__})") from None
        ctx = Ctx(meta, server)
        try:
            r = merge_into(ctx.workspace(), ctx.branch, source, author=author or getpass.getuser(), message=message,
                           prefer=prefer, no_ff=no_ff, dry_run=dry_run, limit=max_rows, resolutions=res)
        except MergeConflictsError as exc:
            if state.json:
                _json({"kind": "conflicts", "published": False, "conflicts": _conflicts_json(exc.conflicts)})
                raise typer.Exit(EXIT_CONFLICTS)
            typer.echo(f"merge stopped: {len(exc.conflicts)} conflict(s), nothing was published:", err=True)
            for c in exc.conflicts:
                rec = f" [record {c.record}]" if getattr(c, "record", None) else ""
                typer.echo(f"  - {c}{rec}", err=True)
            if any(getattr(c, "record", None) for c in exc.conflicts):
                typer.echo("  row conflicts can be resolved all at once with --prefer ours|theirs, or one by one with "
                           "--resolutions FILE (table + record above, and a choice); constraint conflicts need a fix on "
                           "one of the branches", err=True)
            raise typer.Exit(EXIT_CONFLICTS)
        if state.json:
            _json({"kind": r.kind, "commit": r.commit, "base": r.base, "published": r.kind in ("merge", "fast-forward"),
                   "conflicts": _conflicts_json(r.conflicts), "worktree_updated": r.worktree_updated, "note": r.note,
                   "remaps": [{"table": x.table, "theirs_key": x.theirs_key, "new_key": x.new_key} for x in r.remaps]})
            if r.conflicts:
                raise typer.Exit(EXIT_CONFLICTS)
            return
        if r.kind == "dry run":
            typer.echo(f"dry run: {len(r.conflicts)} conflict(s), {len(r.remaps)} record(s) would be renumbered"
                       + (f"; {r.note}" if r.note else ""))
            for c in r.conflicts:
                typer.echo(f"  - {c}")
            if r.conflicts:
                raise typer.Exit(EXIT_CONFLICTS)
            return
        if r.kind == "up to date":
            typer.echo(f"already up to date: {r.note}")
            return
        typer.echo(f"{r.kind}: {ctx.branch} is now at {_short(r.commit)}" + (f" (merge base {_short(r.base)})" if r.base and r.kind == "merge" else ""))
        if r.remaps:
            typer.echo(f"{len(r.remaps)} record(s) from {source} got new numbers because theirs were taken "
                       f"(references to them were rewritten too):")
            by_table: dict[str, list] = {}
            for x in r.remaps:
                by_table.setdefault(x.table, []).append(x)
            for table, xs in by_table.items():
                shown = ", ".join(f"{x.theirs_key} -> {x.new_key}" for x in xs[:5])
                more = f", ... ({len(xs) - 5} more)" if len(xs) > 5 else ""
                typer.echo(f"  {table}: {shown}{more}")
        typer.echo("working database updated" if r.worktree_updated else f"warning: {r.note}")
    _guard(run)


@app.command()
def update(server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Bring this folder's working database up to its branch head (fast-forward only)."""
    def run() -> None:
        ctx = Ctx(meta, server)
        typer.echo(ctx.workspace().update(ctx.branch))
    _guard(run)


@app.command()
def gc(apply: bool = typer.Option(False, "--apply", help="Really delete (default: only report)."),
       grace_hours: float = typer.Option(24.0, "--grace-hours", help="Keep unreachable objects used this recently."),
       meta: Optional[str] = MetaOpt) -> None:
    """Find (and with --apply delete) stored objects that no branch or working database can reach."""
    def run() -> None:
        r = collect_garbage(Ctx(meta).repo, apply=apply, grace=timedelta(hours=grace_hours))
        mb = lambda n: f"{n / 1048576:.1f} MB"  # noqa: E731
        typer.echo(f"reachable: {r.reachable_commits} commits, {r.reachable_objects} objects")
        typer.echo(f"unreachable: {r.unreachable_objects} objects ({mb(r.unreachable_bytes)}), "
                   f"{r.kept_recent} kept because used in the last {grace_hours:g} h")
        if r.unreachable_commits:
            typer.echo(f"unreachable commits: {', '.join(c[:12] for c in r.unreachable_commits[:10])}"
                       + (" ..." if len(r.unreachable_commits) > 10 else ""))
        if r.missing_objects:
            typer.echo(f"warning: {len(r.missing_objects)} reachable object(s) are missing; run `pgv doctor`")
        if apply:
            typer.echo(f"deleted {r.deleted_objects} objects ({mb(r.deleted_bytes)}); this cannot be undone")
        else:
            typer.echo("nothing deleted (report only); run `pgv gc --apply` to delete")
    _guard(run)


@app.command()
def doctor(repair: bool = typer.Option(False, "--repair", help="Fix the safe findings."),
           quick: bool = typer.Option(False, "--quick", help="Skip verifying every reachable object."),
           server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Find what crashes leave behind (and with --repair fix the safe parts)."""
    def run() -> None:
        ctx = Ctx(meta, server)
        try:
            ws: Workspace | None = ctx.workspace()
        except cfgmod.ConfigError:
            ws = None
            typer.echo("note: no server connection, so working databases and scratch databases were not checked")
        report = run_doctor(ctx.repo, ws, repair=repair, check_objects=not quick)
        if not report.findings:
            typer.echo("no problems found")
            return
        for f in report.findings:
            typer.echo(f"  {f}")
        if report.unresolved:
            hint = "" if repair else " (`pgv doctor --repair` fixes the safe ones)"
            typer.echo(f"{len(report.unresolved)} problem(s) left{hint}")
            raise typer.Exit(EXIT_DAMAGED if report.damaged else EXIT_REFUSED)
        typer.echo("all problems repaired")
    _guard(run)


@worktree_app.command("list")
def worktree_list(meta: Optional[str] = MetaOpt) -> None:
    """List working databases."""
    def run() -> None:
        ctx = Ctx(meta)
        for b, w in ctx.repo.meta.worktrees(ctx.repo.id).items():
            mark = "*" if b == ctx.branch else " "
            origin = "created by pgv" if w.created_by_pgv else "your database"
            typer.echo(f"{mark} {b:20} {w.database:30} base {_short(w.base_commit)}  ({origin})")
    _guard(run)


@worktree_app.command("remove")
def worktree_remove(target: str = typer.Argument(..., help="Branch whose working database to remove."),
                    force: bool = typer.Option(False, "--force", help="Even with uncommitted changes."),
                    server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Remove a working database (dropped only if pgv created it)."""
    def run() -> None:
        ctx = Ctx(meta, server)
        typer.echo(ctx.workspace().remove(target, force=force, current=ctx.branch))
    _guard(run)


# -- team server (Phase 5) ---------------------------------------------------------------

ConfigOpt = typer.Option(..., "--config", help="The server's configuration file (server.toml).")


@app.command()
def serve(config: Path = ConfigOpt) -> None:
    """Run the team server (needs pgv[server])."""
    def run() -> None:
        from pgv.server.app import serve as run_server
        from pgv.server.config import load
        cfg = load(config)
        typer.echo(f"pgv server on {'https' if cfg.tls else 'http'}://{cfg.host}:{cfg.port}")
        run_server(cfg)
    _guard(run)


@server_app.command("create-admin")
def server_create_admin(config: Path = ConfigOpt,
                        username: str = typer.Option(..., "--username")) -> None:
    """Create the first server administrator (password from PGV_ADMIN_PASSWORD, or asked for)."""
    def run() -> None:
        import os
        from pgv.server.accounts import Accounts
        from pgv.server.config import load
        cfg = load(config)
        password = os.environ.get("PGV_ADMIN_PASSWORD") or getpass.getpass("password for the new administrator: ")
        meta = MetadataStore(cfg.metadata_dsn)
        meta.migrate()
        Accounts(meta).create_user(username, password, is_admin=True)
        typer.echo(f"created server administrator {username!r}")
    _guard(run)


@app.command("ci-check")
def ci_check(url: str = typer.Argument(..., help="The repository on a pgv server: https://host/api/v1/repos/NAME."),
             source: str = typer.Option(..., "--source", help="Branch (or commit) to merge."),
             target: str = typer.Option("main", "--target", help="Branch it would be merged into."),
             summary: Optional[Path] = typer.Option(None, "--summary", help="Append a Markdown summary to this file "
                                                    "(GitHub Actions: $GITHUB_STEP_SUMMARY).")) -> None:
    """For CI: would SOURCE merge cleanly into TARGET on the server?  Exit 0 if yes, 3 on conflicts.
    Token from PGV_TOKEN / PGV_TOKEN_FILE; needs read access (details of conflicts need view_data)."""
    def run() -> None:
        from urllib.parse import quote
        from pgv.storage.http import _Api
        r = _Api(url).call("GET", f"/merge-check?source={quote(source)}&target={quote(target)}").json()
        if summary is not None:
            lines = [f"### pgv: `{source}` into `{target}`", ""]
            verdict = {"up to date": "already contained in the target", "fast-forward": "merges cleanly (fast-forward)",
                       "merge": "merges cleanly", "conflicts": f"**{len(r['conflicts'])} conflict(s)**"}[r["kind"]]
            lines.append(f"Result: {verdict}" + ("" if r["constraints_checked"] else
                                                 " (constraints not checked: the server has no scratch database)"))
            if r["changes"]:
                lines += ["", "| table | added | changed | removed |", "|---|---|---|---|"]
                lines += [f"| {t} | {c['added']} | {c['changed']} | {c['removed']} |" for t, c in r["changes"]["tables"].items()]
                if r["changes"]["schema"]:
                    lines += ["", f"{r['changes']['schema']} schema change(s)"]
            if r["conflicts"]:
                lines += ["", "| conflict | table | columns | record |", "|---|---|---|---|"]
                lines += [f"| {c['kind']} | {c['table']} | {', '.join(c['columns'])} | {c['record'] or ''} |"
                          for c in r["conflicts"]]
            with open(summary, "a", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        if state.json:
            _json(r)
        else:
            typer.echo(f"{source} into {target}: {r['kind']}" + (f", {len(r['conflicts'])} conflict(s)" if r["conflicts"] else ""))
            for c in r["conflicts"]:
                typer.echo(f"  - {c.get('detail') or c['kind'] + ' in ' + str(c['table'])}")
        if r["kind"] == "conflicts":
            raise typer.Exit(EXIT_CONFLICTS)
    _guard(run)


# -- keys for tables without a primary key (decision 55) --------------------------------

@key_app.command("set")
def key_set(table: str = typer.Argument(...), constraint: str = typer.Argument(..., help="A UNIQUE constraint "
                                                                                           "over NOT NULL columns."),
            server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Identify the rows of a table without a primary key by one of its UNIQUE constraints."""
    def run() -> None:
        ctx = Ctx(meta, server)
        _, dsn = ctx.workspace().bound_dsn(ctx.branch)
        cols = ctx.repo.choose_key(dsn, table, constraint)
        typer.echo(f"table {table} will be identified by {constraint} ({', '.join(cols)}) from the next commit. "
                   f"If that constraint is later removed or changed, every commit and status will warn you")
    _guard(run)


@key_app.command("list")
def key_list(meta: Optional[str] = MetaOpt) -> None:
    """Show the keys chosen for tables without a primary key."""
    def run() -> None:
        ctx = Ctx(meta)
        chosen = ctx.repo.meta.chosen_keys(ctx.repo.id)
        for table, (constraint, cols) in chosen.items():
            typer.echo(f"{table:30} {constraint} ({', '.join(cols)})")
        if not chosen:
            typer.echo("no keys chosen (every versioned table has a primary key)")
    _guard(run)


# -- remotes (decision 51) ---------------------------------------------------------------

def _transfer(t) -> str:
    return (f"{t.commits} commit(s), {t.objects} object(s) written ({t.bytes / 1024:.1f} KB)"
            + (f", {t.skipped_chunks} chunk(s) left on the remote" if t.skipped_chunks else ""))


@remote_app.command("add")
def remote_add(name: str = typer.Argument(..., help="Remote name, e.g. origin."),
               store_uri: str = typer.Argument(..., help="A pgv server (https://host/api/v1/repos/NAME), a folder, "
                                                         "or s3://bucket/prefix."),
               remote_meta: Optional[str] = typer.Option(None, "--remote-meta", help="Folder/S3 remotes: their metadata "
                                                         "database (no password: use PGPASSWORD/pgpass)."),
               remote_repo: Optional[str] = typer.Option(None, "--remote-repo", help="Repository name there "
                                                                                     "(default: this one's)."),
               encrypted: bool = typer.Option(False, "--encrypted", help="Encrypt objects on this remote "
                                              "(key from PGV_ENCRYPTION_KEY_FILE or PGV_ENCRYPTION_KEY)."),
               meta: Optional[str] = MetaOpt) -> None:
    """Record a remote."""
    def run() -> None:
        ctx = Ctx(meta)
        rm.add_remote(ctx.repo, name, store_uri, remote_meta, remote_repo, encrypted=encrypted)
        typer.echo(f"added remote {name!r}: {store_uri}" + (f" + {mask_dsn(remote_meta)}" if remote_meta else "")
                   + ("; objects are encrypted there. Keep the key safe: without it the remote's data is lost"
                      if encrypted else ""))
    _guard(run)


@remote_app.command("list")
def remote_list(meta: Optional[str] = MetaOpt) -> None:
    """List remotes and their remote-tracking names."""
    def run() -> None:
        ctx = Ctx(meta)
        refs = ctx.repo.meta.remote_refs(ctx.repo.id)
        for name, (uri, dsn, there, enc) in ctx.repo.meta.remotes(ctx.repo.id).items():
            typer.echo(f"{name:10} {uri}  {mask_dsn(dsn)}  repository {there!r}" + ("  (encrypted)" if enc else ""))
            for ref, commit in refs.items():
                if ref.startswith(name + "/"):
                    typer.echo(f"  {ref:30} {_short(commit)}")
    _guard(run)


@remote_app.command("keygen")
def remote_keygen(out: Path = typer.Argument(..., help="File to create (keep it OUTSIDE the repository).")) -> None:
    """Make a new random encryption key file for encrypted remotes."""
    def run() -> None:
        from pgv.storage.encrypted import new_master_key
        with open(out, "x", encoding="ascii") as f:      # never overwrites an existing key
            f.write(new_master_key() + "\n")
        typer.echo(f"wrote a new key to {out}. Back it up somewhere safe: losing it loses the encrypted remote's "
                   f"data. Use it with PGV_ENCRYPTION_KEY_FILE={out}")
    _guard(run)


@remote_app.command("remove")
def remote_remove(name: str = typer.Argument(...), meta: Optional[str] = MetaOpt) -> None:
    """Forget a remote and its remote-tracking names (nothing on the remote is touched)."""
    def run() -> None:
        ctx = Ctx(meta)
        ctx.repo.meta.remove_remote(ctx.repo.id, name)
        typer.echo(f"removed remote {name!r}")
    _guard(run)


@app.command()
def push(branch: Optional[str] = typer.Argument(None, help="Branch to push (default: this folder's)."),
         to: str = typer.Option("origin", "--remote", help="Remote name."), meta: Optional[str] = MetaOpt) -> None:
    """Upload a branch: objects first, then the remote branch moves (fast-forward only)."""
    def run() -> None:
        ctx = Ctx(meta)
        b = branch or ctx.branch
        t = rm.push(ctx.repo, to, b)
        if state.json:
            return _json({"branch": b, "remote": to, "commit": ctx.repo.head(b), **t.__dict__})
        typer.echo("; ".join(t.notes) if t.notes else f"pushed {b} to {to}: {_transfer(t)}")
    _guard(run)


@app.command()
def fetch(name: str = typer.Argument("origin", help="Remote name."), meta: Optional[str] = MetaOpt) -> None:
    """Download the remote's new commits; its branches become NAME/branch (merge them with `pgv merge`)."""
    def run() -> None:
        ctx = Ctx(meta)
        t = rm.fetch(ctx.repo, name, partial=bool(ctx.cfg.lazy_remote))
        if state.json:
            return _json({"remote": name, **t.__dict__, "refs": {r: c for r, c in ctx.repo.meta.remote_refs(
                ctx.repo.id).items() if r.startswith(name + "/")}})
        typer.echo(f"fetched from {name}: {_transfer(t)}")
        for ref, commit in ctx.repo.meta.remote_refs(ctx.repo.id).items():
            if ref.startswith(name + "/"):
                typer.echo(f"  {ref:30} {_short(commit)}")
    _guard(run)


@app.command()
def clone(store_uri: str = typer.Argument(..., help="A pgv server URL, or the remote's object store (folder, s3://)."),
          remote_meta: Optional[str] = typer.Option(None, "--remote-meta", help="Folder/S3: its metadata database."),
          remote_repo: Optional[str] = typer.Option(None, "--remote-repo", help="Folder/S3: repository name there."),
          name: Optional[str] = typer.Option(None, "--name", help="Local repository name (default: the same)."),
          partial: bool = typer.Option(False, "--partial", help="Download chunks only when first needed."),
          encrypted: bool = typer.Option(False, "--encrypted", help="The remote is encrypted (key from "
                                                                     "PGV_ENCRYPTION_KEY_FILE / PGV_ENCRYPTION_KEY)."),
          server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt,
          store: str = typer.Option("store", "--store", help="Object-store folder (relative to .pgv/).")) -> None:
    """Copy a remote repository here and check out main into a new working database."""
    def run() -> None:
        root = state.repo_dir
        if (root / cfgmod.CONFIG_DIR / cfgmod.CONFIG_FILE).exists():
            raise cfgmod.ConfigError(f"{root / cfgmod.CONFIG_DIR} already holds a pgv configuration")
        srv = cfgmod.pick_dsn(server, SERVER_ENVS, None, "server")
        met = cfgmod.pick_dsn(meta, cfgmod.ENV_META, None, "metadata database")
        from pgv.storage.http import is_http, split
        if is_http(store_uri):
            remote_repo_ = split(store_uri)[1]
        elif not (remote_meta and remote_repo):
            raise cfgmod.ConfigError("a folder or S3 remote needs --remote-meta and --remote-repo")
        else:
            remote_repo_ = remote_repo
        local_name = name or remote_repo_
        cfg = cfgmod.Config(root, local_name, "?", store, None if cfgmod.has_password(srv) else srv,
                            None if cfgmod.has_password(met) else met, "main", "origin" if partial else None)
        local = LocalObjectStore(cfg.store_path)
        st = LazyObjectStore(local, None) if partial else local          # clone() connects it to the remote
        repo, t = rm.clone(MetadataStore(met), st, local_name, str(cfg.store_path), store_uri, remote_meta or "",
                           remote_repo_, partial=partial, encrypted=encrypted)
        w, _ = Workspace(repo, srv).checkout("main")
        cfg.schema = repo.info.schema_name
        cfgmod.save(cfg)
        typer.echo(f"cloned {remote_repo_!r} as {local_name!r}: {_transfer(t)}")
        typer.echo(f"branch main works in database {w.database!r}" + ("; chunks download on first use" if partial
                                                                       else ""))
    _guard(run)


@track_app.command("enable")
def track_enable(server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Install the tracker (schema pgv_track + one trigger per table) in every working database."""
    def run() -> None:
        ctx = Ctx(meta, server)
        branches = ctx.workspace().track_enable()
        typer.echo(f"identity tracking enabled for {', '.join(branches)}. It adds a schema pgv_track and a "
                   f"trigger on each versioned table (one extra row write per insert, delete or key change); "
                   f"`pgv track disable` removes them")
    _guard(run)


@track_app.command("disable")
def track_disable(server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Remove the tracker from every working database."""
    def run() -> None:
        ctx = Ctx(meta, server)
        removed = ctx.workspace().track_disable()
        typer.echo(f"identity tracking disabled; removed from {', '.join(removed) or 'no database'}")
    _guard(run)


@track_app.command("status")
def track_status(server: Optional[str] = ServerOpt, meta: Optional[str] = MetaOpt) -> None:
    """Show whether identities are tracked, and how many changes wait for the next commit."""
    def run() -> None:
        ctx = Ctx(meta, server)
        on, per = ctx.workspace().track_status()
        typer.echo(f"identity tracking is {'on' if on else 'off'} for this repository")
        for b, n in per.items():
            typer.echo(f"  {b:20} " + ("not installed" if n is None else f"{n} logged change(s) since its base"))
    _guard(run)


if __name__ == "__main__":      # python -m pgv.cli.main
    app()
