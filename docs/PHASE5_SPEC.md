# Phase 5: team server, web interface, CI (APPROVED 2026-11-30)

Plan section 13, Phase 5: "REST API; web UI for commit history, schema/data diffs and conflicts;
collaboration and permissions; CI/CD integrations; remote object storage". This document turns your
answers (2026-11-30) into a design. Decision numbers continue from 58.

## 0. Your answers, in one paragraph

A **small team server** that is a **hub like GitHub**: it holds repositories (metadata database + object
store, as in 4e) and people push and fetch with it **only through its HTTPS API**. Changes reach protected
branches through **merge requests**; by default **no approval** is needed (admins can require some per
branch). The web interface is a **React + TypeScript** app built with **Mantine**, able to **browse, act and
resolve conflicts row by row** (keep ours, take theirs, or edit the values). People sign in with **local
users and API tokens**. Seeing **row values** needs a separate per-repository permission. The server
encrypts its object store **with its own key**. CI gets **JSON output and exit codes** on the CLI and a
**GitHub Action**. Tests: API against real PostgreSQL; UI with **Vitest** components and **Playwright**
end-to-end.

## 1. What the server is

```
  developer laptop                         team server (pgv serve)
  ----------------                         -----------------------------------------------
  pgv CLI + own working DBs  --HTTPS-->    REST API (FastAPI)  <--  web UI (React, static files)
  (commit, branch, merge                   |  users, tokens, permissions, merge requests, audit
   locally as today)                       |  pgv core (unchanged engine: diff, merge, verify)
                                           |-> server metadata database (PostgreSQL)
                                           |-> server object store (folder or S3), encrypted at rest
                                           |-> scratch PostgreSQL (merge previews and server merges)
```

* The server reuses pgv's core directly (Python): no second implementation of diff or merge.
* **The server is the only thing that touches its database and store.** That is what makes permissions,
  branch protection and reviews real: nobody can bypass them by writing to the store.
* Working databases stay on developers' machines. The server needs a PostgreSQL server only for
  **scratch databases** (merge previews and server-side merges, exactly as `pgv merge` does locally).
* Long operations (a merge preview of a big table can take minutes) run as **jobs**: recorded in the
  metadata database, run by a worker inside the server process, polled by the UI. A crash leaves a job
  "abandoned", never a half-published branch (the 4a operation journal, reused).

## 2. Sub-phases (each with its own tests, planted bugs and review gate)

### 5a Server foundation: users, tokens, permissions, audit (decisions 59, 60)
* `pgv serve --config server.toml` (FastAPI + uvicorn); `pgv server create-admin` to bootstrap.
* Metadata migration v7: `users` (password hashed with **Argon2id**), `tokens` (stored only as SHA-256 of a
  random secret, shown once; name, expiry, last used), `permissions` (user x repository: `read`, `write`,
  `admin`, plus **`view_data`**), `audit` (who did what, when, from where: never row values, never secrets).
* Two ways to authenticate: **bearer tokens** (CLI, CI, scripts) and **browser sessions** (secure, HttpOnly,
  SameSite cookies, a CSRF token on every change, login rate limiting).
* Plain HTTP is refused except on 127.0.0.1: tokens and passwords must never cross a network unencrypted.
  TLS comes from uvicorn's certificate options or a reverse proxy (documented).
* Server object store encrypted at rest with the server's own key (`PGV_SERVER_ENCRYPTION_KEY_FILE`, the
  4f `EncryptedStore`, decision 61). Honest: this protects the disks or the bucket, not against someone who
  controls the server process.

### 5b HTTPS remotes: push, fetch, clone through the API (decision 62)
* New remote kind: `pgv remote add origin https://server/repos/NAME` (token from `PGV_TOKEN` or a credentials
  file outside the repository; never stored in metadata).
* **Fetch/clone:** the client says which commits it has; the server answers with the missing commits; objects
  are downloaded in batches, each checked by its hash on arrival (as today). Partial clone works over HTTPS
  (the lazy store downloads chunks on first read).
* **Push:** upload missing objects (the server re-hashes each one), then a compare-and-swap of the branch
  **through the API**, which checks permissions and **branch protection** (a protected branch refuses direct
  pushes: changes arrive through merge requests). Same guarantees as 4e: objects first, branch last, an
  interrupted push never moves a branch.
* Folder and S3 remotes (4e, 4f) stay for solo use.

### 5c Read API and browsing UI (decision 63)
* REST endpoints (JSON, versioned under `/api/v1`, OpenAPI description generated): repositories, branches,
  commit log, commit detail, schema diff, data diff (paged), compare two refs, verify.
* **Row values are filtered by the server**, not by the UI: without `view_data` a diff shows which tables,
  rows (by key) and columns changed, never the values. Key values are themselves data, so without
  `view_data` rows are shown by record identity only. (Decision 64.)
* React app in `web/` (TypeScript, Vite, Mantine, React Router, TanStack Query), built to static files that
  the server serves; one deployable.

### 5d Merge requests (decision 65)
* Open a request "merge `feature` into `main`"; the server runs a **merge preview** job (the Phase 3 plan + the
  scratch database, nothing published) and shows the diff and every conflict.
* Comments on the request (plain text; no row values unless the reader has `view_data`).
* **Branch protection per branch** (admins): direct pushes refused, required approvals (default **0**, your
  choice), "the author may not approve" when approvals are required. The preview must have **no unresolved
  conflicts** and must be fresh (re-run when either branch moved).
* **Merge on the server:** builds the result in a scratch database and publishes the target branch with a
  compare-and-swap, exactly like `pgv merge`; the request records the merge commit. Developers then
  `pgv fetch` + `pgv update`.

### 5e Resolving conflicts row by row (decision 66; an engine change, not only UI)
* New in the merge engine: `resolutions`, one choice per conflict: **ours**, **theirs**, or **edit** (the
  final values of the conflicting columns, typed as PostgreSQL text). Kinds covered: modify/modify,
  delete/modify (keep or delete), add/add and key collisions (which record keeps the key), dangling references
  (keep the reference by restoring the record, or drop the referring row).
* Edited values never go straight into the data: they are converted to PostgreSQL's exact text form and the
  scratch database **validates them** (types, NOT NULL, CHECKs, keys, foreign keys) before anything can be
  published; a rejected value is shown on its conflict.
* Resolutions are stored on the merge request (who chose what, when) so several people can resolve together.
* The CLI gets the same engine feature (`pgv merge --resolutions FILE`), so the browser is not the only way.

### 5f CI (decision 67)
* `--json` output on `status`, `log`, `diff`, `merge --dry-run`, `verify`, `commit`, `push`, `fetch`, with a
  documented schema, and **documented exit codes** (0 ok, 1 refused, 2 conflicts, 3 damaged, ...).
* A **GitHub Action** (`integrations/github-action`): installs pgv, fetches from the server with a token from
  the repository's secrets, runs a merge dry-run of a database branch into a target, writes a summary to the
  job summary, and fails the check when there are conflicts. Tested by running its steps in a test, not on
  GitHub's machines (that would need your GitHub account).

## 3. Decisions to approve

| # | Decision | |
|---|----------|---|
| 59 | Team server = hub: FastAPI app reusing pgv core; server metadata DB + object store + scratch PostgreSQL; jobs for long operations | your answers |
| 60 | Local users (Argon2id), API tokens (hashed, shown once), browser sessions with CSRF protection; roles read/write/admin per repository; audit log without row values; HTTP refused off localhost | your answers |
| 61 | Server object store encrypted at rest with the server's own key (4f EncryptedStore); client end-to-end encryption stays for folder/S3 remotes | your answers |
| 62 | HTTPS remote transport; the server is the only writer of its store and metadata; branch protection enforced on push | your answers |
| 63 | Versioned JSON REST API with OpenAPI; React + TypeScript + Vite + Mantine UI served by the same server | your answers |
| 64 | Row values only with the `view_data` permission, enforced by the server; without it rows appear by identity, not key | confirmed |
| 65 | Merge requests with server-side previews and merges; branch protection; default 0 approvals; comments | your answers |
| 66 | Per-conflict resolutions (ours / theirs / edit) as an engine feature, validated in the scratch database, stored on the merge request, also usable from the CLI | your answers |
| 67 | `--json` + documented exit codes; GitHub Action tested locally | your answers |
| 68 | Order 5a, 5b, 5c, 5d, 5e, 5f; each with tests (API against real PostgreSQL; Vitest; Playwright, asking before its browser download) and a review gate | proposal |

## 4. Acceptance tests (outline)
* **5a:** wrong password, expired or revoked token, missing permission: all refused, and audited; tokens and
  passwords never appear in logs or the audit table; plain HTTP refused off localhost.
* **5b:** clone and push through the server reproduce every commit exactly (the 4e tests, over HTTPS); a push to
  a protected branch is refused; an interrupted push never moves a branch; a damaged object is refused on
  upload; a reader cannot push.
* **5c:** a user without `view_data` never receives a row value from any endpoint (checked by searching every
  response for a planted value); pages render the history and diffs of a real repository (Playwright).
* **5d:** a merge request with conflicts cannot be merged; one without merges exactly as `pgv merge` would
  (same commit content); a stale preview is re-run; two people merging at once: one wins, the other is told.
* **5e:** each conflict kind resolved each way gives the expected row (checked by SQL, independent of pgv); an
  edited value that breaks a CHECK or a foreign key is refused with a readable message; the same resolutions
  through the CLI give the same commit.
* **5f:** every `--json` output parses and matches its schema; exit codes as documented; the Action's script
  produces the summary and the failing status on a conflicting branch.

## 5. Honest size and limits
* This is the largest phase so far: a web server, a second language (TypeScript), a browser app and an
  engine feature (5e). Expect it to take several times longer than any earlier phase.
* Downloads you approved: Python `fastapi`, `uvicorn`, `argon2-cffi`, `httpx` (about 10 MB, extra
  `pgv[server]`) and the UI's npm packages (150 to 250 MB in `web/node_modules`, not committed). Playwright's
  browsers (several hundred MB) will be asked for separately.
* Not in Phase 5: organisations and sign-up, single sign-on (OIDC), billing, hosted working databases,
  notifications by e-mail, retention (decision 57) and masking (decision 58).
* The server makes pgv a network service: it needs to be run, backed up (metadata database + object store +
  its encryption key) and updated. A lost server encryption key loses the server's data, as in 4f.

## 6. Working agreement for the overnight run (2026-11-30)
Continue through the parts' gates (you review all parts together); push only `phase-5*` branches, never
`main`; Playwright may download Chromium only; a question only you can answer gets the safest choice
(refuses or changes nothing irreversible), recorded below as "decided overnight, please confirm".

### Decided overnight (approved with Phase 5 on 2026-12-01)
1. **Branch protection is opt-in** (5b): a repository admin protects a branch (`PUT /api/v1/repos/R/protection/B`);
   nothing is protected by default, so the first push to an empty repository works. Protecting `main` by default
   would be the stricter alternative.
2. **One object store for all repositories on a server** (5b): objects are named by the SHA-256 of their content,
   so fetching one needs its name, which you only see in manifests of repositories you may read (or by having
   the content). Per-repository stores would be the stricter alternative, at the cost of no sharing.
3. **Merge-request previews store no conflict details** (5d): only each conflict's kind, table, record identity
   and columns, because details and keys can be row data and the metadata database is not encrypted. Details
   are recomputed when someone with `view_data` asks (`GET .../conflicts`).
4. **Readers may comment on merge requests; only writers (not the author) approve** (5d).
5. **Exit codes keep their old numbers** (5f): 0 ok, 1 refused, 2 damaged data (as since Phase 1), plus **3 for
   merge conflicts**. The design's "2 conflicts, 3 damaged" would have silently changed what existing scripts see.

## As built

**5a (decisions 59-61).** `pgv/server/`: `config.py` (server.toml; passwords in connection strings refused;
plain HTTP refused off 127.0.0.1), `accounts.py` (Argon2id passwords of at least 12 characters; tokens
`pgvt_...` and sessions stored only as SHA-256; permissions read/write/admin + view_data; audit), `app.py`
(FastAPI under `/api/v1`, OpenAPI at `/api/v1/docs`): sign-in/out, me, tokens, users (server admins),
repositories, permissions (repository admins), audit (server admins). Session cookie HttpOnly, SameSite=Lax,
Secure under TLS; every cookie request that changes something needs `X-CSRF-Token`. Same answer for a wrong
username and a wrong password, and the same time (a dummy hash is checked); 10 failed sign-ins in 15 minutes
lock a username for the rest of that window. A repository you may not access answers 404 whether it exists
or not. Disabling a user or changing a password ends their sessions; disabling also revokes their tokens.
The server store is encrypted with the server's key (`PGV_SERVER_ENCRYPTION_KEY_FILE`); a different key is
refused at start-up. Metadata migration v7. CLI: `pgv serve --config`, `pgv server create-admin`. Tests
against a real metadata database, 8 planted bugs (one first missed: the at-rest test only searched raw bytes,
which zlib already hides; it now proves the bytes are not even decompressible and not stored under the
object's own name).

**5b (decision 62).** `https://host/api/v1/repos/NAME` remotes (`pgv/storage/http.py`): an object store and a
metadata adapter over the API, so 4e's push/fetch/clone/partial clone work unchanged; token from `PGV_TOKEN` or
`PGV_TOKEN_FILE`; plain http:// refused except to this machine. Server routes (`pgv/server/transfer.py`): info,
refs, commit ids, batch "which objects are missing", object get/head/put, record commits, move a branch, branch
protection. The server re-hashes every upload, records a commit only when every object it needs is present and its
parents are known, moves a branch only as a fast-forward on its own history, never on a protected branch, and
serves chunks only with `view_data`. The client re-checks every downloaded object. Metadata migration v8 (branch
protection). **Bug found and fixed:** the client took any 404 on an object address for "object missing", so a
permission refusal looked like a missing object. Tests: push/clone/partial clone through the real app, permissions,
protection, interrupted push, forged uploads, incomplete commits, non-fast-forward, a dishonest network flipping a
byte; 9 planted bugs. Honest limit: objects travel one request each (batched only for "which are missing"); fine
for small teams, slow for very large first clones.

**5c (decisions 63, 64).** API (`pgv/server/browse.py`): log (newest first, every ancestor once), commit detail,
diff, compare (merge base, ahead/behind, diff from the merge base), verify. Row values are removed by the server
for readers without `view_data`: changed rows appear by record identity plus the names of the changed columns,
never a value or a key. A commit or branch must belong to the repository named in the URL (the store is shared).
Web UI (`web/`, React 18 + TypeScript + Vite + Mantine 7 + React Router + TanStack Query): sign-in, repositories,
branch history, commit page with its diff, branch comparison; built to `web/dist` and served by the pgv server
itself with a strict Content-Security-Policy (only its own scripts, no framing). The CSRF token lives in the
tab's session storage; the session cookie is HttpOnly. Tests: API tests that request every read endpoint as a
reader without `view_data` and search the answers for planted values and keys; Vitest component tests; a real
browser (Playwright, Chromium) against a real server on real PostgreSQL: browse with values, browse with values
hidden, wrong password. **Bug found by the browser test and fixed:** "Sign out" ended the session on the server
but the page stayed on the signed-in view. 4 planted bugs (the TypeScript code is covered by the component and
browser tests, not by planted bugs, which would need a rebuild per bug).
To build the UI: `cd web; npm install; npm run build` (the server serves it when `web/dist` exists).

**5d (decision 65).** The merger's core is now `merge_heads()` (plan, scratch build, capture, compare-and-swap
publish), used by `pgv merge` and by the server; a server merge gives exactly the content `pgv merge` gives
(tested: same manifest). Merge requests (`pgv/server/merge_requests.py`, metadata migration v9): open, preview
(the real merge in a scratch database on `scratch_dsn`, not published), comments, approvals (writers other than
the author; an approval counts only for the source head it was given on), merge (only when the preview is clean
and fresh and the target's required approvals are met), close. Previews and merges run after the HTTP answer and
record their state; the UI polls. Two requests racing for one branch: the second is told its preview is out of
date. UI: merge-request list and form on the repository page, a request page with preview, blockers,
conflicts (details only with `view_data`), approvals, comments and the actions. Tests: 5 API scenarios on real
PostgreSQL, a browser scenario (open and merge through the UI), 6 planted bugs.

**5e (decision 66).** Engine (`pgv/merge/three_way.py`): `Resolution(choice, values)` per conflict, keyed by
(table, record). modify/modify: ours / theirs (only the CONFLICTING columns come from that side; every other
column merges as usual) / edit (the conflicting columns' final values, PostgreSQL text, NULL allowed; never a
key or foreign-key column). delete/modify, add/add, key collisions: ours / theirs. Dangling references: drop the
referring row, or restore the record it points at (the plan is made again with that delete undone). A
resolution that matches no conflict, or does not fit its conflict, is refused. Edited values are converted to
COPY's exact text and checked by PostgreSQL in the scratch database: a wrong type becomes an "invalid value"
conflict, a broken CHECK a "check failed" conflict, before anything is published. CLI: `pgv merge --resolutions
FILE` (`{"resolutions": [{"table", "record", "choice", "values"?}]}`; conflict messages now show each record's
identity). Server (metadata migration v10): resolutions per merge request; typed values sealed with the server's
key (AES-256-GCM) before they reach the metadata database, shown only with `view_data`, typed only with
`view_data`; any change to a resolution makes the preview out of date. UI: a resolver on the request page (a
choice per conflict, value fields for edit, NULL toggles, the saved resolutions). **Bugs found by the tests and
fixed:** choosing a side for a modify/modify conflict first replaced the whole row (losing the other side's
non-conflicting changes); a "restore" was refused as unused after it had worked. Tests: 8 engine scenarios
(checked by SQL), 3 server scenarios (including: the server's resolved merge equals the local engine's), a
browser scenario (resolve in the browser, preview, merge); 9 planted bugs (one first missed: the stale-preview
check was hidden by conflicts; the test now changes a resolution after a CLEAN preview).

**5f (decision 67).** `pgv --json COMMAND` (status, log, diff, merge, verify, commit, push, fetch): one JSON
document on stdout, errors too; documented with the exit codes in `docs/CLI_JSON.md`. Merge conflicts now exit 3
(`merge`, `merge --dry-run`). `pgv ci-check URL --source B --target main [--summary FILE]` asks the server's new
read-only `merge-check` endpoint (the real merge as a dry run, with the scratch database when configured, nothing
published; conflict details only with `view_data`) and writes a Markdown summary. The GitHub Action
(`integrations/github-action/`) installs pgv and runs exactly that command with the token from the repository's
secrets. Tests: every JSON document against its documented keys, exit codes 0/1/2/3, resolving through
`--resolutions` from the JSON conflict records, the CI check (clean passes, clash fails, no details for a
read-only CI user, nothing published); 7 planted bugs. Not run on GitHub's machines (needs your account and a
reachable server).
