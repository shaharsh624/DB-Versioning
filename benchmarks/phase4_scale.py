r"""Phase 4b: how long does every pgv command take, and how much memory does it use?

    .venv\Scripts\python.exe benchmarks/phase4_scale.py --rows 1000000
    .venv\Scripts\python.exe benchmarks/phase4_scale.py --rows 10000000

Every measured step runs in its OWN Python process, so "peak memory" is that
step's real peak (Windows: peak working set; elsewhere: max resident size),
not the whole run's.  Data is generated inside PostgreSQL (generate_series).

Database: customer (rows/10), product (rows/100) and orders (the rest), with
foreign keys, a unique email, a CHECK, two secondary indexes, and text,
numeric and timestamp columns.  Uses PGV_TEST_DSN's server (an ordinary role).

Before anything, free disk space is checked on the PostgreSQL server (several
databases exist at once: source, feature branch, merge scratch, restore
target) and on this machine (object store); the run REFUSES rather than fill
a disk.  Everything it creates is dropped at the end unless --keep.

Results: benchmarks/results/phase4_scale_<rows>.md and .json
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402
from psycopg import sql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict, make_conninfo  # noqa: E402

SERVER = os.environ.get("PGV_TEST_DSN", "")
WORK = ROOT / "benchmarks" / ".work"
RESULTS = ROOT / "benchmarks" / "results"
# Disk needed per million rows, measured roughly from the schema below (~200 MB per database copy):
SERVER_GB_PER_M = 1.5        # up to 4 database copies at once, plus WAL
LOCAL_GB_PER_M = 0.5         # object store: compressed chunks of a few commits

SCHEMA = """
CREATE TABLE customer (id serial PRIMARY KEY, name text NOT NULL, email text NOT NULL UNIQUE, city text,
                       created timestamptz NOT NULL);
CREATE TABLE product (id serial PRIMARY KEY, title text NOT NULL, price numeric(10,2) NOT NULL CHECK (price > 0));
CREATE TABLE orders (id bigserial PRIMARY KEY, customer_id int NOT NULL REFERENCES customer,
                     product_id int NOT NULL REFERENCES product, qty int NOT NULL, placed timestamptz NOT NULL,
                     note text);
CREATE INDEX orders_customer ON orders (customer_id);
CREATE INDEX orders_placed ON orders (placed);
"""


def fill(n: int) -> str:
    c, p = max(10, n // 10), max(10, n // 100)
    o = n - c - p
    return f"""
INSERT INTO customer (name, email, city, created)
  SELECT 'Customer ' || i, 'c' || i || '@example.test', (ARRAY['Pune','Oslo','Lima','Kyiv'])[1 + i % 4],
         TIMESTAMPTZ '2020-01-01' + i * interval '1 minute' FROM generate_series(1, {c}) i;
INSERT INTO product (title, price) SELECT 'Product ' || i, 1 + (i % 500) * 0.25 FROM generate_series(1, {p}) i;
INSERT INTO orders (customer_id, product_id, qty, placed, note)
  SELECT 1 + i % {c}, 1 + i % {p}, 1 + i % 9, TIMESTAMPTZ '2021-01-01' + i * interval '7 seconds',
         CASE WHEN i % 5 = 0 THEN NULL ELSE 'order note ' || md5(i::text) END
  FROM generate_series(1, {o}) i;
ANALYZE;
"""


# -- memory --------------------------------------------------------------------------------

def peak_mb() -> float:
    if os.name == "nt":
        class PMC(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
        k32.GetCurrentProcess.restype = ctypes.c_void_p                     # a HANDLE is pointer-sized
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(PMC), ctypes.c_ulong]
        if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            raise OSError("GetProcessMemoryInfo failed")
        return pmc.PeakWorkingSetSize / 1048576
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


# -- state shared between step processes ----------------------------------------------------

def dsn(db: str) -> str:
    return make_conninfo(SERVER, dbname=db)


def load_state(work: Path) -> dict:
    return json.loads((work / "state.json").read_text())


def save_state(work: Path, state: dict) -> None:
    (work / "state.json").write_text(json.dumps(state, indent=1))


def run_sql(db: str, statement: str) -> None:
    with psycopg.connect(dsn(db), autocommit=True) as c:
        c.execute(statement)


def workspace(state: dict, work: Path):
    from pgv.core.metadata import MetadataStore
    from pgv.core.repository import Repository
    from pgv.core.worktrees import Workspace
    from pgv.storage.local import LocalObjectStore
    repo = Repository.open(MetadataStore(dsn(state["meta"])), LocalObjectStore(work / "store"), state["repo"])
    return Workspace(repo, dsn(state["source"]))


def store_size(work: Path) -> tuple[int, float]:
    files = [p for p in (work / "store" / "objects").glob("*/*") if not p.name.startswith(".")]
    return len(files), sum(p.stat().st_size for p in files) / 1048576


# -- steps (each runs in its own process) -----------------------------------------------------

def step(name: str, work: Path) -> dict:
    s = load_state(work)
    ws = workspace(s, work) if name != "init" else None
    extra: dict = {}
    t0 = time.perf_counter()
    if name == "init":
        from pgv.core.metadata import MetadataStore
        from pgv.core.repository import Repository
        from pgv.storage.local import LocalObjectStore
        Repository.init(MetadataStore(dsn(s["meta"])), LocalObjectStore(work / "store"), s["repo"], dsn(s["source"]))
    elif name.startswith("commit"):
        from pgv.errors import NothingToCommitError
        try:
            r = ws.commit("main", name, "bench")
            s["commits"].append(r.commit)
            extra = {"chunks written": sum(t.chunks_written for t in r.tables.values()), "objects": r.objects_written, "MB written": round(r.bytes_written / 1048576, 1)}
        except NothingToCommitError:
            extra = {"result": "nothing to commit (no objects written)"}
    elif name == "status":
        st = ws.status("main")
        extra = {"tables changed": len(st.tables)}
    elif name == "diff working":
        from pgv.core.diff import commit_side, diff, working_side
        from pgv.core.restorer import load_commit
        from pgv.postgres.connection import connect
        w, d = ws.bound_dsn("main")
        with connect(d) as conn, working_side(conn, ws.repo.store, "public",
                                              load_commit(ws.repo.store, w.base_commit).manifest) as live:
            res = diff(commit_side(ws.repo.store, w.base_commit), live, stat=True)
        extra = {"rows changed": sum(len(t.changed) + len(t.added) + len(t.removed) for t in res.tables.values())}
    elif name == "diff commits":
        from pgv.core.diff import commit_side, diff
        res = diff(commit_side(ws.repo.store, s["commits"][0]), commit_side(ws.repo.store, s["commits"][-1]), stat=True)
        extra = {"rows changed": sum(len(t.changed) + len(t.added) + len(t.removed) for t in res.tables.values()),
                 "chunks read": sum(t.chunks_read for t in res.tables.values()),
                 "chunks skipped": sum(t.chunks_skipped for t in res.tables.values())}
    elif name in ("restore latest", "restore oldest"):
        target = f"{s['repo']}_restore"
        _create_db(target)
        commit = s["commits"][-1] if name == "restore latest" else s["commits"][0]
        t0 = time.perf_counter()                       # do not count CREATE DATABASE
        r = ws.repo.restore(commit, dsn(target))
        extra = {"rows": r.rows}
        elapsed = time.perf_counter() - t0
        _drop_db(target)
        return {"seconds": round(elapsed, 2), "peak MB": round(peak_mb()), **extra}
    elif name == "checkout new branch":
        w, _ = ws.checkout("feature", create=True, from_ref="main")
        s["dbs"].append(w.database)
    elif name == "prepare merge: commit both branches":
        ws.commit("feature", "feature work", "bench")
        ws.commit("main", "main work", "bench")
    elif name == "merge":
        from pgv.merge.merger import merge_into
        r = merge_into(ws, "main", "feature", author="bench")
        s["commits"].append(r.commit)
        extra = {"kind": r.kind, "renumbered": len(r.remaps), "rows changed": r.rows_changed}
    elif name == "fast-forward feature (in-place reset)":
        from pgv.merge.merger import merge_into
        r = merge_into(ws, "feature", "main", author="bench")
        extra = {"kind": r.kind}
    elif name in ("gc report", "gc apply"):
        from pgv.core.gc import collect_garbage
        r = collect_garbage(ws.repo, apply=name == "gc apply", grace=timedelta(0))
        extra = {"reachable objects": r.reachable_objects, "unreachable": r.unreachable_objects,
                 "deleted": r.deleted_objects}
    elif name == "doctor (verify all)":
        from pgv.core.doctor import doctor
        r = doctor(ws.repo, ws)
        extra = {"findings": len(r.findings)}
    else:
        raise SystemExit(f"unknown step {name!r}")
    elapsed = time.perf_counter() - t0
    save_state(work, s)
    return {"seconds": round(elapsed, 2), "peak MB": round(peak_mb()), **extra}


def _create_db(name: str) -> None:
    from pgv.core.worktrees import Workspace  # noqa: F401  (same settings as working databases)
    with psycopg.connect(SERVER, autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))


def _drop_db(name: str) -> None:
    from pgv.postgres.connection import drop_database
    drop_database(SERVER, name)


# -- orchestration -----------------------------------------------------------------------------

def free_gb_server() -> float:
    out = subprocess.run(["docker", "exec", "pgv-test", "df", "-k", "/var/lib/postgresql/data"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit("cannot check the server's free disk space (is the pgv-test container running?)")
    return int(out.stdout.splitlines()[1].split()[3]) / 1048576


def machine() -> dict:
    class MEM(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    info = {"os": platform.platform(), "cpus": os.cpu_count(), "python": platform.python_version()}
    if os.name == "nt":
        m = MEM()
        m.dwLength = ctypes.sizeof(MEM)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        info["ram GB"] = round(m.ullTotalPhys / 2 ** 30, 1)
    d = subprocess.run(["docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}"], capture_output=True, text=True)
    if d.returncode == 0:
        cpus, mem = d.stdout.split()
        info["docker cpus"], info["docker ram GB"] = int(cpus), round(int(mem) / 2 ** 30, 1)
    with psycopg.connect(SERVER) as c:
        info["postgres"] = c.execute("SHOW server_version").fetchone()[0]
    return info


CHANGES = {
    "scattered": lambda n: f"UPDATE orders SET qty = qty + 1 WHERE id % 1000 = 0",                  # 0.1%, everywhere
    "local": lambda n: f"UPDATE orders SET qty = qty + 1 WHERE id BETWEEN {n // 2} AND {n // 2 + n // 1000}",
    "append": lambda n: (f"INSERT INTO orders (customer_id, product_id, qty, placed) SELECT 1, 1, 1, now() "
                         f"FROM generate_series(1, {n // 100})"),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=1_000_000)
    ap.add_argument("--keep", action="store_true", help="keep databases and object store afterwards")
    ap.add_argument("--step"), ap.add_argument("--work")
    a = ap.parse_args()
    if not SERVER:
        raise SystemExit("PGV_TEST_DSN is not set")
    if a.step:
        print(json.dumps(step(a.step, Path(a.work))))
        return

    n, m = a.rows, a.rows / 1e6
    work = WORK / str(n)
    need_server, need_local = max(1.0, SERVER_GB_PER_M * m), max(0.5, LOCAL_GB_PER_M * m)
    have_server, have_local = free_gb_server(), shutil.disk_usage(WORK.parent).free / 2 ** 30
    print(f"free disk: server {have_server:.1f} GB (need {need_server:.1f}), here {have_local:.1f} GB "
          f"(need {need_local:.1f})")
    if have_server < need_server or have_local < need_local:
        raise SystemExit("not enough free disk space; refusing to start (nothing was created)")

    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    tag = f"bench{n}"
    state = {"repo": tag, "source": f"{tag}_src", "meta": f"{tag}_meta", "commits": [], "dbs": []}
    with psycopg.connect(SERVER) as c:                  # leftovers of an earlier, interrupted run
        old = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE %s", (tag + r"\_%",))]
    for db in old:
        _drop_db(db)
    for db in (state["source"], state["meta"]):
        _create_db(db)
    state["dbs"] += [state["source"], state["meta"]]
    save_state(work, state)
    t = time.perf_counter()
    run_sql(state["source"], SCHEMA + fill(n))
    gen = time.perf_counter() - t
    with psycopg.connect(dsn(state["source"])) as c:
        db_mb = c.execute("SELECT pg_database_size(current_database())").fetchone()[0] / 1048576
    print(f"generated {n:,} rows in {gen:.0f} s; database {db_mb:.0f} MB")

    plan: list[tuple[str, str | None]] = [
        ("init", None), ("commit first", None), ("commit unchanged", None),
        ("commit 0.1% local", "local"), ("commit 0.1% scattered", "scattered"), ("commit 1% append", "append"),
        ("status", "local"), ("diff working", None), ("commit after status", None), ("diff commits", None),
        ("restore latest", None), ("restore oldest", None), ("checkout new branch", None),
    ]
    results: list[dict] = []

    def measure(label: str, change: str | None, step_name: str | None = None) -> None:
        if change:
            run_sql(state["source"], CHANGES[change](n))
        out = subprocess.run([sys.executable, __file__, "--step", step_name or label, "--work", str(work)],
                             capture_output=True, text=True, cwd=ROOT)
        if out.returncode != 0:
            raise SystemExit(f"step {label!r} failed:\n{out.stderr[-3000:]}")
        r = {"step": label, **json.loads(out.stdout.strip().splitlines()[-1])}
        r["store objects"], r["store MB"] = store_size(work)
        r["store MB"] = round(r["store MB"], 1)
        results.append(r)
        print(f"  {label:42} {r['seconds']:>8.2f} s  {r['peak MB']:>6} MB peak   "
              + ", ".join(f"{k}={v}" for k, v in r.items() if k not in ("step", "seconds", "peak MB")))

    for label, change in plan:
        name = "commit" + label[len("commit"):] if label.startswith("commit") else label
        measure(label, change, name)
    state = load_state(work)
    # merge: both sides change different rows and both append (colliding keys get renumbered)
    feature_db = state["dbs"][-1]
    run_sql(feature_db, "UPDATE customer SET city = 'Rome' WHERE id % 500 = 0;"
                        "INSERT INTO orders (customer_id, product_id, qty, placed) SELECT 1, 1, 2, now() "
                        "FROM generate_series(1, 1000)")
    run_sql(state["source"], "UPDATE product SET price = price + 1 WHERE id % 50 = 0;"
                             "INSERT INTO orders (customer_id, product_id, qty, placed) SELECT 2, 2, 3, now() "
                             "FROM generate_series(1, 1000)")
    for label in ("prepare merge: commit both branches", "merge", "fast-forward feature (in-place reset)", "gc report", "gc apply", "doctor (verify all)"):
        measure(label, None)

    report = {"rows": n, "database MB": round(db_mb), "generate seconds": round(gen), "machine": machine(),
              "results": results}
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"phase4_scale_{n}.json").write_text(json.dumps(report, indent=1))
    lines = [f"# Phase 4b scale benchmark: {n:,} rows", "",
             f"Database: {db_mb:.0f} MB (customer {max(10, n // 10):,}, product {max(10, n // 100):,}, orders the rest). "
             f"Machine: " + ", ".join(f"{k} {v}" for k, v in report["machine"].items()) + ".", "",
             "Each step ran in its own process; peak MB is that process's peak working set "
             "(includes ~40 MB of Python itself).", "",
             "| Step | Seconds | Peak MB | Store MB | Details |", "|---|---:|---:|---:|---|"]
    for r in results:
        details = ", ".join(f"{k} {v}" for k, v in r.items() if k not in ("step", "seconds", "peak MB", "store MB",
                                                                           "store objects"))
        lines.append(f"| {r['step']} | {r['seconds']} | {r['peak MB']} | {r['store MB']} | {details} |")
    (RESULTS / f"phase4_scale_{n}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"results: benchmarks/results/phase4_scale_{n}.md")

    if not a.keep:
        state = load_state(work)
        for db in state["dbs"]:
            _drop_db(db)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
