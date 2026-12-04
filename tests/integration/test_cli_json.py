"""`pgv --json` and the exit codes (Phase 5f, decision 67): every document parses, has the documented keys
(docs/CLI_JSON.md), and stdout holds nothing else."""
from __future__ import annotations

import json

import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.cli import config as cfgmod
from tests.conftest import ADMIN_DSN
from tests.integration.test_cli import env, pgv, run_sql  # noqa: F401  (fixture)

STATUS = {"branch", "database", "base", "head", "behind", "clean", "schema_changed", "tables_added",
          "tables_removed", "tables", "sequences_changed", "warnings"}
COMMIT = {"commit", "parent", "branch", "tables", "objects_written", "bytes_written", "warnings"}
LOG = {"id", "parents", "author", "time", "message", "pg_major"}
VERIFY = {"commit", "ok", "problems", "chunks_checked", "rows_checked"}
DIFF = {"old", "new", "schema", "tables", "tables_added", "tables_removed", "sequences", "view_data"}
MERGE = {"kind", "published", "commit", "base", "conflicts", "remaps", "worktree_updated", "note"}
PUSH = {"branch", "remote", "commit", "commits", "objects", "bytes", "skipped_chunks", "notes"}


def j(tmp_path, env, *args, code=0):
    r = pgv(tmp_path, env, "--json", *args)
    assert r.exit_code == code, r.output
    return json.loads(r.stdout)                          # ONE document: anything else on stdout fails here


def test_every_json_document_and_exit_code(tmp_path, env, create_database, databases):
    assert pgv(tmp_path, env, "init", "--name", "js").exit_code == 0
    c = j(tmp_path, env, "commit", "-m", "first", "--author", "a")
    assert set(c) == COMMIT and c["tables"]["public.staff"]["rows"] == 500
    s = j(tmp_path, env, "status")
    assert set(s) == STATUS and s["clean"] and s["base"] == c["commit"]
    run_sql(env[cfgmod.ENV_SOURCE], "UPDATE staff SET name = 'x' WHERE id = 1")
    s = j(tmp_path, env, "status")
    assert not s["clean"] and s["tables"]["public.staff"] == {"inserted": 0, "updated": 1, "deleted": 0}
    d = j(tmp_path, env, "diff")
    assert set(d) == DIFF and d["tables"]["public.staff"]["changed"][0]["values"]["name"]["new"] == "x"
    c2 = j(tmp_path, env, "commit", "-m", "second", "--author", "a")
    log = j(tmp_path, env, "log")
    assert [x["id"] for x in log] == [c2["commit"], c["commit"]] and set(log[0]) == LOG
    v = j(tmp_path, env, "verify")
    assert set(v) == VERIFY and v["ok"]
    err = j(tmp_path, env, "log", "no-such-branch", code=1)                      # errors are JSON too
    assert set(err) == {"error", "error_type", "exit_code"} and err["exit_code"] == 1

    # merge conflicts: exit 3, the records --resolutions needs
    assert pgv(tmp_path, env, "checkout", "-b", "feature").exit_code == 0
    from pgv.core.metadata import MetadataStore
    from pgv.core.repository import Repository
    from pgv.storage.local import LocalObjectStore
    repo = Repository.open(MetadataStore(env[cfgmod.ENV_META]), LocalObjectStore(tmp_path / ".pgv" / "store"), "js")
    feature_db = make_conninfo(env[cfgmod.ENV_SOURCE], dbname=repo.meta.worktrees(repo.id)["feature"].database)
    databases.created.append(conninfo_to_dict(feature_db)["dbname"])
    run_sql(feature_db, "UPDATE staff SET name = 'theirs' WHERE id = 2")
    assert pgv(tmp_path, env, "commit", "-m", "f", "--author", "a").exit_code == 0
    assert pgv(tmp_path, env, "checkout", "main").exit_code == 0
    run_sql(env[cfgmod.ENV_SOURCE], "UPDATE staff SET name = 'ours' WHERE id = 2")
    assert pgv(tmp_path, env, "commit", "-m", "m", "--author", "a").exit_code == 0
    dry = j(tmp_path, env, "merge", "feature", "--dry-run", code=3)
    assert set(dry) == MERGE and dry["kind"] == "dry run" and not dry["published"]
    stopped = j(tmp_path, env, "merge", "feature", code=3)
    [conflict] = stopped["conflicts"]
    assert stopped["kind"] == "conflicts" and conflict["kind"] == "modify/modify" and conflict["record"]

    # ... and resolving that record through the file gives a merge (exit 0)
    res = tmp_path / "res.json"
    res.write_text(json.dumps({"resolutions": [{"table": conflict["table"], "record": conflict["record"],
                                                 "choice": "theirs"}]}))
    merged = j(tmp_path, env, "merge", "feature", "--resolutions", str(res))
    assert merged["kind"] == "merge" and merged["published"] and merged["worktree_updated"]

    # push: a folder remote
    pw = conninfo_to_dict(ADMIN_DSN).get("password") or ""
    remote_meta = conninfo_to_dict(create_database("pgv_js_remote"))
    remote_meta.pop("password", None)
    env2 = {**env, "PGPASSWORD": pw}
    assert pgv(tmp_path, env2, "remote", "add", "origin", str(tmp_path / "remote"), "--remote-meta",
               make_conninfo(**remote_meta), "--remote-repo", "js").exit_code == 0
    p = j(tmp_path, env2, "push")
    assert set(p) == PUSH and p["commits"] >= 1 and p["commit"] == merged["commit"]
    f = j(tmp_path, env2, "fetch")
    assert f["refs"] == {"origin/main": merged["commit"]}


def test_damaged_data_exits_2(tmp_path, env):
    assert pgv(tmp_path, env, "init", "--name", "dmg").exit_code == 0
    c = j(tmp_path, env, "commit", "-m", "first", "--author", "a")
    from pgv.core.restorer import load_commit
    from pgv.storage.local import LocalObjectStore
    store = LocalObjectStore(tmp_path / ".pgv" / "store")
    chunk = load_commit(store, c["commit"]).manifest.tables["public.staff"].chunks[0].hash
    path = store.path_for(chunk)
    path.write_bytes(path.read_bytes()[:-3] + b"xyz")
    v = j(tmp_path, env, "verify", code=2)
    assert not v["ok"] and v["problems"]


@pytest.fixture(autouse=True)
def _no_progress_noise(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")


def test_a_refusal_lists_every_problem_in_json_and_groups_them_in_text(tmp_path, env):
    run_sql(env[cfgmod.ENV_SOURCE], "".join(f"CREATE UNLOGGED TABLE u{i} (id int PRIMARY KEY);" for i in range(6)))
    err = j(tmp_path, env, "init", "--name", "refused", code=1)
    assert err["error_type"] == "UnsupportedSchemaError" and len(err["problems"]) == 12
    assert err["problems"][0] == "index u0_pkey: UNLOGGED indexes are not supported"
    assert "6 x UNLOGGED tables are not supported: table u0, table u1, table u2 ... (3 more)" in err["error"]
    text = pgv(tmp_path, env, "init", "--name", "refused")
    assert text.exit_code == 1 and "table u5" not in text.output and "(12 problem(s), 2 distinct)" in text.output
