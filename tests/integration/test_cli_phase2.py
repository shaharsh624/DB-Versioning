"""Phase 2 CLI: diff, show, branch, checkout, worktree (step C)."""
from __future__ import annotations

import pytest
from psycopg.conninfo import make_conninfo
from typer.testing import CliRunner

from pgv.cli import config as cfgmod
from pgv.cli.main import EXIT_REFUSED, app
from pgv.core.worktrees import database_name_for
from pgv.postgres.connection import connect

runner = CliRunner()


@pytest.fixture
def env(create_database, databases) -> dict[str, str]:
    source = create_database("pgv_cli2_src")
    with connect(source) as c:
        c.execute("CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL);"
                  "INSERT INTO staff (name) SELECT 'person ' || i FROM generate_series(1, 200) i;")
        c.commit()
    for b in ("feature", "other"):                     # databases pgv will create: dropped after the test
        databases.created.append(database_name_for("demo", b))
    return {cfgmod.ENV_SERVER: source, cfgmod.ENV_META: create_database("pgv_cli2_meta")}


def pgv(tmp_path, env, *args: str):
    return runner.invoke(app, ["-C", str(tmp_path), *args], env=env)


def sql(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


def db(env, branch: str) -> str:
    return make_conninfo(env[cfgmod.ENV_SERVER], dbname=database_name_for("demo", branch))


def test_branch_checkout_diff_show_workflow(tmp_path, env):
    assert pgv(tmp_path, env, "init", "--name", "demo").exit_code == 0
    assert pgv(tmp_path, env, "commit", "-m", "base").exit_code == 0

    r = pgv(tmp_path, env, "checkout", "-b", "feature")
    assert r.exit_code == 0, r.output
    assert "switched to branch feature: database demo_feature (new database" in r.output
    assert 'worktree = "feature"' in (tmp_path / ".pgv" / "config.toml").read_text(encoding="utf-8")

    sql(db(env, "feature"), "UPDATE staff SET name = 'Renamed' WHERE id = 3; INSERT INTO staff (name) VALUES ('new')")
    r = pgv(tmp_path, env, "diff")
    assert r.exit_code == 0, r.output
    assert "table public.staff: +1 ~1 -0" in r.output
    assert "~ key 3: name 'person 3' -> 'Renamed'" in r.output and "+ key 201: id='201', name='new'" in r.output
    assert pgv(tmp_path, env, "status").output.startswith("on branch feature (database demo_feature)")

    assert pgv(tmp_path, env, "commit", "-m", "feature work").exit_code == 0
    r = pgv(tmp_path, env, "checkout", "main")
    assert r.exit_code == 0 and "switched to branch main" in r.output and "new database" not in r.output
    with connect(env[cfgmod.ENV_SERVER]) as c:                     # main's database never saw the change
        assert c.execute("SELECT name FROM staff WHERE id = 3").fetchone()[0] == "person 3"

    r = pgv(tmp_path, env, "diff", "main", "feature")
    assert "~ key 3" in r.output and "+ key 201" in r.output
    r = pgv(tmp_path, env, "diff", "main", "feature", "--stat")
    assert "+1 ~1 -0" in r.output and "~ key 3" not in r.output
    r = pgv(tmp_path, env, "diff", "main", "feature", "--schema-only")
    assert "no differences" in r.output

    r = pgv(tmp_path, env, "show", "feature")
    assert "feature work" in r.output and "~ key 3" in r.output
    assert "first commit" in pgv(tmp_path, env, "show", "main").output

    r = pgv(tmp_path, env, "branch")
    assert "* main" in r.output and "feature" in r.output and "database demo_feature" in r.output
    r = pgv(tmp_path, env, "worktree", "list")
    assert "your database" in r.output and "created by pgv" in r.output
    assert "feature work" in pgv(tmp_path, env, "log", "feature").output


def test_uncommitted_work_is_kept_and_protected(tmp_path, env):
    pgv(tmp_path, env, "init", "--name", "demo")
    pgv(tmp_path, env, "commit", "-m", "base")
    pgv(tmp_path, env, "checkout", "-b", "feature")
    sql(db(env, "feature"), "DELETE FROM staff WHERE id = 1")             # uncommitted
    r = pgv(tmp_path, env, "checkout", "main")
    assert r.exit_code == 0 and "uncommitted changes" in r.output
    r = pgv(tmp_path, env, "worktree", "remove", "feature")
    assert r.exit_code == EXIT_REFUSED and "uncommitted changes" in r.output
    r = pgv(tmp_path, env, "branch", "-d", "feature")
    assert r.exit_code == EXIT_REFUSED and "still has a working database" in r.output
    r = pgv(tmp_path, env, "checkout", "feature")                         # come back: the change is still there
    assert r.exit_code == 0
    assert "-1 rows" in pgv(tmp_path, env, "status").output
    r = pgv(tmp_path, env, "worktree", "remove", "feature", "--force")
    assert r.exit_code == EXIT_REFUSED and "current working database" in r.output


def test_refusals(tmp_path, env):
    pgv(tmp_path, env, "init", "--name", "demo")
    r = pgv(tmp_path, env, "checkout", "-b", "early")
    assert r.exit_code == EXIT_REFUSED                                  # nothing committed to branch from
    pgv(tmp_path, env, "commit", "-m", "base")
    r = pgv(tmp_path, env, "branch", "bad name")
    assert r.exit_code == EXIT_REFUSED and "invalid branch name" in r.output
    assert pgv(tmp_path, env, "branch", "other").exit_code == 0
    r = pgv(tmp_path, env, "branch", "other")
    assert r.exit_code == EXIT_REFUSED and "already exists" in r.output
    r = pgv(tmp_path, env, "checkout", "nope")
    assert r.exit_code == EXIT_REFUSED and "does not exist" in r.output
    sql(env[cfgmod.ENV_SERVER], "UPDATE staff SET name = 'x' WHERE id <= 30")
    r = pgv(tmp_path, env, "diff", "--max-rows", "5")
    assert r.exit_code == EXIT_REFUSED and "limit" in r.output
    assert "~30" in pgv(tmp_path, env, "diff", "--max-rows", "5", "--stat").output


def test_phase1_folder_is_upgraded_on_first_use(tmp_path, env):
    """A Phase 1 config (no worktree key) and a repository without worktrees."""
    pgv(tmp_path, env, "init", "--name", "demo")
    from pgv.core.metadata import MetadataStore
    meta = MetadataStore(env[cfgmod.ENV_META])
    repo_id = meta.get_repository("demo").id
    meta.remove_worktree(repo_id, "main")                 # what a Phase 1 repository looks like
    cfg_path = tmp_path / ".pgv" / "config.toml"
    cfg_path.write_text(cfg_path.read_text(encoding="utf-8").replace('worktree = "main"\n', ""), encoding="utf-8")
    r = pgv(tmp_path, env, "commit", "-m", "first after upgrade")
    assert r.exit_code == 0, r.output
    assert "registered" in r.output and "working database of branch main" in r.output
    assert "main" in meta.worktrees(repo_id)
