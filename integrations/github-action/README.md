# pgv merge check (GitHub Action)

Fails a pull request's check when its database branch would not merge cleanly on your pgv team server.
It asks the server (read-only: the real merge as a dry run, nothing published) and writes a summary
(changed tables, conflicts) to the job.

```yaml
on: pull_request
jobs:
  database:
    runs-on: ubuntu-latest
    steps:
      - uses: YOUR-ORG/DB-Versioning/integrations/github-action@main
        with:
          repository-url: https://pgv.example.com/api/v1/repos/shop
          source: ${{ github.head_ref }}
          token: ${{ secrets.PGV_TOKEN }}
```

* The token needs `read` on the repository; conflict details (which can contain row values) are shown only
  if the token's user has `view_data` — usually a CI user should NOT have it.
* The same check runs anywhere: `PGV_TOKEN=... pgv ci-check URL --source feature --target main`
  (exit 0 clean, 3 conflicts, 1 refused; see docs/CLI_JSON.md).
* Tested locally (tests/integration/test_ci_check.py) by running exactly the command the action runs against
  a real pgv server; it has not been run on GitHub's machines (that needs your GitHub account and a reachable
  server).
