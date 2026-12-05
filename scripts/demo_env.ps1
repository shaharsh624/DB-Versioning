<#
.SYNOPSIS
  Prepare THIS PowerShell window for the hands-on tour (docs/HANDS_ON.md). Dot-source it:

      . .\scripts\demo_env.ps1                  # you, in demo\you
      . .\scripts\demo_env.ps1 -Person bob      # Bob, in demo\bob
      . .\scripts\demo_env.ps1 -Person server   # the team server's window, in demo\server

  Sets, for this window only: the password of the test login (taken from PGV_TEST_DSN, never written
  anywhere), PGV_SERVER_DSN, PGV_META_DSN, the server's key file, the project's virtual environment on
  PATH, and these helpers:

    Invoke-Sql <database> "<sql>"       run SQL with psql inside the pgv-test container
    Connect-DemoServer [-User admin]    sign in to the team server's API (asks for the password)
    Invoke-DemoApi <METHOD> <path> [@{body}]   call the API as the signed-in user (for the admin steps
                                        the web UI has no screens for: repositories, users, permissions,
                                        branch protection)
    New-DemoToken                       make an access token for the command line, for this window only
#>
param([ValidateSet("you", "bob", "server")] [string]$Person = "you")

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
$global:DemoServerUrl = "http://127.0.0.1:8470"

$root = Split-Path $PSScriptRoot -Parent
$venv = Join-Path $root ".venv\Scripts"
if (($env:Path -split ";") -notcontains $venv) { $env:Path = "$venv;$env:Path" }
$env:PGV_SERVER_ENCRYPTION_KEY_FILE = Join-Path $root "demo\server\server.key"   # used by the server only

function global:Invoke-Sql([string]$Db, [string]$Query) {
    # -e PGPASSWORD (no value) hands this window's PGPASSWORD to psql inside the container
    docker exec -e PGPASSWORD pgv-test psql -h 127.0.0.1 -U $global:DemoUser -d $Db -c $Query
}

function global:Connect-DemoServer([string]$User = "admin", [pscredential]$Credential) {
    if (-not $Credential) { $Credential = Get-Credential -UserName $User -Message "pgv server sign-in" }
    $body = @{ username = $Credential.UserName; password = $Credential.GetNetworkCredential().Password } | ConvertTo-Json
    try {
        $r = Invoke-RestMethod -Method Post "$global:DemoServerUrl/api/v1/session" -ContentType application/json `
            -Body $body -SessionVariable s -ErrorAction Stop
    } catch {
        if (-not $_.Exception.Response) {       # no answer at all (an HTTP error such as 401 carries a response)
            throw "no pgv server answers at $($global:DemoServerUrl): start it in the server window (docs/HANDS_ON.md, " +
                  "0.2: . .\scripts\demo_env.ps1 -Person server, then pgv serve --config server.toml) and keep that window open"
        }
        $msg = try { ($_.ErrorDetails.Message | ConvertFrom-Json).error } catch { $_.ErrorDetails.Message }
        throw "sign-in failed: $msg"
    }
    $global:DemoSession = $s
    $global:DemoCsrf = $r.csrf_token        # the server wants it back on every change (protects against forged requests)
    "signed in as $($r.username)$(if ($r.is_admin) { ' (server administrator)' })"
}

function global:Invoke-DemoApi([string]$Method, [string]$Path, [hashtable]$Body) {
    if (-not $global:DemoSession) { throw "run Connect-DemoServer first" }
    $req = @{ Method = $Method; Uri = "$global:DemoServerUrl/api/v1$Path"; WebSession = $global:DemoSession
               Headers = @{ "X-CSRF-Token" = $global:DemoCsrf }; ContentType = "application/json" }
    if ($Body) { $req.Body = $Body | ConvertTo-Json }
    Invoke-RestMethod @req
}

function global:New-DemoToken([string]$Name = "demo $(Get-Date -Format s)") {
    $t = Invoke-DemoApi POST /tokens @{ name = $Name; expires_days = 30 }
    $env:PGV_TOKEN = $t.token               # this window only; the server keeps just a hash of it
    "token '$Name' made (id $($t.id)); pgv commands in this window now use it"
}

$folder = Join-Path $root "demo\$Person"
if (Test-Path $folder) { Set-Location $folder }
Write-Host "ready as '$Person' in $(Get-Location): pgv on PATH, PGV_META_DSN -> $meta, helpers loaded"
