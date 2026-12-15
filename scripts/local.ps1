#requires -Version 5.1
param(
    [ValidateSet("run", "test", "seed", "check")]
    [string]$Action = "run",
    [string]$PgBin = "F:\PostgreSQL\bin",
    [int]$Port = 55432,
    [int]$WebPort = 5050
)
$ErrorActionPreference = "Stop"
Push-Location (Split-Path $PSScriptRoot -Parent)
$started = $false
$oldEnv = @{}
foreach ($key in "PGHOST","PGPORT","PGUSER","PGPASSWORD","PGDATABASE","PGCLIENTENCODING","DATABASE_URL","PYTHONUTF8") {
    $oldEnv[$key] = [Environment]::GetEnvironmentVariable($key, "Process")
}
function Invoke-LocalTool([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE" }
}
try {
    $python = ".\.venv\Scripts\python.exe"
    $pgctl = Join-Path $PgBin "pg_ctl.exe"
    $psql = Join-Path $PgBin "psql.exe"
    if (!(Test-Path $python)) { throw "Install .venv first. See README.md." }
    if (!(Test-Path $pgctl)) { throw "Specify PostgreSQL bin path with -PgBin." }
    $env:PGHOST = "127.0.0.1"
    $env:PGPORT = "$Port"
    $env:PGUSER = "postgres"
    $env:PGDATABASE = "newdouban"
    $env:PGCLIENTENCODING = "UTF8"
    $env:PYTHONUTF8 = "1"
    $env:DATABASE_URL = $null
    if (!(Test-Path ".local")) { New-Item -ItemType Directory ".local" | Out-Null }
    if (!(Test-Path ".local/pg/PG_VERSION")) {
        if (!(Test-Path ".local/pw")) {
            Set-Content ".local/pw" ([guid]::NewGuid().ToString("N")) -Encoding ascii
        }
        Invoke-LocalTool (Join-Path $PgBin "initdb.exe") @("-D",".local/pg","-U","postgres","--pwfile=.local/pw","-A","scram-sha-256","--locale=en_US.UTF-8","-E","UTF8")
    }
    $env:PGPASSWORD = Get-Content ".local/pw" -Raw
    $env:PGPASSWORD = $env:PGPASSWORD.Trim()
    & $pgctl -D .local/pg status *> $null
    if ($LASTEXITCODE -eq 0) {
        throw "This project cluster is already running. Stop the previous local.ps1 process first."
    }
    Invoke-LocalTool $pgctl @("-D",".local/pg","-l",".local/server.log","-o","-p $Port -h 127.0.0.1","-w","start")
    $started = $true
    $exists = Invoke-LocalTool $psql @("-XAt","-d","postgres","-c","SELECT 1 FROM pg_database WHERE datname='newdouban'")
    if ($exists -ne "1") {
        Invoke-LocalTool (Join-Path $PgBin "createdb.exe") @("newdouban")
    }
    $schema = Invoke-LocalTool $psql @("-XAt","-c","SELECT to_regclass('public.movies') IS NOT NULL")
    if ($schema -ne "t") {
        Invoke-LocalTool $psql @("-X","-v","ON_ERROR_STOP=1","-f","db/schema.sql")
        Set-Content ".local/seed-pending" "yes"
    }
    if (($Action -eq "seed") -or (Test-Path ".local/seed-pending")) {
        Invoke-LocalTool $python @("-m","scripts.seed")
        if (Test-Path ".local/seed-pending") { Remove-Item -LiteralPath ".local/seed-pending" }
    }
    switch ($Action) {
        "test" { Invoke-LocalTool $python @("-m","pytest","-v","--tb=short","--no-header") }
        "check" { Invoke-LocalTool $psql @("-X","-v","ON_ERROR_STOP=1","-f","db/check.sql") }
        "run" { Invoke-LocalTool $python @("-m","flask","--app","app","run","--no-reload","--host=127.0.0.1","--port=$WebPort") }
    }
} finally {
    if ($started) { & $pgctl -D .local/pg -w stop }
    foreach ($key in $oldEnv.Keys) {
        [Environment]::SetEnvironmentVariable($key, $oldEnv[$key], "Process")
    }
    Pop-Location
}
