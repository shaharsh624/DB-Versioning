<#
.SYNOPSIS
  Prepare a PostgreSQL server for pgv's integration tests on Windows.

.DESCRIPTION
  The tests need a server where one login can CREATE DATABASE (each test makes
  throw-away databases and drops them afterwards). This script creates a
  dedicated test login `pgv` (password `pgv`) that may create databases but is
  NOT a superuser, and stores PGV_TEST_DSN in your user environment.

  Two ways to get a server:

    Local install (default): uses the PostgreSQL service already installed on
    this machine. psql asks for the password of the `postgres` admin account
    once, in this terminal; the script never sees or stores it.

        .\scripts\setup_test_postgres.ps1

    Docker Desktop: starts a disposable postgres:16 container named pgv-test on
    port 55432 (an unusual port, so it cannot clash with a local service on
    5432 or other containers).

        .\scripts\setup_test_postgres.ps1 -Docker

  Run it again at any time: every step checks before it changes anything.
#>
param(
    [switch]$Docker,
    [string]$PgBin = "C:\Program Files\PostgreSQL\16\bin",
    [string]$AdminUser = "postgres",
    [int]$Port = 0
)
$ErrorActionPreference = "Stop"

if ($Docker) {
    if ($Port -eq 0) { $Port = 55432 }
    docker version --format '{{.Server.Version}}' *> $null
    if ($LASTEXITCODE -ne 0) { throw "Docker Desktop is not running. Start it and try again." }
    $exists = docker ps -a --filter "name=^pgv-test$" --format '{{.Names}}'
    if (-not $exists) {
        docker run -d --name pgv-test -e POSTGRES_USER=pgv -e POSTGRES_PASSWORD=pgv `
            -p "127.0.0.1:${Port}:5432" postgres:16 | Out-Null
        if ($LASTEXITCODE -ne 0) {
            docker rm -f pgv-test *> $null   # do not leave a half-created container behind
            throw "docker run failed (is port $Port in use? pass -Port <free port>)."
        }
    } else {
        docker start pgv-test | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "docker start pgv-test failed (see: docker logs pgv-test)." }
        $Port = [int]((docker port pgv-test 5432/tcp | Select-Object -First 1) -split ':')[-1]
    }
    Write-Host "Waiting for the container to accept connections..."
    for ($i = 0; $i -lt 30; $i++) {
        docker exec pgv-test pg_isready -U pgv *> $null
        if ($LASTEXITCODE -eq 0) { break }
        Start-Sleep -Seconds 1
    }
    if ($LASTEXITCODE -ne 0) { throw "Container did not become ready in 30 s (see: docker logs pgv-test)" }
    # The image makes its first user (pgv) a SUPERUSER. Tests must prove pgv works without that
    # (decision 41), so they use an ordinary login; pgv stays available only for setup steps that
    # genuinely need a superuser (PGV_TEST_SUPERUSER_DSN).
    $create = "SELECT 'CREATE ROLE pgv_app LOGIN CREATEDB PASSWORD ''pgv_app''' " +
              "WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pgv_app')\gexec"
    $create | docker exec -i pgv-test psql -U pgv -d postgres -v ON_ERROR_STOP=1 -q
    if ($LASTEXITCODE -ne 0) { throw "Creating the pgv_app role failed (psql exit code $LASTEXITCODE)." }
    $user = "pgv_app"; $password = "pgv_app"
    $super = "postgresql://pgv:pgv@127.0.0.1:$Port/postgres"
    [Environment]::SetEnvironmentVariable("PGV_TEST_SUPERUSER_DSN", $super, "User")
    $env:PGV_TEST_SUPERUSER_DSN = $super
    Write-Host "PGV_TEST_SUPERUSER_DSN=$($super -replace ':[^:@/]+@', ':***@') saved (setup steps only)."
} else {
    $user = "pgv"; $password = "pgv"
    if ($Port -eq 0) { $Port = 5432 }
    $psql = Join-Path $PgBin "psql.exe"
    if (-not (Test-Path $psql)) { throw "psql.exe not found in $PgBin; pass -PgBin <folder>." }
    # Creates the role only if it is missing; CREATEDB is all the tests need.
    $sqlText = @'
SELECT 'CREATE ROLE pgv LOGIN CREATEDB PASSWORD ''pgv'''
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'pgv')
\gexec
'@
    Write-Host "psql will ask for the password of the '$AdminUser' account (typed here, not stored)."
    $sqlText | & $psql -h localhost -p $Port -U $AdminUser -d postgres -v ON_ERROR_STOP=1 -q
    if ($LASTEXITCODE -ne 0) { throw "Creating the pgv role failed (psql exit code $LASTEXITCODE)." }
}

# 127.0.0.1, not "localhost": on Windows "localhost" tries IPv6 (::1) first, and
# Docker Desktop's relay accepts that connection and then never answers, so
# every connection hangs (measured: 0.04 s via 127.0.0.1, 5 s+ via localhost).
$dsn = "postgresql://${user}:${password}@127.0.0.1:$Port/postgres"
[Environment]::SetEnvironmentVariable("PGV_TEST_DSN", $dsn, "User")
$env:PGV_TEST_DSN = $dsn
Write-Host "PGV_TEST_DSN=$($dsn -replace ':[^:@/]+@', ':***@') saved to your user environment."
Write-Host "Open a NEW terminal (or restart the app) so other programs see it, then run: python -m pytest"
