"""Server configuration (server.toml).  Never contains a password or a key: connection strings
are refused if they hold a password (PGPASSWORD or PostgreSQL's password file supply it), and the
at-rest encryption key comes from PGV_SERVER_ENCRYPTION_KEY_FILE.

    [server]
    metadata_dsn = "host=db.example user=pgv dbname=pgv_server"
    store = "D:/pgv-server/objects"          # or s3://bucket/prefix
    scratch_dsn = "host=db.example user=pgv dbname=postgres"   # where merge previews run (5d)
    host = "127.0.0.1"
    port = 8470
    tls_cert = "..."                          # both, or neither (plain HTTP only on 127.0.0.1)
    tls_key = "..."
    encrypt_at_rest = true                    # decision 61
    session_hours = 12
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict

from pgv.errors import RepositoryError

LOCAL_HOSTS = ("127.0.0.1", "::1", "localhost")
KEY_FILE_ENV = "PGV_SERVER_ENCRYPTION_KEY_FILE"
KEY_ENV = "PGV_SERVER_ENCRYPTION_KEY"


@dataclass(frozen=True)
class ServerConfig:
    metadata_dsn: str
    store: str
    scratch_dsn: str | None = None
    host: str = "127.0.0.1"
    port: int = 8470
    tls_cert: str | None = None
    tls_key: str | None = None
    encrypt_at_rest: bool = True
    session_hours: int = 12
    web_dir: str | None = None              # the built web UI (web/dist); found next to pgv when not set

    @property
    def tls(self) -> bool:
        return bool(self.tls_cert and self.tls_key)

    def check(self) -> None:
        for what, dsn in (("metadata_dsn", self.metadata_dsn), ("scratch_dsn", self.scratch_dsn)):
            if dsn and conninfo_to_dict(dsn).get("password"):
                raise RepositoryError(f"server {what} must not contain a password (use PGPASSWORD or pgpass)")
        if bool(self.tls_cert) != bool(self.tls_key):
            raise RepositoryError("give both tls_cert and tls_key, or neither")
        if not self.tls and self.host not in LOCAL_HOSTS:
            raise RepositoryError(f"refusing to serve plain HTTP on {self.host}: passwords and tokens would cross "
                                  f"the network unencrypted. Configure tls_cert and tls_key, or listen on "
                                  f"127.0.0.1 behind a TLS reverse proxy")
        if not 1 <= self.session_hours <= 24 * 30:
            raise RepositoryError("session_hours must be between 1 and 720")


def load(path: str | Path) -> ServerConfig:
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))["server"]
    except (OSError, tomllib.TOMLDecodeError, KeyError) as exc:
        raise RepositoryError(f"{path} is not a valid server configuration ({type(exc).__name__})") from None
    allowed = set(ServerConfig.__dataclass_fields__)
    unknown = set(data) - allowed
    if unknown:
        raise RepositoryError(f"unknown server settings: {', '.join(sorted(unknown))}")
    cfg = ServerConfig(**data)
    cfg.check()
    return cfg
