# Hands-on tour of pgv: the command line and the web UI

Ten short chapters in which you type every command and click every button yourself. Each chapter has up to
three parts: **Terminal** (the `pgv` command line), **Browser** (the web UI of the team server) and
**Underneath** (what pgv and PostgreSQL actually did).

How the two fit together: you change data and commit with the **command line**, on your own machine, like
Git. The **team server** keeps the shared copy of the repository; `pgv push` sends your commits there.
The **web UI** is the server's window: you browse history, compare branches, and review and merge changes
through *merge requests*. It never edits your working database; the command line brings merged work back.

Nothing here touches a real database. Everything lives in practice databases whose names start with
`pgv_demo` and in the `demo\` folder (ignored by git). `scripts\demo_setup.py` wipes and rebuilds them
whenever you want to start over.

Time: about 90 minutes.

---

## 0. Before you start

**Windows you will use.** Three PowerShell windows, each opened in the project folder, plus your web browser:

| Window | Who | Prepared with |
|---|---|---|
| Server window | runs the team server | `. .\scripts\demo_env.ps1 -Person server` |
| Your window | you, a developer | `. .\scripts\demo_env.ps1` |
| Bob's window (chapter 9) | Bob, a colleague | `. .\scripts\demo_env.ps1 -Person bob` |

`demo_env.ps1` puts `pgv` on the PATH and points it at the practice databases, for that window only. It
also defines a few helpers:

- `Invoke-Sql <database> "<sql>"` changes data the way any application would.
- `Connect-DemoServer`, `Invoke-DemoApi` and `New-DemoToken` handle the server administration that the web UI
  has no screens for yet.

### 0.1 The database and the playground (your window)

```powershell
docker start pgv-test
```

```powershell
.venv\Scripts\python.exe scripts\demo_setup.py
```

(If `pgv-test` does not exist yet, run `scripts\setup_test_postgres.ps1 -Docker` first.)

You get `pgv_demo_shop`, a small shop with 3 customers, 3 products (Notebook 3.50, Pen 1.20, Backpack 24.99)
and 200 orders. It has serial keys, foreign keys from orders to customer and product, `CHECK (price > 0)` and a
UNIQUE email. You also get empty databases for pgv's records, and `demo\server\server.toml`.

### 0.2 Start the team server (server window)

```powershell
. .\scripts\demo_env.ps1 -Person server
```

```powershell
Get-Content server.toml
```

```powershell
pgv remote keygen server.key
```

```powershell
pgv server create-admin --config server.toml --username admin
```

```powershell
pgv serve --config server.toml
```

`create-admin` asks you to choose the administrator's password. The last command keeps running and prints
`pgv server on http://127.0.0.1:8470`. Leave this window open and type nothing more in it: the server runs only
while that command runs, and Ctrl+C (or closing the window) stops it. Everything else happens in your window. If a
helper later says "no pgv server answers", come back here and run `pgv serve --config server.toml` again (after
`. .\scripts\demo_env.ps1 -Person server` if the window is new).

**Underneath.**
- **`server.toml`** says where the server keeps its records (`pgv_demo_server_meta`) and its objects
  (`server-objects`). It never holds a password or a key; pgv refuses to start if it finds one.
- **`server.key`** encrypts everything the server stores on disk. Lose it and the stored data is lost.
- **Plain HTTP** is allowed only on 127.0.0.1. On a network the server requires TLS.

### 0.3 Set up the repository and Bob (your window)

The web UI has no administration screens yet, so these steps call the server's API directly:

```powershell
. .\scripts\demo_env.ps1
```

```powershell
Connect-DemoServer -User admin
```

```powershell
Invoke-DemoApi POST /repos @{ name = "shop" }
```

```powershell
Invoke-DemoApi POST /users @{ username = "bob"; password = (Get-Credential bob -Message "Choose Bob's password").GetNetworkCredential().Password }
```

```powershell
Invoke-DemoApi PUT /repos/shop/permissions/bob @{ role = "write"; view_data = $true }
```

```powershell
New-DemoToken -Name "my laptop"
```

- **Roles.** Each person gets a role per repository: `read` (look), `write` (push, approve) or `admin` (also
  manage permissions). `view_data` decides whether they may see row values. Without it the UI shows only
  counts and schema.
- **Tokens.** `New-DemoToken` makes an *access token*: the command line's password for the server, for
  this window only. The server shows it once and stores only a fingerprint of it. If you open a new window
  later, run `Connect-DemoServer` and `New-DemoToken` there again.

### 0.4 Sign in (browser)

Open <http://127.0.0.1:8470> and sign in as `admin`. The **Repositories** page lists `shop`, with the badges
**admin** and **can see data**. Click it: "No branches yet", because nothing has been pushed.

---

## 1. First commit

**Terminal** (your window):

```powershell
pgv init --name pgv_demo
```

```powershell
pgv status
```

```powershell
pgv commit -m "first version of the shop"
```

```powershell
pgv log
```

```powershell
pgv remote add team "$DemoServerUrl/api/v1/repos/shop"
```

```powershell
pgv push main --remote team
```

**What you see in the terminal:**
- `init` inspects the database before it creates anything.
- `status` lists 3 new tables.
- `commit` reads `customer: 3 rows, orders: 200 rows, product: 3 rows`.
- `log` shows one commit.
- `push` reports `pushed main to team: 1 commit(s)`.

**Browser:** reload the `shop` page.
- **History** shows your commit with its short id, message, author and time.
- Click the id: the commit page lists each table with its row count and its key (`id`). This is the
  first commit, so "everything is new".

**Underneath.** The commit reads every table inside one *snapshot*: PostgreSQL shows pgv the database frozen at
one moment, even if someone writes meanwhile. Rows are cut into chunks; each chunk is named by its SHA-256
fingerprint and written to `.pgv\store`. The commit is a small record that points at those fingerprints.
Equal data is stored once, and any damage is detectable. `push` uploads only the chunks the server does not
have yet. The name `pgv_demo` matters later: the databases pgv makes for branches are called `pgv_demo_<branch>`.

---

## 2. Change something, look, commit

**Terminal:**

```powershell
Invoke-Sql pgv_demo_shop "UPDATE product SET price = 3.95 WHERE title = 'Notebook';"
```

```powershell
Invoke-Sql pgv_demo_shop "INSERT INTO customer (name, email) VALUES ('Dana', 'dana@example.test');"
```

```powershell
Invoke-Sql pgv_demo_shop "DELETE FROM orders WHERE id = 7;"
```

```powershell
pgv status
```

```powershell
pgv diff
```

```powershell
pgv commit -m "notebook 3.95, Dana, order 7 cancelled"
```

```powershell
pgv push main --remote team
```

`status` counts the changes per table. `diff` shows them: one product row changed (`price '3.50' -> '3.95'`), one
customer added, one order removed.

**Browser:** reload `shop` and open the new commit. **Changes since …** shows the same three changes, coloured:
- **Added**: Dana.
- **Removed**: order 7, with all its values.
- **Changed**: row 1, column `price`, before 3.50, after 3.95.

**Underneath.** pgv does not record every statement; it compares. Each row is matched with its previous version
by *record identity* (here the primary key), and only rows whose content changed are listed. pgv's logs never
contain row values. The UI shows them only to people with `view_data`.

---

## 3. Time travel (terminal only)

Run `pgv log` and copy the short id of the first commit (the bottom one; the 12 characters after `commit`
are enough):

```powershell
pgv log
```

```powershell
$first = "<paste the id here>"
```

```powershell
pgv restore $first --target "postgresql://$DemoUser@$DemoHostPort/pgv_demo_restore"
```

```powershell
Invoke-Sql pgv_demo_restore "SELECT title, price FROM product ORDER BY id;"
```

```powershell
Invoke-Sql pgv_demo_restore "SELECT count(*) FROM orders;"
```

```powershell
pgv verify main
```

```powershell
pgv show main
```

The restored copy has the old prices and all 200 orders. Your working database is untouched.

**Underneath.**
- **`restore`** builds the schema, loads the rows, then adds constraints and indexes. It checks the result's
  fingerprint against the commit *before* it reports success.
- **`verify`** re-reads every stored object and recomputes its fingerprint. It would catch a damaged or missing file.
- **`show`** is the terminal version of the commit page you saw in the browser.
- **Naming a commit:** use its full 64-character id, or its first 7 or more characters as long as no other
  commit starts the same way (pgv lists the candidates if one does). The web UI cannot restore: building
  databases is the command line's job.

---

## 4. Branches are separate databases

**Terminal:** make a branch, change it, push it:

```powershell
pgv checkout -b promo
```

```powershell
pgv worktree list
```

```powershell
Invoke-Sql pgv_demo_promo "INSERT INTO customer (name, email) VALUES ('Eve', 'eve@example.test');"
```

```powershell
Invoke-Sql pgv_demo_promo "INSERT INTO orders (customer_id, product_id, qty) VALUES (5, 3, 2);"
```

```powershell
Invoke-Sql pgv_demo_promo "UPDATE product SET price = 19.99 WHERE title = 'Backpack';"
```

```powershell
pgv commit -m "promo: Eve buys 2 backpacks at 19.99"
```

```powershell
pgv push promo --remote team
```

`checkout -b` made a new database, `pgv_demo_promo`, restored from main's latest commit. Eve became customer
**5** and her order became order **201**.

Meanwhile on main, someone adds a customer too:

```powershell
pgv checkout main
```

```powershell
Invoke-Sql pgv_demo_shop "INSERT INTO customer (name, email) VALUES ('Farid', 'farid@example.test');"
```

```powershell
Invoke-Sql pgv_demo_shop "INSERT INTO orders (customer_id, product_id, qty) VALUES (5, 2, 10);"
```

```powershell
pgv commit -m "Farid buys 10 pens"
```

```powershell
pgv push main --remote team
```

Farid is *also* customer 5 and his order is *also* 201: each database has its own counter (sequence).

**Browser:**
- On the `shop` page, the **Branch** list now has `main` and `promo`. Switch between them to see each history.
- Click **Compare branches** and choose Base `main`, Head `promo`. You get "promo is 1 commit(s) ahead and
  1 behind main; common ancestor …". Below that is what promo would bring: Eve (5), order 201, Backpack
  24.99 → 19.99.

**Underneath.** Git switches files in one folder. pgv cannot swap a database's contents cheaply, so each branch
gets its own working database, and `checkout` only changes which one this folder talks to. The *common ancestor*
is the last commit both branches share. Every merge compares both sides against it.

---

## 5. Merge in the terminal: same numbers, different people

**Terminal:**

```powershell
pgv merge promo
```

```powershell
Invoke-Sql pgv_demo_shop "SELECT c.id, c.name, p.title, o.qty FROM orders o JOIN customer c ON c.id = o.customer_id JOIN product p ON p.id = o.product_id WHERE o.id > 200 ORDER BY o.id;"
```

```powershell
pgv push main --remote team
```

pgv reports that 2 records from promo got new numbers: `public.customer: 5 -> 6` and `public.orders: 201 -> 202`.
The join shows Farid (5) with his pens and Eve (6) with her backpacks.

**Browser:** open the newest commit on main, "Merge promo into main". It has **two parents** (one per branch). Its
changes show Eve arriving as customer **6** and her order as **202**, with `customer_id=6`.

**Underneath.** This is the hardest part of pgv and the reason it exists. A naive tool would see "customer 5" on
both sides and either call it a conflict or, worse, merge Farid and Eve into one person. pgv never assumes
equal numbers on two branches are the same row. Rows added on both sides are new records, so promo's are
renumbered, and every foreign key pointing at them (Eve's order) is rewritten to follow. The merge is first
built in a scratch database and checked against every constraint. Only a complete, valid result is
published as a commit.

---

## 6. A conflict, settled in the browser

Both branches change the pen's price, to different values.

**Terminal:**

```powershell
pgv checkout promo
```

```powershell
Invoke-Sql pgv_demo_promo "UPDATE product SET price = 0.99 WHERE title = 'Pen';"
```

```powershell
pgv commit -m "pens 0.99"
```

```powershell
pgv push promo --remote team
```

```powershell
pgv checkout main
```

```powershell
Invoke-Sql pgv_demo_shop "UPDATE product SET price = 1.49 WHERE title = 'Pen';"
```

```powershell
pgv commit -m "pens 1.49"
```

```powershell
pgv push main --remote team
```

**Browser:** this time you merge on the server, through a **merge request**:

1. On the `shop` page, click **New merge request**. Choose Merge `promo` into `main`, enter the title
   "Promo prices", and click **Open merge request**.
2. The request page runs a **Preview**: a trial merge in a scratch database on the server. The badge turns
   red, **CONFLICTS**, and the **Conflicts** table shows `modify/modify`, `public.product`, column `price`:
   "both sides changed the same columns to different values". **Merge** stays disabled.
3. In the **resolve** column choose **theirs** (promo's 0.99) and click **Save resolution**. (**ours** keeps
   main's 1.49. **edit** lets you type your own value, which the server checks during the next preview.)
   The resolution is listed under **Resolutions**, with your name.
4. Click **Run preview**. The badge turns green, **CLEAN**.
5. Click **Merge**. The request becomes **MERGED** and links its merge commit.

The server's main has moved; your working database has not. Bring it up to date:

```powershell
pgv fetch team
```

```powershell
pgv merge team/main
```

```powershell
Invoke-Sql pgv_demo_shop "SELECT title, price FROM product WHERE title = 'Pen';"
```

`fetch` lists the server's branches as `team/main`, `team/promo`, and so on. The merge is a **fast-forward**: your main
had nothing the server lacks, so it simply moves to the server's commit and the working database follows. The pen
is 0.99.

**Underneath.** A three-way merge compares each side with the common ancestor:
- A column changed on one side only is taken from that side.
- A column changed on both sides to the same value is fine.
- A column changed on both sides to different values is a conflict that only a person can settle.

pgv never picks a value on its own, and a merge with conflicts publishes nothing. In the terminal, the same
choice is `pgv merge promo --prefer theirs` (all conflicts at once), or `--resolutions FILE` (one by one).

---

## 7. Schema changes

**Terminal:**

```powershell
pgv checkout -b stock
```

```powershell
Invoke-Sql pgv_demo_stock "ALTER TABLE product ADD COLUMN in_stock int NOT NULL DEFAULT 10; UPDATE product SET in_stock = 0 WHERE title = 'Backpack';"
```

```powershell
pgv status
```

```powershell
pgv commit -m "track stock"
```

```powershell
pgv push stock --remote team
```

`status` says `schema changed (see pgv diff --schema-only)`.

**Browser:** choose branch `stock`, open "track stock": **Schema — ADDED column product.in_stock**. (**Compare
branches** `main` → `stock` shows the same.)

**Terminal:**

```powershell
pgv checkout main
```

```powershell
pgv merge stock
```

```powershell
pgv push main --remote team
```

```powershell
Invoke-Sql pgv_demo_shop "SELECT title, price, in_stock FROM product ORDER BY id;"
```

This is another fast-forward. The working database gets the new column, and Backpack has 0 in stock.

**Underneath.** pgv compares two snapshots of the schema, so it cannot tell a *renamed* table or column from
one removed and another added. `pgv show` and the UI say so.

---

## 8. What pgv refuses (terminal only)

```powershell
Invoke-Sql pgv_demo_shop "CREATE UNLOGGED TABLE scratchpad (x int);"
```

```powershell
pgv commit -m "try"
```

```powershell
Invoke-Sql pgv_demo_shop "DROP TABLE scratchpad;"
```

The commit is refused, listing every problem at once:
- UNLOGGED tables are not supported.
- The table has no primary key, nor a UNIQUE constraint over NOT NULL columns that could identify its rows.

**Underneath.** pgv would rather refuse than produce a commit it cannot restore exactly or merge safely. A table
with no way to tell its rows apart cannot be merged by record identity. `pgv key` names a UNIQUE constraint for
such a table when one exists.

---

## 9. Working as a team: protected main, review, approval

Make `main` accept changes only through reviewed merge requests (your window):

```powershell
Invoke-DemoApi PUT /repos/shop/protection/main @{ required_approvals = 1 }
```

```powershell
Invoke-Sql pgv_demo_shop "UPDATE customer SET name = 'Asha K.' WHERE id = 1;"
```

```powershell
pgv commit -m "Asha's full name"
```

```powershell
pgv push main --remote team
```

The push is refused: `branch 'main' is protected: changes reach it through merge requests`. Keep that commit;
you will send it for review at the end of this chapter.

**Bob's window.** Open a third PowerShell window in the project folder. Bob signs in with the password you chose
in 0.3, clones the repository from the server, and works on a branch:

```powershell
. .\scripts\demo_env.ps1 -Person bob
```

```powershell
Connect-DemoServer -User bob
```

```powershell
New-DemoToken -Name "bob laptop"
```

```powershell
pgv clone "$DemoServerUrl/api/v1/repos/shop" --name pgv_demo_bob
```

```powershell
pgv checkout -b gita
```

```powershell
Invoke-Sql pgv_demo_bob_gita "INSERT INTO customer (name, email) VALUES ('Gita', 'gita@example.test');"
```

```powershell
pgv commit -m "new customer Gita"
```

```powershell
pgv push gita
```

Bob has his own records (`pgv_demo_bob_meta`) and his own databases (`pgv_demo_bob_main`, `pgv_demo_bob_gita`).
In his clone the server is the remote `origin`, so plain `pgv push gita` goes there.

**Browser, as Bob.** Click **Sign out** and sign in as `bob`. (Or use a private browser window for Bob, and keep
admin in the normal one.)

1. On `shop`, the badge says **write**. Click **New merge request**: Merge `gita` into `main`, title
   "New customer Gita", then **Open merge request**.
2. The preview is **CLEAN**, but the request says **1 approval(s) needed, 0 given on the current head**.
3. Click **Approve**. You get "the author of a merge request cannot approve it". Someone else must review it.

**Browser, as admin.** Sign out and sign in as `admin`, then open the request (on the `shop` page, under **Merge requests**):

1. Write "Looks good, welcome Gita." in the comment box and click **Comment**.
2. Click **Approve**. The page shows "Approvals: 1 on the current head (required: 1) · admin".
3. Click **Merge**. The request becomes **MERGED**.

**Your window.** Bring Bob's work in, then send your own change for review:

```powershell
pgv fetch team
```

```powershell
pgv merge team/main
```

```powershell
Invoke-Sql pgv_demo_shop "SELECT id, name FROM customer ORDER BY id;"
```

```powershell
pgv branch asha-name
```

```powershell
pgv push asha-name --remote team
```

This time `merge team/main` is a real merge, not a fast-forward: your "Asha K." commit and Bob's Gita are combined.
`pgv branch asha-name` puts that result on a branch, which you push and then open as a merge request in the
browser. Bob approves it (sign in as `bob`), and then either of you merges it. Afterwards, `pgv fetch team`
and `pgv merge team/main` in your window say you are up to date.

**Underneath.**
- **Approvals belong to a version.** An approval counts only for the branch head that was approved. Push a new
  commit to `gita` and the approval no longer counts until someone approves again ("older head").
- **The preview goes stale.** If either branch moves, the preview is marked out of date and must run again
  before merging.
- **Everything is audited.** Every sign-in, push, approval and merge is written to the server's audit log
  (`Invoke-DemoApi GET /audit`, admin only).

---

## 10. What the UI does and does not do, and where to go next

| Task | Command line | Web UI |
|---|---|---|
| Commit, status, diff of your working database | yes | no (it never touches working databases) |
| Restore, verify | yes | no |
| Browse history, commits, changes | `log`, `show`, `diff` | yes |
| Compare branches | `diff main promo` | yes |
| Merge | `pgv merge` (local) | merge requests (on the server) |
| Resolve conflicts | `--prefer`, `--resolutions FILE` | per conflict: ours, theirs, edit |
| Review: comments, approvals, protected branches | no | yes (protection set through the API) |
| Users, permissions, repositories, tokens | no | not yet: API only (`Invoke-DemoApi`) |

**Start over** at any time. Stop the server first (Ctrl+C in its window), then run:

```powershell
.venv\Scripts\python.exe scripts\demo_setup.py
```

More to try, each with `--help`:
- **`pgv gc` / `pgv gc --apply`**: find and delete stored objects nothing can reach any more.
- **`pgv doctor`**: look for what a crash would leave behind.
- **`pgv --json status`**: machine-readable output for scripts (docs/CLI_JSON.md).
- **`pgv ci-check`**: ask the server whether a merge would be clean, for CI pipelines.
- **`pgv track`**: follow a changed primary key instead of seeing a delete plus an insert.
- **`pgv key`**: choose the UNIQUE constraint that identifies the rows of a table without a primary key.
- **`pgv branch -d promo`, `pgv worktree remove`**: tidy up branches and their databases.

To understand how it all works, read docs/context.md, then the PHASE specs; docs/decisions.md says why
each choice was made.
