"""The CI check (Phase 5f, decision 67): exactly the command the GitHub Action runs, against a real
pgv server (in-process) with real PostgreSQL."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pgv.cli.main import EXIT_CONFLICTS, app
from pgv.core import remote as rm
from tests.integration.server_world import developer, make_server
from tests.integration.test_snapshot_restore import run

URL = "http://testserver/api/v1/repos/shop"
ACTION = Path(__file__).resolve().parents[2] / "integrations" / "github-action" / "action.yml"
SCHEMA = """
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, city text);
INSERT INTO staff (name) SELECT 's' || i FROM generate_series(1, 100) i;
"""


@pytest.fixture
def world(create_database, tmp_path, monkeypatch):
    w = make_server(create_database, tmp_path, monkeypatch, scratch=True, users=[
        ("alice", {"shop": ("write", True)}), ("ci", {"shop": ("read", False)})])
    w.as_user("alice")
    repo, ws, source = developer(create_database, tmp_path, "dev", SCHEMA, URL)
    rm.push(repo, "origin", "main")
    for branch, sql in (("clean", "UPDATE staff SET city = 'A' WHERE id = 1"),
                        ("clash", "UPDATE staff SET city = 'B' WHERE id = 2")):
        repo.meta.create_branch(repo.id, branch, repo.head("main"))
        run(source, sql)
        repo.commit(source, branch, "dev", branch=branch)
        rm.push(repo, "origin", branch)
        run(source, "UPDATE staff SET city = NULL WHERE id IN (1, 2)")
    run(source, "UPDATE staff SET city = 'C' WHERE id = 2")                  # main clashes with "clash"
    repo.commit(source, "main moves", "dev", branch="main")
    rm.push(repo, "origin", "main")
    w.as_user("ci")                                                          # the action's token: read only
    return w


def action_command(source: str, summary: Path) -> list[str]:
    """The arguments of the action's `pgv ci-check` step, filled in as GitHub would."""
    text = ACTION.read_text(encoding="utf-8")
    assert 'pgv ci-check "${{ inputs.repository-url }}"' in text and '--summary "$GITHUB_STEP_SUMMARY"' in text
    return ["ci-check", URL, "--source", source, "--target", "main", "--summary", str(summary)]


def test_a_clean_branch_passes_and_a_clashing_one_fails(world, tmp_path):
    runner = CliRunner()
    summary = tmp_path / "summary.md"
    ok = runner.invoke(app, action_command("clean", summary))
    assert ok.exit_code == 0, ok.output
    assert "merges cleanly" in summary.read_text() and "| public.staff | 0 | 1 | 0 |" in summary.read_text()
    bad = runner.invoke(app, action_command("clash", summary))
    assert bad.exit_code == EXIT_CONFLICTS, bad.output
    text = summary.read_text()
    assert "**1 conflict(s)**" in text and "modify/modify" in text
    assert "'B'" not in text and "'C'" not in text and " B " not in text   # the CI user has no view_data
    js = runner.invoke(app, ["--json", *action_command("clash", tmp_path / "s2.md")])
    doc = json.loads(js.stdout)
    assert js.exit_code == EXIT_CONFLICTS and doc["kind"] == "conflicts"
    assert all("detail" not in c for c in doc["conflicts"])               # details can hold keys: view_data only


def test_the_check_publishes_nothing(world, tmp_path):
    meta = world.app.state.pgv.meta
    shop = meta.get_repository("shop")
    before = (meta.branches(shop.id), meta.commit_ids(shop.id))
    CliRunner().invoke(app, action_command("clean", tmp_path / "s.md"))
    assert (meta.branches(shop.id), meta.commit_ids(shop.id)) == before
