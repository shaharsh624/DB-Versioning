"""The `pgv` command line: a thin layer over pgv.core.repository.Repository.

This module only parses options, calls the core and prints results; all the
logic (and all the safety) lives in the core, so a future API or UI gets
exactly the same behaviour.

Exit codes
  0  success
  1  refused or not possible: unsupported database, nothing to commit, branch
     moved, non-empty restore target, bad configuration, cannot connect
  2  stored data is damaged or missing (verify found problems, corrupt or
     missing objects, a restore that failed its integrity checks)

Connection strings are never printed with their password (mask_dsn), and are
written to .pgv/config.toml only when they contain no password.
"""
from __future__ import annotations

import getpass
from collections.abc import Callable
from pathlib import Path
from typing import Optional, TypeVar

import psycopg
import typer

from pgv.cli import config as cfgmod
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.errors import (
    ChunkFormatError, DataIntegrityError, ManifestFormatError, ObjectCorruptError, ObjectNotFoundError, PgvError,
)
from pgv.postgres.connection import mask_dsn
from pgv.storage.local import LocalObjectStore

app = typer.Typer(help="Git-like version control for PostgreSQL schema and data.", no_args_is_help=True,
                  add_completion=False)

EXIT_OK, EXIT_REFUSED, EXIT_DAMAGED = 0, 1, 2
_DAMAGED = (ObjectNotFoundError, ObjectCorruptError, ChunkFormatError, ManifestFormatError, DataIntegrityError)
T = TypeVar("T")


def exit_code_for(exc: BaseException) -> int:
    return EXIT_DAMAGED if isinstance(exc, _DAMAGED) else EXIT_REFUSED


def _guard(fn: Callable[[], T]) -> T:
    """Run a command; turn known errors into a message on stderr + exit code."""
    try:
        return fn()
    except (PgvError, psycopg.Error) as exc:
        # psycopg messages never contain the password; they can name host and user.
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(exit_code_for(exc)) from None


class _State:
    repo_dir: Path = Path(".")


state = _State()


@app.callback()
def _main(repo_dir: Path = typer.Option(Path("."), "--repo-dir", "-C",
                                        help="Folder that holds .pgv/ (default: current folder).")) -> None:
    state.repo_dir = repo_dir


def _open(meta_flag: str | None) -> tuple[cfgmod.Config, Repository]:
    cfg = cfgmod.load(state.repo_dir)
    meta = MetadataStore(cfgmod.pick_dsn(meta_flag, cfgmod.ENV_META, cfg.metadata_dsn, "metadata database"))
    return cfg, Repository.open(meta, LocalObjectStore(cfg.store_path), cfg.name)


def _short(h: str | None) -> str:
    return h[:12] if h else "none"


SourceOpt = typer.Option(None, "--source", "-s", help=f"Database to version (or set {cfgmod.ENV_SOURCE}).")
MetaOpt = typer.Option(None, "--meta", help=f"Metadata database (or set {cfgmod.ENV_META}).")


@app.command()
def init(name: str = typer.Option(..., "--name", help="Repository name."),
         source: Optional[str] = SourceOpt, meta: Optional[str] = MetaOpt,
         schema: str = typer.Option("public", "--schema", help="Schema to version."),
         store: str = typer.Option("store", "--store", help="Object-store folder (relative to .pgv/).")) -> None:
    """Start versioning a database.  Inspects it first; creates nothing if it cannot be versioned."""
    def run() -> None:
        root = state.repo_dir
        if (root / cfgmod.CONFIG_DIR / cfgmod.CONFIG_FILE).exists():
            raise cfgmod.ConfigError(f"{root / cfgmod.CONFIG_DIR} already holds a pgv configuration")
        src = cfgmod.pick_dsn(source, cfgmod.ENV_SOURCE, None, "source database")
        met = cfgmod.pick_dsn(meta, cfgmod.ENV_META, None, "metadata database")
        cfg = cfgmod.Config(root, name, schema, store,
                            None if cfgmod.has_password(src) else src, None if cfgmod.has_password(met) else met)
        repo, warnings = Repository.init(MetadataStore(met), LocalObjectStore(cfg.store_path), name, src, schema,
                                         store_uri=str(cfg.store_path))
        cfgmod.save(cfg)
        typer.echo(f"initialised repository {name!r} for schema {schema!r} of {mask_dsn(src)}")
        typer.echo(f"objects: {cfg.store_path}")
        for what, dsn, env in (("source", src, cfgmod.ENV_SOURCE), ("metadata", met, cfgmod.ENV_META)):
            if cfgmod.has_password(dsn):
                typer.echo(f"note: the {what} connection string has a password, so it was not saved; "
                           f"pass it with an option or set {env} for later commands")
        for w in warnings:
            typer.echo(f"warning: {w}")
    _guard(run)


@app.command()
def commit(message: str = typer.Option(..., "--message", "-m", help="Commit message."),
           author: Optional[str] = typer.Option(None, "--author", help="Default: your login name."),
           branch: str = typer.Option("main", "--branch", "-b"),
           allow_empty: bool = typer.Option(False, "--allow-empty", help="Commit even if nothing changed."),
           source: Optional[str] = SourceOpt, meta: Optional[str] = MetaOpt) -> None:
    """Capture the current state of the database as a new commit."""
    def run() -> None:
        cfg, repo = _open(meta)
        src = cfgmod.pick_dsn(source, cfgmod.ENV_SOURCE, cfg.source_dsn, "source database")
        r = repo.commit(src, message, author or getpass.getuser(), branch, allow_empty=allow_empty)
        typer.echo(f"committed {_short(r.commit)} on {branch} (parent {_short(r.parent)})")
        for t, s in r.tables.items():
            typer.echo(f"  {t}: {s.rows} rows (+{s.inserted} ~{s.updated} -{s.deleted}), "
                       f"{s.chunks} chunks, {s.chunks_written} written")
        typer.echo(f"objects written: {r.objects_written} ({r.bytes_written / 1024:.1f} KB)")
        for w in r.warnings:
            typer.echo(f"warning: {w}")
    _guard(run)


@app.command()
def status(branch: str = typer.Option("main", "--branch", "-b"),
           source: Optional[str] = SourceOpt, meta: Optional[str] = MetaOpt) -> None:
    """Show what a commit would change (reads the database, writes nothing)."""
    def run() -> None:
        cfg, repo = _open(meta)
        src = cfgmod.pick_dsn(source, cfgmod.ENV_SOURCE, cfg.source_dsn, "source database")
        s = repo.status(src, branch)
        typer.echo(f"on branch {branch}, head {_short(s.head)}")
        if s.clean:
            typer.echo(f"nothing to commit: the database matches {branch}")
            return
        if s.head and s.schema_changed:
            typer.echo("schema changed")
        for t in s.tables_added:
            typer.echo(f"  new table {t}")
        for t in s.tables_removed:
            typer.echo(f"  table {t} removed")
        for t, st in s.tables.items():
            typer.echo(f"  {t}: +{st.inserted} ~{st.updated} -{st.deleted} rows")
        if s.sequences_changed:
            typer.echo(f"  sequences changed: {', '.join(s.sequences_changed)}")
        for w in s.warnings:
            typer.echo(f"warning: {w}")
    _guard(run)


@app.command()
def log(ref: str = typer.Argument("main", help="Branch name or commit id."), meta: Optional[str] = MetaOpt) -> None:
    """List the history reachable from a branch or commit, newest first."""
    def run() -> None:
        _, repo = _open(meta)
        for h, c in repo.log(ref):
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
        _, repo = _open(meta)
        r = repo.restore(ref, target)
        typer.echo(f"restored {_short(r.commit)} into {mask_dsn(target)}: {r.tables} tables, {r.rows} rows, verified")
        for w in r.warnings:
            typer.echo(f"warning: {w}")
    _guard(run)


@app.command()
def verify(ref: str = typer.Argument("main", help="Branch name or commit id."), meta: Optional[str] = MetaOpt) -> None:
    """Check a commit's stored objects (no database needed except metadata to resolve names)."""
    def run() -> None:
        _, repo = _open(meta)
        report = repo.verify(ref)
        if report.ok:
            typer.echo(f"ok: {_short(report.commit)}: {report.chunks_checked} chunks, {report.rows_checked} rows checked")
            return
        typer.echo(f"commit {_short(report.commit)} has {len(report.problems)} problem(s):", err=True)
        for p in report.problems:
            typer.echo(f"  - {p}", err=True)
        raise typer.Exit(EXIT_DAMAGED)
    _guard(run)


if __name__ == "__main__":      # python -m pgv.cli.main
    app()
