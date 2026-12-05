"""Create (or re-create) the practice playground for docs/HANDS_ON.md.

    .venv\\Scripts\\python.exe scripts/demo_setup.py

Uses the test server from PGV_TEST_DSN (the ordinary login pgv_app) and creates:
  pgv_demo_shop         a small shop: customers, products, orders (serial keys, foreign keys, CHECK, UNIQUE)
  pgv_demo_meta         empty: pgv's metadata (the repository's history) for "you"
  pgv_demo_restore      empty: to restore old commits into
  pgv_demo_bob_meta     empty: the metadata of a second person, Bob, who clones the repository
  pgv_demo_server_meta  empty: the team server's records (users, repositories, merge requests)
and the folders demo/you, demo/bob and demo/server (with the server's server.toml).

Everything is a practice copy: EVERY database whose name starts with pgv_demo (including the branch
databases pgv made, like pgv_demo_discount) is dropped first, and the demo/ folder (ignored by git) is
emptied, so you can start over at any time.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

ADMIN = os.environ.get("PGV_TEST_DSN")
if not ADMIN:
    sys.exit("PGV_TEST_DSN is not set: see 'Before you start' in docs/HANDS_ON.md")

SHOP = """
CREATE TABLE customer (id serial PRIMARY KEY, name text NOT NULL, email text NOT NULL UNIQUE);
CREATE TABLE product  (id serial PRIMARY KEY, title text NOT NULL, price numeric(10,2) NOT NULL CHECK (price > 0));
CREATE TABLE orders   (id serial PRIMARY KEY,
                       customer_id int NOT NULL REFERENCES customer (id),
                       product_id  int NOT NULL REFERENCES product (id),
                       qty int NOT NULL CHECK (qty > 0),
                       placed_at timestamptz NOT NULL DEFAULT now());
INSERT INTO customer (name, email) VALUES ('Asha', 'asha@example.test'), ('Ben', 'ben@example.test'),
                                          ('Chen', 'chen@example.test');
INSERT INTO product (title, price) VALUES ('Notebook', 3.50), ('Pen', 1.20), ('Backpack', 24.99);
INSERT INTO orders (customer_id, product_id, qty)
SELECT 1 + i % 3, 1 + i % 3, 1 + i % 4 FROM generate_series(1, 200) i;
"""
EMPTY = ("pgv_demo_meta", "pgv_demo_restore", "pgv_demo_bob_meta", "pgv_demo_server_meta")

root = Path(__file__).resolve().parent.parent
SUPER = os.environ.get("PGV_TEST_SUPERUSER_DSN")      # setup only: drops databases another role created
with psycopg.connect(ADMIN, autocommit=True) as c:
    old = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'pgv\\_demo%' ORDER BY 1")]
    for db in old:
        try:
            c.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(db)))
        except psycopg.errors.InsufficientPrivilege:
            if not SUPER:
                sys.exit(f"{db} belongs to another role: set PGV_TEST_SUPERUSER_DSN (see docs/HANDS_ON.md) and rerun")
            with psycopg.connect(SUPER, autocommit=True) as s:
                s.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(db)))
    for db in ("pgv_demo_shop", *EMPTY):           # created by the ordinary login, which then owns them
        c.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(db)))
with psycopg.connect(make_conninfo(ADMIN, dbname="pgv_demo_shop")) as c:
    c.execute(SHOP)
    c.commit()
demo = root / "demo"
shutil.rmtree(demo, ignore_errors=True)   # a folder some window is standing in cannot be deleted on Windows...
for sub in ("you", "bob", "server"):
    (demo / sub).mkdir(parents=True, exist_ok=True)
left = [p for p in demo.rglob("*") if p.is_file()]
if left:                                  # ...which is harmless, but leftover files (an old .pgv\) are not
    sys.exit(f"could not delete {len(left)} file(s) under {demo} (is pgv serve still running, or a file open?); "
             "close it and rerun")
# the team server's configuration: where it keeps its records and objects; no password, no key (pgv refuses them)
at = conninfo_to_dict(ADMIN)
login = f"postgresql://{at['user']}@{at.get('host', '127.0.0.1')}:{at.get('port', 5432)}"
(demo / "server" / "server.toml").write_text(f"""[server]
metadata_dsn = "{login}/pgv_demo_server_meta"
store = "server-objects"
scratch_dsn = "{login}/postgres"
host = "127.0.0.1"
port = 8470
""", encoding="utf-8")
print(f"dropped {len(old)} old practice database(s)")
print("ready: pgv_demo_shop (3 customers, 3 products, 200 orders) and empty "
      + ", ".join(EMPTY) + "; folders demo\\you, demo\\bob and demo\\server (with server.toml)")
