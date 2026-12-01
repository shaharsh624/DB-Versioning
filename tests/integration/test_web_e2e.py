"""The web UI end to end (Phase 5c): a REAL pgv server (uvicorn, real PostgreSQL, the built UI) and
a real browser (Playwright, Chromium) driven by web/e2e/*.spec.ts.  Skipped, with the reason, when the
UI is not built or Chromium is not installed (`cd web; npm run build; npx playwright install chromium`)."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from pgv.core import remote as rm
from pgv.storage import http as pgv_http
from tests.integration.server_world import PW, developer, make_server
from tests.integration.test_snapshot_restore import run

WEB = Path(__file__).resolve().parents[2] / "web"
SECRET = "salary=123456-e2e"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def live(create_database, tmp_path, monkeypatch):
    if not (WEB / "dist" / "index.html").is_file():
        pytest.skip("the web UI is not built (cd web; npm run build)")
    if shutil.which("npx") is None:
        pytest.skip("Node.js is not installed")
    w = make_server(create_database, tmp_path, monkeypatch, scratch=True, users=[
        ("alice", {"shop": ("write", True)}), ("dana", {"shop": ("read", False)}), ("erin", {"shop": ("read", True)})])
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(w.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}"
    monkeypatch.setattr(pgv_http, "CLIENT_FACTORY", None)              # real HTTP from here on
    w.as_user("alice")
    repo, ws, source = developer(create_database, tmp_path, "dev", "CREATE TABLE person (id int PRIMARY KEY, note text);"
                                 "INSERT INTO person SELECT i, 'n' || i FROM generate_series(1, 50) i",
                                 f"{url}/api/v1/repos/shop")
    rm.push(repo, "origin", "main")
    repo.meta.create_branch(repo.id, "feature", repo.head("main"))
    run(source, "UPDATE person SET note = 'from feature' WHERE id = 20")
    repo.commit(source, "feature work", "dev", branch="feature")
    rm.push(repo, "origin", "feature")
    run(source, "UPDATE person SET note = 'n20' WHERE id = 20")
    repo.meta.create_branch(repo.id, "clash", repo.head("main"))
    run(source, "UPDATE person SET note = 'clash-theirs' WHERE id = 30")
    repo.commit(source, "clash work", "dev", branch="clash")
    rm.push(repo, "origin", "clash")
    run(source, "UPDATE person SET note = 'clash-ours' WHERE id = 30")
    run(source, f"UPDATE person SET note = '{SECRET}' WHERE id = 7")
    ws.commit("main", "change the secret", "dev")
    rm.push(repo, "origin", "main")
    yield url
    server.should_exit = True
    thread.join(timeout=10)


def test_the_web_ui_in_a_real_browser(live):
    env = {**os.environ, "PGV_E2E_URL": live, "PGV_E2E_PASSWORD": PW, "PGV_E2E_SECRET": SECRET}
    r = subprocess.run("npx playwright test", cwd=WEB, env=env, capture_output=True, text=True, shell=True,
                       timeout=600)
    if "Executable doesn't exist" in r.stdout + r.stderr:
        pytest.skip("Playwright's Chromium is not installed (cd web; npx playwright install chromium)")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
