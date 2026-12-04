<#
.SYNOPSIS
  (Re)create a fresh Pagila database on the trial server, for trying pgv on a realistic database.

.DESCRIPTION
  Trial server: Docker container `pgv-trial` (pgvector/pgvector:pg18, PostgreSQL 18 + pgvector) on
  127.0.0.1:55433. `pgv` is its setup-only superuser; pgv itself logs in as the ORDINARY role
  `pgv_app`, which owns the Pagila tables (like an application that owns its database).

      .\scripts\trial\reset_pagila.ps1                # drop and reload the database `pagila`
      .\scripts\trial\reset_pagila.ps1 -Name pagila2  # a second, independent copy
      .\scripts\trial\reset_pagila.ps1 -Name pagila2 -CompletePaymentKeys   # the copy used after finding T10

  Pagila (PostgreSQL licence) comes from github.com/devrimgunduz/pagila; the two SQL files are expected
  in -Source. They are loaded unchanged except for two kinds of line a non-superuser cannot run:
  `ALTER ... OWNER TO postgres` (the tables belong to pgv_app instead) and the extension statements
  (the superuser installs pgvector first).

  -CompletePaymentKeys (trial finding T10, user's choice 2026-12-04): Pagila defines payment's three
  foreign keys (customer, rental, staff) on only 6 of its 55 partitions. This adds the same three keys,
  named the way Pagila names them, to every partition that lacks them. PostgreSQL checks every existing
  row while adding them, so the load fails if Pagila's own data breaks one. The result is NOT
  unchanged Pagila: use it under a different name (pagila2) and say so in the trial notes.
#>
param(
    [string]$Name = "pagila",
    [string]$Source = "D:\DEV\Web Development\Downloads\pagila",
    [string]$Container = "pgv-trial",
    [int]$Port = 55433,
    [switch]$CompletePaymentKeys
)
$ErrorActionPreference = "Stop"

$exists = docker ps -a --filter "name=^$Container$" --format '{{.Names}}'
if (-not $exists) {
    docker run -d --name $Container -e POSTGRES_USER=pgv -e POSTGRES_PASSWORD=pgv `
        -p "127.0.0.1:${Port}:5432" pgvector/pgvector:pg18 | Out-Null
} else {
    docker start $Container | Out-Null
}
foreach ($i in 1..40) {
    docker exec $Container pg_isready -U pgv -q *> $null
    if ($LASTEXITCODE -eq 0) { break }
    Start-Sleep -Seconds 1
}

function Invoke-Super([string]$Sql, [string]$Db = "postgres") {
    $Sql | docker exec -i $Container psql -U pgv -d $Db -v ON_ERROR_STOP=1 -q
    if ($LASTEXITCODE -ne 0) { throw "superuser step failed: $Sql" }
}

Invoke-Super "SELECT 'CREATE ROLE pgv_app LOGIN CREATEDB PASSWORD ''pgv_app''' WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pgv_app')\gexec"
Invoke-Super "DROP DATABASE IF EXISTS $Name WITH (FORCE);"
Invoke-Super "CREATE DATABASE $Name OWNER pgv_app;"
Invoke-Super "CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public; GRANT CREATE ON SCHEMA public TO pgv_app;" $Name

$schema = Get-Content (Join-Path $Source "pagila-schema.sql") |
    Where-Object { $_ -notmatch 'OWNER TO postgres;$' -and $_ -notmatch '^(CREATE EXTENSION|COMMENT ON EXTENSION)' }
Write-Host "Loading the schema as pgv_app ..."
($schema -join "`n") | docker exec -i -e PGPASSWORD=pgv_app $Container psql -h 127.0.0.1 -U pgv_app -d $Name -v ON_ERROR_STOP=1 -q
if ($LASTEXITCODE -ne 0) { throw "loading the Pagila schema failed" }
Write-Host "Loading the data as pgv_app ..."
Get-Content (Join-Path $Source "pagila-data.sql") -Raw |
    docker exec -i -e PGPASSWORD=pgv_app $Container psql -h 127.0.0.1 -U pgv_app -d $Name -v ON_ERROR_STOP=1 -q
if ($LASTEXITCODE -ne 0) { throw "loading the Pagila data failed" }
if ($CompletePaymentKeys) {
    Write-Host "Adding payment's three foreign keys to every partition that lacks them (finding T10) ..."
    $complete = @'
DO $$
DECLARE part regclass; col text; ref text;
BEGIN
  FOR part IN SELECT inhrelid::regclass FROM pg_inherits WHERE inhparent = 'payment'::regclass ORDER BY 1::text LOOP
    FOREACH col IN ARRAY ARRAY['customer_id', 'rental_id', 'staff_id'] LOOP
      ref := split_part(col, '_id', 1);
      IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = part AND contype = 'f'
                     AND pg_get_constraintdef(oid) = format('FOREIGN KEY (%s) REFERENCES %s(%s)', col, ref, col)) THEN
        EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I FOREIGN KEY (%I) REFERENCES %I(%I)',
                       part, part::text || '_' || col || '_fkey', col, ref, col);
      END IF;
    END LOOP;
  END LOOP;
END $$;
'@
    $complete | docker exec -i -e PGPASSWORD=pgv_app $Container psql -h 127.0.0.1 -U pgv_app -d $Name -v ON_ERROR_STOP=1 -q
    if ($LASTEXITCODE -ne 0) { throw "adding payment's foreign keys failed (Pagila's data breaks one of them?)" }
}
docker exec -e PGPASSWORD=pgv_app $Container psql -h 127.0.0.1 -U pgv_app -d $Name -Atc `
    "SELECT 'ready: ' || count(*) || ' tables' FROM pg_tables WHERE schemaname = 'public'"
Write-Host "Connect with: postgresql://pgv_app@127.0.0.1:$Port/$Name  (password in PGPASSWORD, never in pgv)"
