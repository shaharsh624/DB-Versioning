"""The working-directory configuration: <dir>/.pgv/config.toml.

It records WHICH repository this folder uses (name, schema, object-store path),
which working database ("worktree", i.e. branch) the folder is on, and,
optionally, connection strings.  A connection string is written to the file
ONLY if it contains no password: passwords never touch the disk.  When a DSN
has a password, give it each time with a flag or an environment variable, or
put the password in PostgreSQL's own password file (pgpass.conf on Windows)
and use a DSN without it.

Connection strings:
  server    any connection to the server holding the working databases (the
            server of the database given to `init`); pgv swaps the database
            name per worktree.  Flag --server, env PGV_SERVER_DSN (Phase 1's
            PGV_SOURCE_DSN is still accepted), or the config file.
  metadata  the metadata database.  Flag --meta, env PGV_META_DSN, or config.
Lookup order: flag, then environment, then the config file.
"""
from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict

from pgv.errors import PgvError

CONFIG_DIR = ".pgv"
CONFIG_FILE = "config.toml"
ENV_SERVER = "PGV_SERVER_DSN"
ENV_SOURCE = "PGV_SOURCE_DSN"          # Phase 1 name, still accepted for the server
ENV_META = "PGV_META_DSN"


class ConfigError(PgvError):
    """Missing, invalid or conflicting pgv configuration."""


def has_password(dsn: str) -> bool:
    try:
        return bool(conninfo_to_dict(dsn).get("password"))
    except Exception:            # unparseable: treat as unsafe to store
        return True


@dataclass
class Config:
    root: Path                   # the working directory that holds .pgv/
    name: str
    schema: str
    store: str                   # object-store folder, relative to .pgv/ unless absolute
    server_dsn: str | None = None
    metadata_dsn: str | None = None
    worktree: str = "main"       # the branch whose working database this folder uses
    lazy_remote: str | None = None   # partial clone: missing objects are downloaded from this remote

    @property
    def store_path(self) -> Path:
        p = Path(self.store)
        return p if p.is_absolute() else self.root / CONFIG_DIR / p

    @property
    def path(self) -> Path:
        return self.root / CONFIG_DIR / CONFIG_FILE


def _toml_str(value: str) -> str:
    return json.dumps(value)     # a JSON string is a valid TOML basic string


def save(cfg: Config) -> None:
    for what, dsn in (("server", cfg.server_dsn), ("metadata", cfg.metadata_dsn)):
        if dsn is not None and has_password(dsn):
            raise ConfigError(f"refusing to write a {what} connection string with a password to {cfg.path}")
    lines = ["# pgv working-directory configuration (never contains passwords)", "[repository]",
             f"name = {_toml_str(cfg.name)}", f"schema = {_toml_str(cfg.schema)}", f"store = {_toml_str(cfg.store)}",
             f"worktree = {_toml_str(cfg.worktree)}"]
    if cfg.server_dsn:
        lines.append(f"server_dsn = {_toml_str(cfg.server_dsn)}")
    if cfg.metadata_dsn:
        lines.append(f"metadata_dsn = {_toml_str(cfg.metadata_dsn)}")
    if cfg.lazy_remote:
        lines.append(f"lazy_remote = {_toml_str(cfg.lazy_remote)}")
    cfg.path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg.path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, cfg.path)


def load(root: Path) -> Config:
    path = root / CONFIG_DIR / CONFIG_FILE
    if not path.is_file():
        raise ConfigError(f"no pgv repository here ({path} not found); run `pgv init` first "
                          f"or pass --repo-dir")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))["repository"]
        return Config(root, data["name"], data["schema"], data["store"],
                      data.get("server_dsn", data.get("source_dsn")),      # Phase 1 files used source_dsn
                      data.get("metadata_dsn"), data.get("worktree", "main"), data.get("lazy_remote"))
    except (tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        raise ConfigError(f"{path} is not a valid pgv configuration: {exc}") from None


def pick_dsn(flag: str | None, env_names: str | tuple[str, ...], configured: str | None, what: str) -> str:
    names = (env_names,) if isinstance(env_names, str) else env_names
    dsn = flag or next((os.environ[n] for n in names if os.environ.get(n)), None) or configured
    if not dsn:
        raise ConfigError(f"no {what} connection string: pass it as an option or set {names[0]}")
    return dsn
