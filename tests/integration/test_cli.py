"""The `pgv` command line and the read-only status check, against real PostgreSQL."""
from __future__ import annotations

import zlib

import pytest
from psycopg.conninfo import conninfo_to_dict
from typer.testing import CliRunner

from pgv.cli import config as cfgmod
from pgv.cli.main import EXIT_DAMAGED, EXIT_REFUSED, app
from pgv.core.metadata import MetadataStore
from pgv.postgres.connection import connect
from tests.conftest import ADMIN_DSN

runner = CliRunner()


@pytest.fixture
def env(create_database) -> dict[str, str]:
    source = create_database("pgv_cli_src")
    with connect(source) as c:
        c.execute("CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL);"
                  "INSERT INTO staff (name) SELECT 'person ' || i FROM generate_series(1, 500) i;")
        c.commit()
    return {cfgmod.ENV_SOURCE: source, cfgmod.ENV_META: create_database("pgv_cli_meta")}


def pgv(tmp_path, env, *args: str):
    return runner.invoke(app, ["-C", str(tmp_path), *args], env=env)


def run_sql(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


def object_files(tmp_path) -> int:
    return sum(1 for p in (tmp_path / ".pgv" / "store" / "objects").glob("*/*") if not p.name.startswith("."))


def test_full_workflow(tmp_path, env, create_database):
    r = pgv(tmp_path, env, "init", "--name", "demo")
    assert r.exit_code == 0, r.output
    assert "initialised repository 'demo'" in r.output

    r = pgv(tmp_path, env, "status")
    assert r.exit_code == 0 and "base none" in r.output and "new table public.staff" in r.output

    r = pgv(tmp_path, env, "commit", "-m", "first", "--author", "ann")
    assert r.exit_code == 0, r.output
    assert "public.staff: 500 rows (+500 ~0 -0)" in r.output

    r = pgv(tmp_path, env, "status")
    assert "nothing to commit" in r.output

    run_sql(env[cfgmod.ENV_SOURCE], "UPDATE staff SET name = 'x' WHERE id IN (1, 2); DELETE FROM staff WHERE id = 3;"
                                    "INSERT INTO staff (name) VALUES ('new')")
    r = pgv(tmp_path, env, "status")
    assert "public.staff: +1 ~2 -1 rows" in r.output and "sequences changed: public.staff_id_seq" in r.output

    r = pgv(tmp_path, env, "commit", "-m", "second\n\nwith a body", "--author", "bo")
    assert r.exit_code == 0 and "(+1 ~2 -1)" in r.output

    r = pgv(tmp_path, env, "log")
    assert r.exit_code == 0
    assert r.output.index("second") < r.output.index("first")          # newest first
    assert "Author: bo" in r.output and "    with a body" in r.output and "PostgreSQL" in r.output

    target = create_database("pgv_cli_target")
    r = pgv(tmp_path, env, "restore", "main", "--target", target)
    assert r.exit_code == 0, r.output
    assert "1 tables, 500 rows, verified" in r.output               # 500 - 1 deleted + 1 inserted
    with connect(target) as c:
        assert c.execute("SELECT count(*), max(id) FROM staff").fetchone() == (500, 501)

    r = pgv(tmp_path, env, "verify")
    assert r.exit_code == 0 and r.output.startswith("ok:")


def test_status_writes_nothing(tmp_path, env):
    pgv(tmp_path, env, "init", "--name", "demo")
    pgv(tmp_path, env, "commit", "-m", "first")
    before = object_files(tmp_path)
    run_sql(env[cfgmod.ENV_SOURCE], "UPDATE staff SET name = 'changed' WHERE id = 10")
    assert "~1" in pgv(tmp_path, env, "status").output
    assert object_files(tmp_path) == before


def test_refusals_exit_with_code_1(tmp_path, env, create_database):
    bad = create_database("pgv_cli_bad")
    run_sql(bad, "CREATE TABLE nokey (a int); CREATE TYPE pair AS (a int, b point)")
    r = pgv(tmp_path, {**env, cfgmod.ENV_SOURCE: bad}, "init", "--name", "bad")
    assert r.exit_code == EXIT_REFUSED and "has no primary key" in r.output and "composite" in r.output
    assert not (tmp_path / ".pgv" / "config.toml").exists()
    assert MetadataStore(env[cfgmod.ENV_META]).repository_names() == []

    assert pgv(tmp_path, env, "init", "--name", "demo").exit_code == 0
    r = pgv(tmp_path, env, "init", "--name", "again")
    assert r.exit_code == EXIT_REFUSED and "already holds" in r.output

    pgv(tmp_path, env, "commit", "-m", "first")
    r = pgv(tmp_path, env, "commit", "-m", "again")
    assert r.exit_code == EXIT_REFUSED and "nothing to commit" in r.output

    busy = create_database("pgv_cli_busy")
    run_sql(busy, "CREATE TABLE keep (a int)")
    r = pgv(tmp_path, env, "restore", "main", "--target", busy)
    assert r.exit_code == EXIT_REFUSED and "not empty" in r.output

    r = pgv(tmp_path, {cfgmod.ENV_META: env[cfgmod.ENV_META]}, "commit", "-m", "no source")
    assert r.exit_code == EXIT_REFUSED and cfgmod.ENV_SERVER in r.output

    r = pgv(tmp_path / "elsewhere", env, "log")
    assert r.exit_code == EXIT_REFUSED and "pgv init" in r.output


def test_damaged_objects_exit_with_code_2(tmp_path, env, create_database):
    pgv(tmp_path, env, "init", "--name", "demo")
    pgv(tmp_path, env, "commit", "-m", "first")
    victim = next(p for p in (tmp_path / ".pgv" / "store" / "objects").glob("*/*")
                  if zlib.decompress(p.read_bytes()).startswith(b"chunk\n"))
    raw = bytearray(victim.read_bytes())
    raw[len(raw) // 2] ^= 1
    victim.write_bytes(bytes(raw))
    r = pgv(tmp_path, env, "verify")
    assert r.exit_code == EXIT_DAMAGED and "problem" in r.output
    r = pgv(tmp_path, env, "restore", "main", "--target", create_database("pgv_cli_t2"))
    assert r.exit_code == EXIT_DAMAGED


def test_passwords_are_never_written_or_printed(tmp_path, env, create_database):
    password = conninfo_to_dict(ADMIN_DSN).get("password")
    assert password, "the test server DSN is expected to carry a password"
    r = pgv(tmp_path, env, "init", "--name", "demo")
    config_text = (tmp_path / ".pgv" / "config.toml").read_text(encoding="utf-8")
    assert "password=" not in config_text and "dsn" not in config_text      # neither DSN was saved
    assert "was not saved" in r.output and f"password={password}" not in r.output and "***" in r.output
    out = pgv(tmp_path, env, "commit", "-m", "x").output
    out += pgv(tmp_path, env, "restore", "main", "--target", create_database("pgv_cli_t3")).output
    assert f":{password}@" not in out and f"password={password}" not in out


def test_password_free_dsns_are_remembered(tmp_path):
    cfg = cfgmod.Config(tmp_path, "demo", "public", "objects", "host=db dbname=app user=me", None)
    cfgmod.save(cfg)
    assert cfgmod.load(tmp_path).server_dsn == "host=db dbname=app user=me"
    with pytest.raises(cfgmod.ConfigError, match="password"):
        cfgmod.save(cfgmod.Config(tmp_path, "demo", "public", "objects", "host=db password=s3cret", None))
    assert "s3cret" not in (tmp_path / ".pgv" / "config.toml").read_text(encoding="utf-8")


def test_odd_names_survive_the_config_file(tmp_path):
    cfgmod.save(cfgmod.Config(tmp_path, 'my "repo" \\ é', "App Schema", "C:\\data\\objects"))
    back = cfgmod.load(tmp_path)
    assert (back.name, back.schema, back.store) == ('my "repo" \\ é', "App Schema", "C:\\data\\objects")


def test_track_enable_status_disable(tmp_path, env):
    assert pgv(tmp_path, env, "init", "--name", "trk").exit_code == 0
    assert pgv(tmp_path, env, "commit", "-m", "first", "--author", "a").exit_code == 0
    r = pgv(tmp_path, env, "track", "status")
    assert r.exit_code == 0 and "tracking is off" in r.output and "not installed" in r.output
    r = pgv(tmp_path, env, "track", "enable")
    assert r.exit_code == 0 and "enabled for main" in r.output and "pgv track disable" in r.output, r.output
    run_sql(env[cfgmod.ENV_SOURCE], "UPDATE staff SET id = 9000 WHERE id = 1")
    r = pgv(tmp_path, env, "track", "status")
    assert "tracking is on" in r.output and "1 logged change(s)" in r.output
    r = pgv(tmp_path, env, "commit", "-m", "key change", "--author", "a")
    assert r.exit_code == 0 and "(+0 ~1 -0)" in r.output, r.output        # one record, moved: not -1 +1
    r = pgv(tmp_path, env, "track", "disable")
    assert r.exit_code == 0 and "removed from main" in r.output
    assert "tracking is off" in pgv(tmp_path, env, "track", "status").output


def test_remote_push_partial_clone_fetch_and_merge(tmp_path, env, create_database, databases):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    def no_password(dsn):
        d = conninfo_to_dict(dsn)
        pw = d.pop("password", None)
        return make_conninfo(**d), pw
    remote_meta, pw = no_password(create_database("pgv_cli_remote"))
    env = {**env, "PGPASSWORD": pw or ""}
    a, b = tmp_path / "a", tmp_path / "b"
    assert pgv(a, env, "init", "--name", "alpha").exit_code == 0
    assert pgv(a, env, "commit", "-m", "first", "--author", "a").exit_code == 0
    r = pgv(a, env, "remote", "add", "origin", str(tmp_path / "remote"), "--remote-meta", remote_meta,
            "--remote-repo", "team")
    assert r.exit_code == 0, r.output
    r = pgv(a, env, "push")
    assert r.exit_code == 0 and "pushed main to origin: 1 commit(s)" in r.output, r.output
    env_b = {**env, cfgmod.ENV_META: create_database("pgv_cli_meta_b"), cfgmod.ENV_SERVER: ADMIN_DSN}
    r = pgv(b, env_b, "clone", str(tmp_path / "remote"), "--remote-meta", remote_meta, "--remote-repo", "team",
            "--name", "beta", "--partial")
    assert r.exit_code == 0 and "chunk(s) left on the remote" in r.output and "download on first use" in r.output, \
        r.output
    assert "lazy_remote" in (b / ".pgv" / "config.toml").read_text()
    assert "nothing to commit" in pgv(b, env_b, "status").output
    with connect(ADMIN_DSN) as c:
        beta_db = c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'beta_main%'").fetchone()[0]
    databases.created.append(beta_db)
    run_sql(make_conninfo(ADMIN_DSN, dbname=beta_db), "UPDATE staff SET name = 'from beta' WHERE id = 1")
    assert pgv(b, env_b, "commit", "-m", "beta", "--author", "b").exit_code == 0
    assert pgv(b, env_b, "push").exit_code == 0
    r = pgv(a, env, "fetch")
    assert r.exit_code == 0 and "origin/main" in r.output, r.output
    r = pgv(a, env, "merge", "origin/main")
    assert r.exit_code == 0, r.output
    with connect(env[cfgmod.ENV_SOURCE]) as c:
        assert c.execute("SELECT name FROM staff WHERE id = 1").fetchone() == ("from beta",)
    assert "origin/main" in pgv(a, env, "remote", "list").output
