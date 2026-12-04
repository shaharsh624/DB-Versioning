<#
.SYNOPSIS
  Run pgv's test suite and planted-bug check on PostgreSQL 16 AND 18, then print one summary (Phase 6a, T9).

.DESCRIPTION
  PostgreSQL 18 changed catalogs pgv reads (Pagila trial T2, T3), so every change must be tested on both
  versions. This script starts the two Docker containers if needed and runs, for each server in turn:

    1. the whole pytest suite                      (PGV_TEST_DSN pointing at that server)
    2. scripts/mutation_check.py (planted bugs)    (unless -SkipMutations)

  Servers (the defaults match this machine's setup):
    16: container pgv-test  (scripts/setup_test_postgres.ps1 -Docker), 127.0.0.1:55432
    18: container pgv-trial (scripts/trial/reset_pagila.ps1, PostgreSQL 18 + pgvector), 127.0.0.1:55433
  Both use the ordinary login pgv_app; the superuser login is only for test setup, as always.

  The environment variables it sets live only inside this script's run; your terminal keeps its own.

    .\scripts\test_matrix.ps1                       # everything (takes a while)
    .\scripts\test_matrix.ps1 -SkipMutations        # tests only
    .\scripts\test_matrix.ps1 -Only 18 -PytestArgs "tests/integration/test_pg18.py"
#>
param(
    [switch]$SkipMutations,
    [switch]$SkipBrowser,                 # leave out the web browser tests (they do not depend on the server)
    [ValidateSet("16", "18", "both")][string]$Only = "both",
    [string]$PytestArgs = ""
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Py = Join-Path $Root ".venv\Scripts\python.exe"
# full output of every run is kept here, so a failure can be read without running everything again
$LogDir = Join-Path $env:TEMP "pgv-test-matrix"
New-Item -ItemType Directory -Force $LogDir | Out-Null

$Servers = @(
    @{ Major = "16"; Container = "pgv-test";  Port = 55432; Super = "pgv:pgv" },
    @{ Major = "18"; Container = "pgv-trial"; Port = 55433; Super = "pgv:pgv" }
) | Where-Object { $Only -eq "both" -or $_.Major -eq $Only }

docker version --format '{{.Server.Version}}' *> $null
if ($LASTEXITCODE -ne 0) { throw "Docker Desktop is not running. Start it and try again." }

$saved = @{ DSN = $env:PGV_TEST_DSN; SUPER = $env:PGV_TEST_SUPERUSER_DSN }
$results = @()
try {
    foreach ($s in $Servers) {
        $running = docker ps --filter "name=^$($s.Container)$" --format '{{.Names}}'
        if (-not $running) {
            $exists = docker ps -a --filter "name=^$($s.Container)$" --format '{{.Names}}'
            if (-not $exists) { throw "container $($s.Container) does not exist (see this script's help)" }
            docker start $s.Container | Out-Null
        }
        $env:PGV_TEST_DSN = "postgresql://pgv_app:pgv_app@127.0.0.1:$($s.Port)/postgres"
        $env:PGV_TEST_SUPERUSER_DSN = "postgresql://$($s.Super)@127.0.0.1:$($s.Port)/postgres"
        $ready = $false
        for ($i = 0; $i -lt 30 -and -not $ready; $i++) {
            & $Py -c "import psycopg,os; psycopg.connect(os.environ['PGV_TEST_DSN'], connect_timeout=3).close()" 2>$null
            if ($LASTEXITCODE -eq 0) { $ready = $true } else { Start-Sleep 2 }
        }
        if (-not $ready) { throw "PostgreSQL $($s.Major) on port $($s.Port) does not accept connections" }
        $version = & $Py -c "import psycopg,os; print(psycopg.connect(os.environ['PGV_TEST_DSN']).execute('SHOW server_version').fetchone()[0])"

        Write-Host "`n=== PostgreSQL $version (port $($s.Port)): test suite ===" -ForegroundColor Cyan
        $args_ = @("-m", "pytest", "-q", "-rfE", "-p", "no:cacheprovider")
        if ($SkipBrowser) { $args_ += "--ignore=tests/integration/test_web_e2e.py" }
        if ($PytestArgs) { $args_ += $PytestArgs.Split(" ", [StringSplitOptions]::RemoveEmptyEntries) }
        Push-Location $Root
        try {
            & $Py @args_ 2>&1 | Tee-Object -Variable lines | ForEach-Object { $_ }
            $testsCode = $LASTEXITCODE
            $testsLine = ($lines | Where-Object { "$_" -match '(passed|failed|error)' } | Select-Object -Last 1)
            $lines | Out-File (Join-Path $LogDir "pytest-$($s.Major).log") -Encoding utf8
            $bad = @($lines | Where-Object { "$_" -match '^(FAILED|ERROR) ' })
            $mutCode = $null; $mutLine = "skipped"
            if (-not $SkipMutations) {
                Write-Host "`n=== PostgreSQL $version : planted bugs ===" -ForegroundColor Cyan
                & $Py scripts/mutation_check.py 2>&1 | Tee-Object -Variable mlines | ForEach-Object { $_ }
                $mutCode = $LASTEXITCODE
                $mutLine = ($mlines | Select-Object -Last 1)
                $mlines | Out-File (Join-Path $LogDir "mutants-$($s.Major).log") -Encoding utf8
                $bad += @($mlines | Where-Object { "$_" -match '^(MISSED|SETUP ERROR)' })
            }
        } finally { Pop-Location }
        $results += [pscustomobject]@{
            Server = "PostgreSQL $version"; Tests = "$testsLine".Trim(); TestsOk = ($testsCode -eq 0)
            Mutants = "$mutLine".Trim(); MutantsOk = ($SkipMutations -or $mutCode -eq 0); Bad = $bad
        }
    }
} finally {
    $env:PGV_TEST_DSN = $saved.DSN; $env:PGV_TEST_SUPERUSER_DSN = $saved.SUPER
}

Write-Host "`n=== Summary ===" -ForegroundColor Cyan
foreach ($r in $results) {
    $mark = if ($r.TestsOk -and $r.MutantsOk) { "OK  " } else { "FAIL" }
    Write-Host "$mark $($r.Server)`n     tests:   $($r.Tests)`n     planted: $($r.Mutants)"
    foreach ($b in $r.Bad) { Write-Host "       $b" }
}
Write-Host "Full logs: $LogDir"
if ($results | Where-Object { -not ($_.TestsOk -and $_.MutantsOk) }) { exit 1 }
exit 0
