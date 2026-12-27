$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$DbPath = Join-Path $ProjectRoot "data\ui-demo.db"
$Port = 8182
$BaseUrl = "http://127.0.0.1:$Port"
$LogDir = Join-Path $env:LOCALAPPDATA "DocLens"

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$listening = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if (-not $listening) {
    $doclens = (Get-Command doclens.exe -ErrorAction Stop).Source
    Start-Process `
        -FilePath $doclens `
        -ArgumentList @("--db", "`"$DbPath`"", "serve", "--transport", "http", "--host", "127.0.0.1", "--port", "$Port") `
        -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $LogDir "server.out.log") `
        -RedirectStandardError (Join-Path $LogDir "server.err.log")
}

$deadline = (Get-Date).AddSeconds(20)
$ready = $false
do {
    Start-Sleep -Milliseconds 500
    try {
        $health = Invoke-RestMethod "$BaseUrl/health" -TimeoutSec 2
        if ($health.status -eq "ok") {
            $ready = $true
            break
        }
    } catch {
        # Server is still starting.
    }
} while ((Get-Date) -lt $deadline)

if (-not $ready) {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show(
        "DocLens did not start. Check logs in $LogDir.",
        "DocLens",
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Warning
    ) | Out-Null
    exit 1
}

Start-Process "$BaseUrl/"
