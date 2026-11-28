"""E6 + E7: how fast can we create/restore a database, and is Python fast enough?

Phases (the Python-heavy ones run in their own process so peak memory is honest):
  setup      build a source database with constraints and indexes
  template   CREATE DATABASE ... TEMPLATE  (E6)
  dump       pg_dump -Fc / pg_restore, the standard-tool baseline (E6)
  parsed     the E1 approach: parse every value in Python (E7)
  raw        raw COPY lines in content-addressed chunks, end to end (E7)
"""
from __future__ import annotations

import argparse, hashlib, json, os, random, resource, shutil, struct, subprocess, sys, time, uuid, zlib
from collections import defaultdict

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

sys.path.insert(0, ".")
from pgv.postgres.catalog import table_columns
from pgv.postgres.connection import connect
from pgv.postgres.rawcopy import capture_lines, load_data
from pgv.postgres.serialization import capture_rows, load_rows, table_digest

ADMIN = os.environ.get("PGV_TEST_DSN", "postgresql://pgv:pgv@localhost:5432/postgres")
OBJ = "/tmp/pgv_bench_objects"
TABLES = ["customer", "orders", "order_item"]
CHUNK_TARGET = 32 * 1024

FULL = """
CREATE TABLE customer (id serial PRIMARY KEY, name text NOT NULL, email text NOT NULL,
                       created timestamptz NOT NULL, balance numeric(12,2) NOT NULL);
CREATE TABLE orders (id serial PRIMARY KEY, customer_id int NOT NULL REFERENCES customer(id),
                     placed timestamptz NOT NULL, total numeric(12,2) NOT NULL, status text NOT NULL);
CREATE TABLE order_item (id serial PRIMARY KEY, order_id int NOT NULL REFERENCES orders(id),
                         sku text NOT NULL, qty int NOT NULL, price numeric(10,2) NOT NULL);
CREATE INDEX orders_customer_idx ON orders(customer_id);
CREATE INDEX order_item_order_idx ON order_item(order_id);
CREATE INDEX customer_email_idx ON customer(email);
"""
BARE = """
CREATE TABLE customer (id int NOT NULL, name text NOT NULL, email text NOT NULL,
                       created timestamptz NOT NULL, balance numeric(12,2) NOT NULL);
CREATE TABLE orders (id int NOT NULL, customer_id int NOT NULL, placed timestamptz NOT NULL,
                     total numeric(12,2) NOT NULL, status text NOT NULL);
CREATE TABLE order_item (id int NOT NULL, order_id int NOT NULL, sku text NOT NULL,
                         qty int NOT NULL, price numeric(10,2) NOT NULL);
"""
POST = {
    "primary keys": ["ALTER TABLE customer ADD PRIMARY KEY (id)", "ALTER TABLE orders ADD PRIMARY KEY (id)",
                     "ALTER TABLE order_item ADD PRIMARY KEY (id)"],
    "indexes": ["CREATE INDEX orders_customer_idx ON orders(customer_id)",
                "CREATE INDEX order_item_order_idx ON order_item(order_id)",
                "CREATE INDEX customer_email_idx ON customer(email)"],
    "foreign keys": ["ALTER TABLE orders ADD FOREIGN KEY (customer_id) REFERENCES customer(id)",
                     "ALTER TABLE order_item ADD FOREIGN KEY (order_id) REFERENCES orders(id)"],
}


def dsn(db: str) -> str:
    return make_conninfo(ADMIN, dbname=db)


def admin(sqltext: str, *args) -> None:
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(sqltext, *args)


def fresh_db(name: str, ddl: str | None = None) -> None:
    admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    admin(f'CREATE DATABASE "{name}"')
    if ddl:
        with psycopg.connect(dsn(name)) as c:
            c.execute(ddl)


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def timed(fn):
    t = time.perf_counter()
    r = fn()
    return time.perf_counter() - t, r


# ----------------------------------------------------------------------------
def phase_setup(total: int) -> dict:
    n_c, n_o, n_i = total // 10, total * 3 // 10, total * 6 // 10
    fresh_db("bench_src")
    t = time.perf_counter()
    with psycopg.connect(dsn("bench_src")) as c:
        c.execute(FULL)
        c.execute(f"""INSERT INTO customer(name,email,created,balance)
            SELECT 'Customer '||g, 'user'||g||'@example.com', timestamptz '2023-01-01' + (g||' minutes')::interval,
                   round((random()*10000)::numeric,2) FROM generate_series(1,{n_c}) g""")
        c.execute(f"""INSERT INTO orders(customer_id,placed,total,status)
            SELECT (random()*{n_c - 1})::int+1, timestamptz '2023-06-01' + (g||' seconds')::interval,
                   round((random()*500)::numeric,2), (ARRAY['new','paid','shipped','closed'])[1+(g%4)]
            FROM generate_series(1,{n_o}) g""")
        c.execute(f"""INSERT INTO order_item(order_id,sku,qty,price)
            SELECT (random()*{n_o - 1})::int+1, 'SKU-'||(g%5000), 1+(g%9), round((random()*100)::numeric,2)
            FROM generate_series(1,{n_i}) g""")
        c.commit()
        c.autocommit = True
        c.execute("ANALYZE")
        size = c.execute("SELECT pg_database_size('bench_src')").fetchone()[0]
    return {"rows": n_c + n_o + n_i, "build_s": time.perf_counter() - t, "db_mb": size / 1e6}


def phase_template() -> dict:
    out = {}
    for label, clause in (("default (WAL_LOG)", ""), ("STRATEGY file_copy", " STRATEGY file_copy")):
        best = 1e9
        for i in range(2):
            name = f"bench_tpl_{i}"
            admin(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            t = time.perf_counter()
            admin(f'CREATE DATABASE "{name}" TEMPLATE bench_src{clause}')
            best = min(best, time.perf_counter() - t)
            admin(f'DROP DATABASE "{name}" WITH (FORCE)')
        out[label] = best
    return out


def phase_dump() -> dict:
    env = dict(os.environ, PGPASSWORD="pgv")
    base = ["-h", "localhost", "-U", "pgv"]
    t, _ = timed(lambda: subprocess.run(["pg_dump", *base, "-Fc", "-f", "/tmp/bench.dump", "bench_src"], check=True, env=env))
    fresh_db("bench_dump_tgt")
    t2, _ = timed(lambda: subprocess.run(["pg_restore", *base, "-d", "bench_dump_tgt", "/tmp/bench.dump"], check=True, env=env))
    size = os.path.getsize("/tmp/bench.dump") / 1e6
    admin('DROP DATABASE "bench_dump_tgt" WITH (FORCE)')
    return {"dump_s": t, "restore_s": t2, "dump_mb": size}


# ---------------- parsed approach (E1 style) ----------------
def phase_parsed() -> dict:
    conn = connect(dsn("bench_src"))
    data, cols = {}, {}
    t_cap, _ = timed(lambda: [data.__setitem__(t, list(capture_rows(conn, "public", t, cols.setdefault(t, table_columns(conn, "public", t)))))
                              for t in TABLES])
    rows = sum(len(v) for v in data.values())
    t_dig, _ = timed(lambda: [table_digest(v) for v in data.values()])
    fresh_db("bench_parsed_tgt", BARE)
    tgt = connect(dsn("bench_parsed_tgt"))
    t_load, _ = timed(lambda: [load_rows(tgt, "public", t, cols[t], data[t]) for t in TABLES])
    tgt.commit()
    return {"rows": rows, "capture_s": t_cap, "digest_s": t_dig, "load_s": t_load, "peak_rss_mb": rss_mb()}


# ---------------- raw approach ----------------
def chunk_payload(entries) -> bytes:
    n = len(entries)
    return (struct.pack(">I", n) + b"".join(e[1] for e in entries)
            + struct.pack(f">{n}q", *[e[0] for e in entries]) + b"".join(e[2] for e in entries))


def parse_payload(p: bytes):
    n = struct.unpack_from(">I", p, 0)[0]
    uuids = p[4:4 + 16 * n]
    pks = struct.unpack_from(f">{n}q", p, 4 + 16 * n)
    return n, uuids, pks, memoryview(p)[4 + 24 * n:]


def obj_path(h: str) -> str:
    return f"{OBJ}/{h[:2]}/{h[2:]}"


def store_object(payload: bytes, stats: dict) -> str:
    t = time.perf_counter()
    h = hashlib.sha256(payload).hexdigest()
    stats["hash_s"] += time.perf_counter() - t
    path = obj_path(h)
    if os.path.exists(path):
        stats["reused"] += 1
        return h
    t = time.perf_counter()
    comp = zlib.compress(payload, 1)
    stats["compress_s"] += time.perf_counter() - t
    t = time.perf_counter()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(comp)
        f.flush()
        os.fsync(f.fileno())          # an incomplete object must never become visible
    os.replace(tmp, path)
    stats["write_s"] += time.perf_counter() - t
    stats["new"] += 1
    stats["new_bytes"] += len(comp)
    stats["raw_bytes"] += len(payload)
    return h


def read_object(h: str) -> bytes:
    with open(obj_path(h), "rb") as f:
        return zlib.decompress(f.read())


def commit(conn, parent: dict | None, widths: dict | None):
    stats = dict(capture_s=0.0, build_s=0.0, hash_s=0.0, compress_s=0.0, write_s=0.0, new=0, reused=0,
                 new_bytes=0, raw_bytes=0, rows=0)
    manifest, idmap, used = {}, {}, {}
    for t in TABLES:
        cols = table_columns(conn, "public", t)
        if widths is None or t not in widths:
            avg = conn.execute(sql.SQL("SELECT avg(octet_length(x::text)) FROM (SELECT * FROM {} LIMIT 5000) x")
                               .format(sql.Identifier(t))).fetchone()[0]
            used[t] = max(1, int(CHUNK_TARGET / float(avg)))
        else:
            used[t] = widths[t]
        R, pmap = used[t], (parent[t] if parent else {})
        buckets = defaultdict(list)
        t0 = time.perf_counter()
        for line in capture_lines(conn, "public", t, cols):
            pk = int(line.split(b"\t", 1)[0])
            buckets[pk // R].append((pk, pmap.get(pk) or uuid.uuid4().bytes, line))
            stats["rows"] += 1
        stats["capture_s"] += time.perf_counter() - t0
        manifest[t], idmap[t] = {}, {}
        for b, entries in buckets.items():
            t0 = time.perf_counter()
            entries.sort()
            payload = chunk_payload(entries)
            stats["build_s"] += time.perf_counter() - t0
            manifest[t][b] = store_object(payload, stats)
            for pk, u, _ in entries:
                idmap[t][pk] = u
    stats["chunks"] = sum(len(m) for m in manifest.values())
    return manifest, idmap, used, stats


def load_identity_map(manifest) -> dict:
    out = {}
    for t, buckets in manifest.items():
        out[t] = {}
        for h in buckets.values():
            n, uuids, pks, _ = parse_payload(read_object(h))
            out[t].update((pk, uuids[i * 16:(i + 1) * 16]) for i, pk in enumerate(pks))
    return out


def restore(conn, manifest) -> None:
    for t in TABLES:
        cols = table_columns(conn, "public", t)
        load_data(conn, "public", t, cols,
                  (parse_payload(read_object(manifest[t][b]))[3] for b in sorted(manifest[t])))
    conn.commit()


def lines_digest(conn, t) -> tuple[int, str]:
    lines = sorted(capture_lines(conn, "public", t, table_columns(conn, "public", t)))
    h = hashlib.sha256()
    for l in lines:
        h.update(l)
    return len(lines), h.hexdigest()


def phase_raw() -> dict:
    shutil.rmtree(OBJ, ignore_errors=True)
    src = connect(dsn("bench_src"))
    res = {}
    manifest, idmap, widths, s1 = commit(src, None, None)
    res["commit1"] = s1 | {"seconds": s1["capture_s"] + s1["build_s"] + s1["hash_s"] + s1["compress_s"] + s1["write_s"]}
    res["peak_rss_after_commit1_mb"] = rss_mb()
    del idmap
    t, parent = timed(lambda: load_identity_map(manifest))
    res["rebuild_identity_map_s"] = t
    t0 = time.perf_counter()
    m2, _, _, s2 = commit(src, parent, widths)
    res["commit2_nochange"] = s2 | {"seconds": time.perf_counter() - t0, "same_manifest": m2 == manifest}
    # a realistic small change: update 1,000 random orders, add 5,000 order items
    rng = random.Random(1)
    n_o = src.execute("SELECT count(*) FROM orders").fetchone()[0]
    src.execute("UPDATE orders SET status = 'changed' WHERE id = ANY(%s)", ([rng.randint(1, n_o) for _ in range(1000)],))
    src.execute("INSERT INTO order_item(order_id,sku,qty,price) SELECT (random()*%s)::int+1,'SKU-NEW',1,9.99 "
                "FROM generate_series(1,5000)", (n_o - 1,))
    src.commit()
    t0 = time.perf_counter()
    m3, _, _, s3 = commit(src, parent, widths)
    res["commit3_small_change"] = s3 | {"seconds": time.perf_counter() - t0}
    res["objects_total"] = sum(len(f) for _, _, f in os.walk(OBJ))
    res["store_mb"] = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(OBJ) for f in fs) / 1e6
    res["peak_rss_mb"] = rss_mb()

    # restore commit 3 into (a) bare tables + constraints afterwards, (b) tables that already have constraints
    fresh_db("bench_raw_bare", BARE)
    tgt = connect(dsn("bench_raw_bare"))
    t0 = time.perf_counter()
    restore(tgt, m3)
    res["restore_bare_copy_s"] = time.perf_counter() - t0
    res["post_load_s"] = {}
    for group, stmts in POST.items():
        t0 = time.perf_counter()
        for s in stmts:
            tgt.execute(s)
        tgt.commit()
        res["post_load_s"][group] = time.perf_counter() - t0
    fresh_db("bench_raw_full", FULL)
    tgt2 = connect(dsn("bench_raw_full"))
    t0 = time.perf_counter()
    restore(tgt2, m3)
    res["restore_constraints_first_s"] = time.perf_counter() - t0
    # verify: byte-for-byte identical rows in source and both restores
    ok = True
    for t in TABLES:
        a = lines_digest(src, t)
        ok &= a == lines_digest(tgt, t) == lines_digest(tgt2, t)
    res["verified_identical"] = bool(ok)
    return res


# ----------------------------------------------------------------------------
if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase")
    ap.add_argument("--rows", type=int, default=1_000_000)
    a = ap.parse_args()
    if a.phase:
        print("RESULT " + json.dumps({"setup": phase_setup, "parsed": phase_parsed, "raw": phase_raw,
                                      "template": phase_template, "dump": phase_dump}[a.phase](*([a.rows] if a.phase == "setup" else []))))
        sys.exit(0)
    results = {}
    for ph in ("setup", "template", "dump", "parsed", "raw"):
        print(f"... {ph}", flush=True)
        p = subprocess.run([sys.executable, __file__, "--phase", ph, "--rows", str(a.rows)], capture_output=True, text=True)
        if p.returncode:
            print(p.stderr[-2000:]); sys.exit(1)
        results[ph] = json.loads(p.stdout.strip().splitlines()[-1][len("RESULT "):])
    json.dump(results, open("benchmarks/results/e6_e7.json", "w"), indent=1)
    print("done")
