"""`pgv gc` and `pgv doctor` on the command line (Phase 4a)."""
from __future__ import annotations

from typer.testing import CliRunner

from pgv.cli import config as cfgmod
from pgv.cli.main import EXIT_DAMAGED, EXIT_REFUSED, app
from pgv.postgres.connection import connect

runner = CliRunner()


def test_gc_and_doctor_commands(tmp_path, create_database):
    source = create_database("pgv_clig")
    with connect(source) as c:
        c.execute("CREATE TABLE t (id serial PRIMARY KEY, v text); INSERT INTO t (v) SELECT 'v' FROM generate_series(1, 300)")
        c.commit()
    env = {cfgmod.ENV_SERVER: source, cfgmod.ENV_META: create_database("pgv_clig_meta")}

    def pgv(*args):
        return runner.invoke(app, ["-C", str(tmp_path), *args], env=env)

    pgv("init", "--name", "g")
    pgv("commit", "-m", "one", "-q")
    with connect(source) as c:
        c.execute("UPDATE t SET v = 'two' WHERE id = 1")
        c.commit()
    pgv("commit", "-m", "two", "-q")

    r = pgv("doctor")
    assert r.exit_code == 0 and "no problems found" in r.output
    r = pgv("gc")
    assert r.exit_code == 0 and "reachable: 2 commits" in r.output and "nothing deleted" in r.output
    r = pgv("gc", "--apply", "--grace-hours", "0")
    assert r.exit_code == 0 and "deleted 0 objects" in r.output                   # nothing unreachable yet

    store = tmp_path / ".pgv" / "store" / "objects"
    chunk = next(p for p in store.glob("*/*") if p.stat().st_size > 200)
    raw = bytearray(chunk.read_bytes())
    raw[len(raw) // 2] ^= 1
    chunk.write_bytes(bytes(raw))
    r = pgv("doctor")
    assert r.exit_code == EXIT_DAMAGED and "damaged object" in r.output
    r = pgv("doctor", "--quick")                                                   # objects not verified
    assert r.exit_code in (0, EXIT_REFUSED) and "damaged object" not in r.output
