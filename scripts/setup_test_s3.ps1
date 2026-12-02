<#
.SYNOPSIS
  Start a local S3-compatible server (SeaweedFS) for pgv's S3 remote tests on Windows.

.DESCRIPTION
  pgv's S3 object store is tested against a REAL S3-compatible server, not a mock (decision 51).
  MinIO's free edition was archived in April 2026, so the project uses SeaweedFS (Apache 2.0, free,
  no account needed).

  Dot-source it, so the test settings land in THIS terminal:

      . .\scripts\setup_test_s3.ps1
      .venv\Scripts\python.exe -m pytest tests/integration/test_remote.py
      .venv\Scripts\python.exe scripts/mutation_check.py -k s3

  What it does (each step is skipped when already done):
    1. downloads the pinned SeaweedFS release for Windows from GitHub and checks its published MD5;
    2. writes a test-only access key with a random secret to <Dir>\s3.json (outside the repository);
    3. starts `weed.exe server -s3` bound to 127.0.0.1 only (S3 on port 8333), logging to <Dir>\server.log;
    4. creates the bucket `pgv-test`;
    5. sets PGV_TEST_S3, AWS_ENDPOINT_URL, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY, AWS_DEFAULT_REGION
       for this terminal only (nothing is stored in your user environment, nothing is printed).

  Stop the server with:  Stop-Process -Name weed
#>
param(
    [string]$Dir = "D:\seaweedfs",
    [string]$Version = "4.56",
    [string]$Bucket = "pgv-test"
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
$weed = Join-Path $Dir "bin\weed.exe"
$config = Join-Path $Dir "s3.json"
New-Item -ItemType Directory -Force (Join-Path $Dir "data"), (Join-Path $Dir "dl") | Out-Null

# 1. download and check
if (-not (Test-Path $weed)) {
    $base = "https://github.com/seaweedfs/seaweedfs/releases/download/$Version/windows_amd64.zip"
    $zip = Join-Path $Dir "dl\windows_amd64.zip"
    Write-Host "Downloading SeaweedFS $Version ..."
    Invoke-WebRequest $base -OutFile $zip
    $expected = ((Invoke-WebRequest "$base.md5").Content -split '\s+')[0].Trim().ToLower()
    $actual = (Get-FileHash $zip -Algorithm MD5).Hash.ToLower()
    if ($actual -ne $expected) { throw "checksum mismatch for $zip (expected $expected, got $actual)" }
    Expand-Archive $zip -DestinationPath (Join-Path $Dir "bin") -Force
}

# 2. test-only credentials (random secret, kept outside the repository)
if (-not (Test-Path $config)) {
    $secret = & $python -c "import secrets; print(secrets.token_hex(20))"
    $doc = @{ identities = @(@{ name = "pgvtest"; credentials = @(@{ accessKey = "pgvtest"; secretKey = $secret });
                                actions = @("Admin", "Read", "Write", "List", "Tagging") }) }
    $doc | ConvertTo-Json -Depth 5 | Set-Content -Encoding utf8 $config
}
$secret = (Get-Content $config -Raw | ConvertFrom-Json).identities[0].credentials[0].secretKey

# 3. start the server (localhost only)
$listening = Get-NetTCPConnection -LocalPort 8333 -State Listen -ErrorAction SilentlyContinue
if (-not $listening) {
    Write-Host "Starting SeaweedFS (S3 on 127.0.0.1:8333) ..."
    Start-Process $weed -WindowStyle Hidden -RedirectStandardError (Join-Path $Dir "server.log") `
        -ArgumentList "server", "-dir=$Dir\data", "-ip=127.0.0.1", "-ip.bind=127.0.0.1", "-s3", "-s3.config=$config"
    foreach ($i in 1..60) {
        if (Get-NetTCPConnection -LocalPort 8333 -State Listen -ErrorAction SilentlyContinue) { break }
        Start-Sleep -Seconds 1
    }
}

# 5. settings for this terminal
$env:PGV_TEST_S3 = "s3://$Bucket"
$env:AWS_ENDPOINT_URL = "http://127.0.0.1:8333"
$env:AWS_ACCESS_KEY_ID = "pgvtest"
$env:AWS_SECRET_ACCESS_KEY = $secret
$env:AWS_DEFAULT_REGION = "us-east-1"

# 4. the bucket (S3 may take a few seconds after the port opens)
foreach ($i in 1..30) {
    & $python -c @"
import boto3, sys
s = boto3.client('s3')
names = [b['Name'] for b in s.list_buckets()['Buckets']]
if '$Bucket' not in names:
    s.create_bucket(Bucket='$Bucket')
"@ 2>$null
    if ($LASTEXITCODE -eq 0) { Write-Host "S3 test server ready: bucket $Bucket at $env:AWS_ENDPOINT_URL"; return }
    Start-Sleep -Seconds 1
}
throw "SeaweedFS did not become ready; see $Dir\server.log"
