# Hands-on tour of pgv

A practice playground and eleven short chapters. You type every command yourself; each chapter says what
you should see and what pgv did underneath. Nothing here touches a real database: everything lives in
practice databases whose names start with `pgv_demo` and in the `demo\` folder (ignored by git), and
`scripts\demo_setup.py` wipes and rebuilds them whenever you want to start over.

Time: about an hour for chapters 1 to 9, plus 15 minutes for the team server (chapter 10).

---

## 0. Before you start (once per window)

1. Start Docker Desktop, then the test PostgreSQL container (PostgreSQL 16 on port 55432):

   ```powershell
   docker start pgv-test
   ```

   (If it does not exist yet: `scripts\setup_test_postgres.ps1 -Docker`. It also saves `PGV_TEST_DSN`,
   the connection of the ordinary login `pgv_app`, in your user environment.)

2. Open PowerShell in the project folder and build the playground:

   ```powershell
   .venv\Scripts\python.exe scripts\demo_setup.py
   ```

   You get `pgv_demo_shop`, a small shop: 3 customers, 3 products (Notebook 3.50, Pen 1.20,
   Backpack 24.99) and 200 orders, with serial keys, foreign keys from orders to customer and product,
   CHECK (price > 0) and a UNIQUE email. Plus a few empty databases pgv will use for its records.

3. Prepare the window (do this in every new PowerShell window you use for the tour):

   ```powershell
   . .\scripts\demo_env.ps1
   ```

   It puts `pgv` on your PATH, points pgv at the practice databases, moves you to `demo\you`, and gives
   you `Invoke-Sql <database> "<sql>"` to change data the way any application would.

**Two names to know.** pgv needs two connections:

| Variable | What it is |
|---|---|
| `PGV_SERVER_DSN` | the PostgreSQL server and the database you work in (your *working database*) |
| `PGV_META_DSN` | a separate database where pgv keeps its records: commits, branches, who changed what |

The commits' contents (rows and schema) go to files under `.pgv\store` in your folder: the *object store*.
Each piece is named by its SHA-256 fingerprint, so equal data is stored once and any damage is detectable.

---

## 1. First commit

```powershell
pgv init --name pgv_demo
pgv status
pgv commit -m "first version of the shop"
pgv log
```

You should see `init` inspect the database before it creates anything, `status` list 3 tables as new,
`commit` read `customer: 3 rows, orders: 200 rows, product: 3 rows` and `log` show one commit.

**Underneath.** `init` refuses to start if anything in the database cannot be versioned (chapter 8). The
commit reads every table inside one *snapshot*: PostgreSQL shows pgv the database frozen at one moment,
even if someone writes meanwhile. Rows are cut into chunks, each chunk fingerprinted and written to the
object store; the commit itself is a small record pointing at those fingerprints. The repository name
`pgv_demo` matters later: databases pgv makes for branches are called `pgv_demo_<branch>`.

---

## 2. Change something, look, commit

```powershell
Invoke-Sql pgv_demo_shop "UPDATE product SET price = 3.95 WHERE title = 'Notebook';"
Invoke-Sql pgv_demo_shop "INSERT INTO customer (name, email) VALUES ('Dana', 'dana@example.test');"
Invoke-Sql pgv_demo_shop "DELETE FROM orders WHERE id = 7;"
pgv status
pgv diff
pgv commit -m "notebook 3.95, Dana, order 7 cancelled"
```

`status` counts the changes per table; `diff` shows them: one row changed in product (the price column),
one added in customer, one removed in orders.

**Underneath.** pgv does not log every statement; it compares. Each row is matched with its previous
version by *record identity* (here the primary key), and only rows whose content changed are listed. Rows
are never printed in pgv's logs; `diff` shows them on your screen because you asked for them.

---

## 3. Time travel

Run `pgv log` and copy the short id of the first commit (the bottom one: the first 12 characters after
`commit` are enough). Rebuild it into the empty `pgv_demo_restore`, and look:

```powershell
pgv log
$first = "<paste the id here>"
pgv restore $first --target "postgresql://$DemoUser@$DemoHostPort/pgv_demo_restore"
Invoke-Sql pgv_demo_restore "SELECT title, price FROM product ORDER BY id;"
Invoke-Sql pgv_demo_restore "SELECT count(*) FROM orders;"
pgv verify main
pgv show main
```

The restored copy has the old prices and all 200 orders. Your working database is untouched.

**Underneath.** `restore` builds the schema, loads rows, then adds constraints and indexes, and checks the
result's fingerprint against the commit *before* it reports success. `verify` re-reads every stored object
and re-computes its SHA-256 fingerprint: it would catch a damaged or missing file. `show` lists what one
commit changed compared with its parent.

A commit can be named by its full 64-character id or by its first 7 or more characters, as long as no
other commit of the repository starts the same way (pgv lists the candidates if one does). A branch
whose name looks like an id wins over the id, as in Git. In a script, take the full id instead:
`(pgv --json log | ConvertFrom-Json)[-1].id`.

---

## 4. Branches are separate databases

```powershell
pgv checkout -b promo
pgv worktree list
Invoke-Sql pgv_demo_promo "INSERT INTO customer (name, email) VALUES ('Eve', 'eve@example.test');"
Invoke-Sql pgv_demo_promo "INSERT INTO orders (customer_id, product_id, qty) VALUES (5, 3, 2);"
Invoke-Sql pgv_demo_promo "UPDATE product SET price = 19.99 WHERE title = 'Backpack';"
pgv commit -m "promo: Eve buys 2 backpacks at 19.99"
```

`checkout -b` made a new database, `pgv_demo_promo`, restored from main's latest commit. Eve became
customer **5** and her order became order **201**.

Now back on main, someone else adds a customer at the same time:

```powershell
pgv checkout main
Invoke-Sql pgv_demo_shop "INSERT INTO customer (name, email) VALUES ('Farid', 'farid@example.test');"
Invoke-Sql pgv_demo_shop "INSERT INTO orders (customer_id, product_id, qty) VALUES (5, 2, 10);"
pgv commit -m "Farid buys 10 pens"
```

Farid is *also* customer 5 and his order is *also* 201: each database has its own counter (sequence).

**Underneath.** Git switches files in one folder; pgv cannot "switch" a database's contents cheaply, so each
branch gets its own working database. `checkout` only changes which one this folder talks to.

---

## 5. Merge: same numbers, different people

```powershell
pgv merge promo
Invoke-Sql pgv_demo_shop "SELECT c.id, c.name, p.title, o.qty FROM orders o JOIN customer c ON c.id = o.customer_id JOIN product p ON p.id = o.product_id WHERE o.id > 200 ORDER BY o.id;"
Invoke-Sql pgv_demo_shop "SELECT title, price FROM product ORDER BY id;"
```

pgv reports that records from promo got new numbers: `public.customer: 5 -> 6` and `public.orders: 201 -> 202`.
The join shows Farid (5) with his pens and Eve (6) with her backpacks; Backpack is 19.99 and Notebook 3.95.

**Underneath.** This is the hardest part of pgv and the reason it exists. A naive tool would see "customer 5"
on both sides and either call it a conflict or, worse, merge Farid and Eve into one person. pgv never assumes
equal numbers on two branches are the same row: rows added on both sides are new records, so promo's
are renumbered, and every foreign key pointing at them (Eve's order) is rewritten to follow. The merge is
first built in a scratch database and checked against every constraint; only a complete, valid result is
published as a commit.

---

## 6. A real conflict

Both branches change the same price to different values:

```powershell
pgv checkout promo
Invoke-Sql pgv_demo_promo "UPDATE product SET price = 0.99 WHERE title = 'Pen';"
pgv commit -m "pens 0.99"
pgv checkout main
Invoke-Sql pgv_demo_shop "UPDATE product SET price = 1.49 WHERE title = 'Pen';"
pgv commit -m "pens 1.49"
pgv merge promo
```

The merge stops: `modify/modify: public.product ... columns ['price']: both sides changed the same columns
to different values`, and *nothing was published*. You decide:

```powershell
pgv merge promo --dry-run --prefer theirs
pgv merge promo --prefer theirs
Invoke-Sql pgv_demo_shop "SELECT title, price FROM product WHERE title = 'Pen';"
```

The pen is 0.99 (promo's value). `--prefer ours` would keep 1.49. To choose row by row instead, give
`--resolutions FILE` (the table, the record id printed with the conflict, and a choice).

**Underneath.** A three-way merge compares each side with their common ancestor (the *merge base*). A
column changed on one side only is taken from that side; changed on both to the same value is fine;
changed on both to different values is a conflict that only a person can settle.

---

## 7. Schema changes merge too

```powershell
pgv checkout -b stock
Invoke-Sql pgv_demo_stock "ALTER TABLE product ADD COLUMN in_stock int NOT NULL DEFAULT 10; UPDATE product SET in_stock = 0 WHERE title = 'Backpack';"
pgv status
pgv commit -m "track stock"
pgv show stock
pgv checkout main
pgv merge stock
Invoke-Sql pgv_demo_shop "SELECT title, price, in_stock FROM product ORDER BY id;"
```

main had nothing new since `stock` branched, so this is a **fast-forward**: main simply moves to stock's
commit and the working database is updated to match (new column, Backpack 0 in stock).

`pgv show stock` lists `+ column product.in_stock` with a note worth remembering: pgv compares two snapshots,
so it cannot tell a *renamed* table or column from one removed and another added.

---

## 8. What pgv refuses

```powershell
Invoke-Sql pgv_demo_shop "CREATE UNLOGGED TABLE scratchpad (x int);"
pgv commit -m "try"
Invoke-Sql pgv_demo_shop "DROP TABLE scratchpad;"
```

The commit is refused with every problem at once: UNLOGGED tables are not supported, and the table has no
primary key (nor a UNIQUE constraint over NOT NULL columns) that could identify its rows.

**Underneath.** pgv would rather refuse than produce a commit it cannot restore exactly or merge safely. A
table without any way to tell its rows apart cannot be merged by record identity; `pgv key` lets you name
a UNIQUE constraint for such a table when one exists.

---

## 9. Sharing with a second person

A *remote* is a shared object store plus its own records database. The simplest one is a folder:

```powershell
pgv remote add origin ..\remote --remote-meta "postgresql://$DemoUser@$DemoHostPort/pgv_demo_remote_meta"
pgv push main
```

Now open a **second PowerShell window** in the project folder and become Bob:

```powershell
. .\scripts\demo_env.ps1 -Person bob
pgv clone ..\remote --remote-meta "postgresql://$DemoUser@$DemoHostPort/pgv_demo_remote_meta" --remote-repo pgv_demo --name pgv_demo_bob
Invoke-Sql pgv_demo_bob_main "INSERT INTO customer (name, email) VALUES ('Gita', 'gita@example.test');"
pgv commit -m "Gita"
pgv push main
```

Bob has his own records (`pgv_demo_bob_meta`) and his own working database `pgv_demo_bob_main`. Back in
**your** window, add a customer too and try to push:

```powershell
Invoke-Sql pgv_demo_shop "INSERT INTO customer (name, email) VALUES ('Hana', 'hana@example.test');"
pgv commit -m "Hana"
pgv push main
```

Refused: `origin/main has commits this branch does not have ...; fetch and merge them first. Nothing was
pushed.` So:

```powershell
pgv fetch
pgv merge origin/main
pgv push main
Invoke-Sql pgv_demo_shop "SELECT id, name FROM customer ORDER BY id;"
```

Hana and Gita were both customer 7; Gita became 8 (`public.customer: 7 -> 8`), and the push now succeeds.

**Underneath.** `push` uploads the objects first and moves the remote branch last, and only as a
fast-forward, so a remote never points at a commit whose data is missing, and nobody's work is overwritten.

---

## 10. The team server and web UI (optional)

The server keeps repositories for a team, with users, permissions, merge requests and an audit log.
In your window, from `demo\you`:

```powershell
New-Item -ItemType Directory -Force ..\server | Out-Null
pgv remote keygen ..\server\server.key
@"
[server]
metadata_dsn = "postgresql://$DemoUser@$DemoHostPort/pgv_demo_server_meta"
store = "server-objects"
scratch_dsn = "postgresql://$DemoUser@$DemoHostPort/postgres"
host = "127.0.0.1"
port = 8470
"@ | Set-Content ..\server\server.toml
$env:PGV_SERVER_ENCRYPTION_KEY_FILE = (Resolve-Path ..\server\server.key).Path
pgv server create-admin --config ..\server\server.toml --username admin
```

`create-admin` asks you to choose a password. The key file encrypts everything the server stores; the
configuration never holds a password or key (pgv refuses one).

Start the server in a **third window** (it keeps running; stop it with Ctrl+C):

```powershell
. .\scripts\demo_env.ps1
$env:PGV_SERVER_ENCRYPTION_KEY_FILE = (Resolve-Path ..\server\server.key).Path
Set-Location ..\server
pgv serve --config server.toml
```

Back in your window: sign in through the API, create a repository and an access token for the command line
(the web UI does not have screens for these two yet):

```powershell
$api = "http://127.0.0.1:8470/api/v1"
$cred = Get-Credential admin
$login = Invoke-RestMethod -Method Post "$api/session" -ContentType application/json -SessionVariable web -Body (@{username = "admin"; password = $cred.GetNetworkCredential().Password} | ConvertTo-Json)
$h = @{ "X-CSRF-Token" = $login.csrf_token }
Invoke-RestMethod -Method Post "$api/repos" -WebSession $web -Headers $h -ContentType application/json -Body '{"name":"shop"}'
$token = Invoke-RestMethod -Method Post "$api/tokens" -WebSession $web -Headers $h -ContentType application/json -Body '{"name":"my laptop","expires_days":30}'
$env:PGV_TOKEN = $token.token
pgv remote add team http://127.0.0.1:8470/api/v1/repos/shop
pgv push main --remote team
```

Open <http://127.0.0.1:8470> in your browser, sign in as `admin`, and browse the `shop` repository: its
branches, commits and what each one changed. From there you can open a merge request between two branches
on the server and see its conflicts.

**Underneath.** The token is shown once and stored only as a hash; pgv reads it from `PGV_TOKEN` (or a file
named by `PGV_TOKEN_FILE`), never from its own records. Plain HTTP is allowed only on 127.0.0.1; on a network
the server requires TLS.

---

## 11. Start over, or explore further

Start over at any time (stop the server first if it runs):

```powershell
.venv\Scripts\python.exe scripts\demo_setup.py
```

More to try, each with `--help`:

| Command | What to try |
|---|---|
| `pgv gc` / `pgv gc --apply` | find and delete stored objects nothing can reach any more |
| `pgv doctor` | look for what a crash would leave behind (half-made scratch databases, lost objects) |
| `pgv --json status` | every main command can answer in JSON for scripts (docs/CLI_JSON.md) |
| `pgv track` | exact identity tracking: follow a changed primary key instead of seeing delete + insert |
| `pgv key` | choose the UNIQUE constraint that identifies rows of a table without a primary key |
| `pgv branch -d promo`, `pgv worktree remove` | tidy up branches and their databases |

For how it all works, read docs/context.md, then the PHASE specs; docs/decisions.md says why each choice was made.
