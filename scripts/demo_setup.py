"""Create (or re-create) a small demo for trying the pgv CLI by hand.

    .venv\\Scripts\\python.exe scripts/demo_setup.py

Uses the test server from PGV_TEST_DSN and creates:
  pgv_demo_shop     a small shop: customers, products, orders (serial keys, FKs, CHECK, unique)
  pgv_demo_meta     an empty database for pgv's metadata
  pgv_demo_restore  an empty database to restore into
Existing demo databases are dropped first.  Also removes demo/.pgv so `pgv init` starts fresh.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

ADMIN = os.environ.get("PGV_TEST_DSN")
if not ADMIN:
    sys.exit("PGV_TEST_DSN is not set (run scripts/setup_test_postgres.ps1 -Docker first)")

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

root = Path(__file__).resolve().parent.parent
with psycopg.connect(ADMIN, autocommit=True) as c:
    for db in ("pgv_demo_shop", "pgv_demo_meta", "pgv_demo_restore"):
        c.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db)))
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
with psycopg.connect(make_conninfo(ADMIN, dbname="pgv_demo_shop")) as c:
    c.execute(SHOP)
    c.commit()
shutil.rmtree(root / "demo" / ".pgv", ignore_errors=True)
(root / "demo").mkdir(exist_ok=True)
print("demo databases ready: pgv_demo_shop (3 customers, 3 products, 200 orders), pgv_demo_meta, pgv_demo_restore")
