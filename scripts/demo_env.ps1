<#
.SYNOPSIS
  Prepare THIS PowerShell window for the hands-on tour (docs/HANDS_ON.md). Dot-source it:

      . .\scripts\demo_env.ps1            # you, in demo\you
      . .\scripts\demo_env.ps1 -Person bob  # Bob, in demo\bob

  Sets, for this window only: the password of the test login (taken from PGV_TEST_DSN, never written
  anywhere), PGV_SERVER_DSN, PGV_META_DSN, the project's virtual environment on PATH, and a helper
  `Invoke-Sql <database> "<sql>"` that runs SQL with psql inside the pgv-test container.
#>
param([ValidateSet("you", "bob")] [string]$Person = "you")

if (-not $env:PGV_TEST_DSN) { throw "PGV_TEST_DSN is not set: run scripts\setup_test_postgres.ps1 -Docker first" }
$u = [uri]$env:PGV_TEST_DSN
$user, $pass = $u.UserInfo.Split(":", 2)
$hostPort = "$($u.Host):$($u.Port)"
$env:PGPASSWORD = [uri]::UnescapeDataString($pass)          # this window only
$env:PGV_SERVER_DSN = "postgresql://$user@$hostPort/pgv_demo_shop"
$meta = if ($Person -eq "bob") { "pgv_demo_bob_meta" } else { "pgv_demo_meta" }
$env:PGV_META_DSN = "postgresql://$user@$hostPort/$meta"
$global:DemoUser = $user
$global:DemoHostPort = $hostPort

$root = Split-Path $PSScriptRoot -Parent
$venv = Join-Path $root ".venv\Scripts"
if (($env:Path -split ";") -notcontains $venv) { $env:Path = "$venv;$env:Path" }

function global:Invoke-Sql([string]$Db, [string]$Query) {
    # -e PGPASSWORD (no value) hands this window's PGPASSWORD to psql inside the container
    docker exec -e PGPASSWORD pgv-test psql -h 127.0.0.1 -U $global:DemoUser -d $Db -c $Query
}

$folder = Join-Path $root "demo\$Person"
if (Test-Path $folder) { Set-Location $folder }
Write-Host "ready as '$Person' in $(Get-Location): pgv on PATH, PGV_META_DSN -> $meta, Invoke-Sql available"
