"""`pgv merge` on the command line: conflicts, dry run, prefer (Phase 3 step E)."""
from __future__ import annotations

from psycopg.conninfo import make_conninfo
from typer.testing import CliRunner

from pgv.cli import config as cfgmod
from pgv.cli.main import EXIT_CONFLICTS, EXIT_REFUSED, app
from pgv.core.worktrees import database_name_for
from pgv.postgres.connection import connect

runner = CliRunner()


def test_merge_conflicts_dry_run_and_prefer_on_the_command_line(tmp_path, create_database, databases):
    source = create_database("pgv_clim")
    with connect(source) as c:
        c.execute("CREATE TABLE t (id serial PRIMARY KEY, v text); INSERT INTO t (v) VALUES ('a'), ('b')")
        c.commit()
    databases.created.append(database_name_for("cm", "f"))
    env = {cfgmod.ENV_SERVER: source, cfgmod.ENV_META: create_database("pgv_clim_meta")}

    def pgv(*args):
        return runner.invoke(app, ["-C", str(tmp_path), *args], env=env)

    assert pgv("init", "--name", "cm").exit_code == 0
    pgv("commit", "-m", "base")
    pgv("checkout", "-b", "f")
    with connect(make_conninfo(source, dbname=database_name_for("cm", "f"))) as c:
        c.execute("UPDATE t SET v = 'theirs' WHERE id = 1")
        c.commit()
    pgv("commit", "-m", "f")
    pgv("checkout", "main")
    with connect(source) as c:
        c.execute("UPDATE t SET v = 'ours' WHERE id = 1")
        c.commit()
    pgv("commit", "-m", "m")

    r = pgv("merge", "f")
    assert r.exit_code == EXIT_CONFLICTS                       # 3: conflicts (5f, docs/CLI_JSON.md)
    assert "1 conflict(s), nothing was published" in r.output and "modify/modify: public.t" in r.output
    assert "--prefer" in r.output
    r = pgv("merge", "f", "--dry-run")
    assert r.exit_code == EXIT_CONFLICTS and "dry run: 1 conflict(s)" in r.output
    r = pgv("merge", "f", "--prefer", "sideways")
    assert r.exit_code == EXIT_REFUSED and "--prefer must be" in r.output
    r = pgv("merge", "f", "--prefer", "theirs", "-m", "take theirs")
    assert r.exit_code == 0 and r.output.startswith("merge:") and "working database updated" in r.output
    with connect(source) as c:
        assert c.execute("SELECT v FROM t WHERE id = 1").fetchone() == ("theirs",)
    assert "take theirs" in pgv("log").output and "Merge:" in pgv("log").output
    assert "already up to date" in pgv("merge", "f").output
