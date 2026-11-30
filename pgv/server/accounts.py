"""Users, API tokens, browser sessions, permissions and the audit log (Phase 5a, decision 60).

Nothing secret is ever stored:
  * passwords: Argon2id hashes (argon2-cffi's defaults, the algorithm recommended by OWASP);
  * API tokens and sessions: a random secret (32 bytes) is shown to the user once; only its SHA-256
    is stored, so a copy of the database does not let anyone log in.  (SHA-256 is enough here
    because the secret is random and long, unlike a password.)
The audit log records who did what, to what, and whether it was allowed; never passwords, tokens,
or row values.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import psycopg

from pgv.core.metadata import MetadataStore
from pgv.errors import RepositoryError

ROLES = ("read", "write", "admin")
LOGIN_FAILURE_LIMIT = 10              # per username within LOGIN_FAILURE_WINDOW
LOGIN_FAILURE_WINDOW = timedelta(minutes=15)


def _hasher():
    try:
        from argon2 import PasswordHasher
    except ImportError:
        raise RepositoryError("the pgv server needs the optional extra: pip install pgv[server]") from None
    return PasswordHasher()


def hash_password(password: str) -> str:
    if len(password) < 12:
        raise RepositoryError("a password needs at least 12 characters")
    return _hasher().hash(password)


def password_matches(stored_hash: str, password: str) -> bool:
    from argon2.exceptions import VerifyMismatchError, VerificationError, InvalidHashError
    try:
        return _hasher().verify(stored_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


_DUMMY_HASH: str | None = None


def burn_time_like_a_login(password: str) -> None:
    """Spend the same time as checking a real password, so a wrong USERNAME is not faster than a
    wrong password (which would tell an attacker which usernames exist)."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = _hasher().hash(secrets.token_urlsafe(16))
    password_matches(_DUMMY_HASH, password)


def new_secret(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def secret_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


@dataclass(frozen=True)
class User:
    id: int
    username: str
    is_admin: bool


@dataclass(frozen=True)
class Grant:
    repository: str
    role: str
    view_data: bool


def at_least(role: str | None, needed: str) -> bool:
    return role is not None and ROLES.index(role) >= ROLES.index(needed)


class Accounts:
    def __init__(self, meta: MetadataStore) -> None:
        self.meta = meta

    def _c(self) -> psycopg.Connection:
        return self.meta._connect()

    # -- users --------------------------------------------------------------------------------
    def create_user(self, username: str, password: str, *, is_admin: bool = False) -> User:
        h = hash_password(password)
        with self._c() as c:
            try:
                (uid,) = c.execute("INSERT INTO pgv_meta.users (username, password_hash, is_admin) VALUES (%s, %s, %s) "
                                   "RETURNING id", (username, h, is_admin)).fetchone()
            except psycopg.errors.UniqueViolation:
                raise RepositoryError(f"user {username!r} already exists") from None
            except psycopg.errors.CheckViolation:
                raise RepositoryError("a username is 1-64 letters, digits, _ . or -") from None
        return User(uid, username, is_admin)

    def users(self) -> list[tuple[User, bool]]:
        with self._c() as c:
            return [(User(i, u, a), d) for i, u, a, d in c.execute(
                "SELECT id, username, is_admin, disabled FROM pgv_meta.users ORDER BY username")]

    def user_named(self, username: str) -> User | None:
        with self._c() as c:
            row = c.execute("SELECT id, username, is_admin FROM pgv_meta.users WHERE username = %s",
                            (username,)).fetchone()
        return User(*row) if row else None

    def update_user(self, username: str, *, disabled: bool | None = None, password: str | None = None,
                    is_admin: bool | None = None) -> None:
        sets, args = [], []
        if disabled is not None:
            sets.append("disabled = %s")
            args.append(disabled)
        if password is not None:
            sets.append("password_hash = %s")
            args.append(hash_password(password))
        if is_admin is not None:
            sets.append("is_admin = %s")
            args.append(is_admin)
        if not sets:
            return
        with self._c() as c, c.transaction():
            row = c.execute(f"UPDATE pgv_meta.users SET {', '.join(sets)} WHERE username = %s RETURNING id",
                            (*args, username)).fetchone()
            if row is None:
                raise RepositoryError(f"no user {username!r}")
            if disabled or password is not None:              # a disabled user or new password: log out everywhere
                c.execute("DELETE FROM pgv_meta.sessions WHERE user_id = %s", (row[0],))
            if disabled:
                c.execute("UPDATE pgv_meta.tokens SET revoked = true WHERE user_id = %s", (row[0],))

    def check_password(self, username: str, password: str) -> User | None:
        with self._c() as c:
            row = c.execute("SELECT id, username, is_admin, password_hash, disabled FROM pgv_meta.users "
                            "WHERE username = %s", (username,)).fetchone()
        if row is None:
            burn_time_like_a_login(password)
            return None
        uid, name, admin, h, disabled = row
        if not password_matches(h, password) or disabled:
            return None
        return User(uid, name, admin)

    def recent_login_failures(self, username: str) -> int:
        since = datetime.now(timezone.utc) - LOGIN_FAILURE_WINDOW
        with self._c() as c:
            return c.execute("SELECT count(*) FROM pgv_meta.audit WHERE action = 'login' AND outcome <> 'ok' "
                             "AND username = %s AND at > %s", (username, since)).fetchone()[0]

    # -- tokens -------------------------------------------------------------------------------
    def create_token(self, user: User, name: str, expires_days: int | None = None) -> tuple[int, str]:
        secret = new_secret("pgvt_")
        expires = datetime.now(timezone.utc) + timedelta(days=expires_days) if expires_days else None
        with self._c() as c:
            (tid,) = c.execute("INSERT INTO pgv_meta.tokens (user_id, name, secret_hash, prefix, expires_at) "
                               "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                               (user.id, name, secret_hash(secret), secret[:12], expires)).fetchone()
        return tid, secret

    def tokens(self, user: User) -> list[dict]:
        with self._c() as c:
            return [{"id": i, "name": n, "prefix": p, "created_at": cr.isoformat(),
                     "expires_at": ex.isoformat() if ex else None,
                     "last_used_at": lu.isoformat() if lu else None, "revoked": rv}
                    for i, n, p, cr, ex, lu, rv in c.execute(
                        "SELECT id, name, prefix, created_at, expires_at, last_used_at, revoked FROM pgv_meta.tokens "
                        "WHERE user_id = %s ORDER BY id", (user.id,))]

    def revoke_token(self, user: User, token_id: int) -> None:
        with self._c() as c:
            if c.execute("UPDATE pgv_meta.tokens SET revoked = true WHERE id = %s AND user_id = %s",
                         (token_id, user.id)).rowcount != 1:
                raise RepositoryError("no such token")

    def user_for_token(self, secret: str) -> User | None:
        with self._c() as c:
            row = c.execute("""
                UPDATE pgv_meta.tokens t SET last_used_at = now()
                FROM pgv_meta.users u
                WHERE t.secret_hash = %s AND u.id = t.user_id AND NOT t.revoked AND NOT u.disabled
                  AND (t.expires_at IS NULL OR t.expires_at > now())
                RETURNING u.id, u.username, u.is_admin""", (secret_hash(secret),)).fetchone()
        return User(*row) if row else None

    # -- sessions -----------------------------------------------------------------------------
    def create_session(self, user: User, hours: int) -> tuple[str, str]:
        secret, csrf = new_secret("pgvs_"), secrets.token_urlsafe(32)
        with self._c() as c:
            c.execute("DELETE FROM pgv_meta.sessions WHERE expires_at < now()")
            c.execute("INSERT INTO pgv_meta.sessions (secret_hash, user_id, csrf, expires_at) VALUES (%s, %s, %s, %s)",
                      (secret_hash(secret), user.id, csrf, datetime.now(timezone.utc) + timedelta(hours=hours)))
        return secret, csrf

    def session(self, secret: str) -> tuple[User, str] | None:
        with self._c() as c:
            row = c.execute("""
                SELECT u.id, u.username, u.is_admin, s.csrf FROM pgv_meta.sessions s
                JOIN pgv_meta.users u ON u.id = s.user_id
                WHERE s.secret_hash = %s AND s.expires_at > now() AND NOT u.disabled""",
                            (secret_hash(secret),)).fetchone()
        return (User(*row[:3]), row[3]) if row else None

    def end_session(self, secret: str) -> None:
        with self._c() as c:
            c.execute("DELETE FROM pgv_meta.sessions WHERE secret_hash = %s", (secret_hash(secret),))

    # -- permissions ----------------------------------------------------------------------------
    def grant(self, username: str, repository: str, role: str, view_data: bool) -> None:
        if role not in ROLES:
            raise RepositoryError(f"role must be one of {', '.join(ROLES)}")
        user = self.user_named(username)
        if user is None:
            raise RepositoryError(f"no user {username!r}")
        repo = self.meta.get_repository(repository)
        with self._c() as c:
            c.execute("INSERT INTO pgv_meta.permissions (user_id, repository_id, role, view_data) "
                      "VALUES (%s, %s, %s, %s) ON CONFLICT (user_id, repository_id) DO UPDATE "
                      "SET role = excluded.role, view_data = excluded.view_data", (user.id, repo.id, role, view_data))

    def revoke(self, username: str, repository: str) -> None:
        user = self.user_named(username)
        repo = self.meta.get_repository(repository)
        with self._c() as c:
            if user is None or c.execute("DELETE FROM pgv_meta.permissions WHERE user_id = %s AND repository_id = %s",
                                         (user.id, repo.id)).rowcount != 1:
                raise RepositoryError(f"{username!r} has no permission on {repository!r}")

    def grant_for(self, user: User, repository: str) -> Grant | None:
        """The user's access to a repository; a server admin has full access everywhere."""
        if user.is_admin:
            return Grant(repository, "admin", True)
        with self._c() as c:
            row = c.execute("""
                SELECT p.role, p.view_data FROM pgv_meta.permissions p
                JOIN pgv_meta.repositories r ON r.id = p.repository_id
                WHERE p.user_id = %s AND r.name = %s""", (user.id, repository)).fetchone()
        return Grant(repository, row[0], row[1]) if row else None

    def grants(self, user: User) -> list[Grant]:
        with self._c() as c:
            if user.is_admin:
                return [Grant(n, "admin", True) for (n,) in c.execute(
                    "SELECT name FROM pgv_meta.repositories ORDER BY name")]
            return [Grant(n, r, v) for n, r, v in c.execute("""
                SELECT r.name, p.role, p.view_data FROM pgv_meta.permissions p
                JOIN pgv_meta.repositories r ON r.id = p.repository_id WHERE p.user_id = %s ORDER BY r.name""",
                (user.id,))]

    def permissions_of(self, repository: str) -> list[dict]:
        repo = self.meta.get_repository(repository)
        with self._c() as c:
            return [{"username": u, "role": r, "view_data": v} for u, r, v in c.execute("""
                SELECT u.username, p.role, p.view_data FROM pgv_meta.permissions p
                JOIN pgv_meta.users u ON u.id = p.user_id WHERE p.repository_id = %s ORDER BY u.username""",
                (repo.id,))]

    # -- audit ----------------------------------------------------------------------------------
    def audit(self, action: str, outcome: str, *, user: User | None = None, username: str | None = None,
              target: str | None = None, remote_addr: str | None = None) -> None:
        with self._c() as c:
            c.execute("INSERT INTO pgv_meta.audit (user_id, username, action, target, outcome, remote_addr) "
                      "VALUES (%s, %s, %s, %s, %s, %s)",
                      (user.id if user else None, user.username if user else username, action, target, outcome,
                       remote_addr))

    def audit_entries(self, limit: int = 200) -> list[dict]:
        with self._c() as c:
            return [{"at": a.isoformat(), "username": u, "action": ac, "target": t, "outcome": o, "remote_addr": r}
                    for a, u, ac, t, o, r in c.execute(
                        "SELECT at, username, action, target, outcome, remote_addr FROM pgv_meta.audit "
                        "ORDER BY id DESC LIMIT %s", (limit,))]

    # -- server settings ------------------------------------------------------------------------
    def setting(self, name: str) -> str | None:
        with self._c() as c:
            row = c.execute("SELECT value FROM pgv_meta.server_settings WHERE name = %s", (name,)).fetchone()
        return row[0] if row else None

    def set_setting(self, name: str, value: str) -> None:
        with self._c() as c:
            c.execute("INSERT INTO pgv_meta.server_settings (name, value) VALUES (%s, %s) "
                      "ON CONFLICT (name) DO UPDATE SET value = excluded.value", (name, value))
