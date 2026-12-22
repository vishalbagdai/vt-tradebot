<#
.SYNOPSIS
    Creates or updates the system-level (Machine) environment variables this application reads.

.DESCRIPTION
    Prompts for each variable. Press Enter to keep the current value, or type '-' to clear it.
    Secrets are read without echoing and are never written to disk or printed.
    Values are stored at Machine scope (same as `setx /M`), so the script needs Administrator rights;
    it relaunches itself elevated if needed. Open a new terminal / restart VS Code afterwards.

    Note: CBOE, AlphaQuery, FINRA and Yahoo Finance need no credentials, so they have no variables here.

.PARAMETER Only
    Limit to groups: Tastytrade, MarketData, Slack.

.EXAMPLE
    .\scripts\set_env_vars.ps1
.EXAMPLE
    .\scripts\set_env_vars.ps1 -Only Slack
#>
[CmdletBinding()]
param(
    [ValidateSet('Tastytrade', 'MarketData', 'Slack')]
    [string[]]$Only
)

$ErrorActionPreference = 'Stop'
$Scope = 'Machine'

# Relaunch elevated if not running as Administrator (Machine scope requires it).
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
         ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    Write-Host "Administrator rights are needed for system-level variables; relaunching elevated..." -ForegroundColor Yellow
    $argList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-NoExit', '-File', "`"$PSCommandPath`"")
    if ($Only) { $argList += @('-Only', ($Only -join ',')) }
    Start-Process -FilePath 'powershell.exe' -Verb RunAs -ArgumentList $argList
    return
}

# Name, Group, Secret, Required (config.py raises at import when blank), Description
$vars = @(
    # --- Tastytrade (config.py, tasty_trading.py) ---
    @{ N = 'TASTY_CLIENT_ID';       G = 'Tastytrade'; S = $false; R = $true;  T = 'OAuth client id' }
    @{ N = 'TASTY_CLIENT_SECRET';   G = 'Tastytrade'; S = $true;  R = $true;  T = 'OAuth client secret' }
    @{ N = 'TASTY_REFRESH_TOKEN';   G = 'Tastytrade'; S = $true;  R = $true;  T = 'OAuth refresh token' }
    @{ N = 'TASTY_USERNAME';        G = 'Tastytrade'; S = $false; R = $false; T = 'Legacy login (used only when OAuth values are blank)' }
    @{ N = 'TASTY_PASSWORD';        G = 'Tastytrade'; S = $true;  R = $false; T = 'Legacy login password' }
    @{ N = 'TASTY_ACCOUNT';         G = 'Tastytrade'; S = $false; R = $false; T = 'Account number (blank = first margin account)' }

    # --- Market data ---
    @{ N = 'FINNHUB_API_KEY';       G = 'MarketData'; S = $true;  R = $true;  T = 'Finnhub key (https://finnhub.io/dashboard)' }

    # --- Slack ---
    @{ N = 'SLACK_WEBHOOK';         G = 'Slack'; S = $true;  R = $false; T = 'Incoming Webhook URL for trade notifications' }
    @{ N = 'SLACK_BOT_TOKEN';       G = 'Slack'; S = $true;  R = $true;  T = 'Bot User OAuth Token (xoxb-...)' }
    @{ N = 'SLACK_APP_TOKEN';       G = 'Slack'; S = $true;  R = $true;  T = 'App-level token, Socket Mode (xapp-...)' }
    @{ N = 'SLACK_ALLOWED_USERS';   G = 'Slack'; S = $false; R = $true;  T = 'Comma-separated member IDs allowed to send commands' }
    @{ N = 'SLACK_COMMAND_CHANNEL'; G = 'Slack'; S = $false; R = $false; T = 'Channel ID to accept commands from (blank = any)' }
)

if ($Only) { $vars = $vars | Where-Object { $Only -contains $_.G } }

function Read-Secret([string]$prompt) {
    $secure = Read-Host -Prompt $prompt -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}

$changed = 0
$missingRequired = @()

Write-Host "Setting SYSTEM (Machine) environment variables. Enter = keep current, '-' = clear." -ForegroundColor Cyan

$group = ''
foreach ($v in $vars) {
    if ($v.G -ne $group) { $group = $v.G; Write-Host "`n== $group ==" -ForegroundColor Yellow }

    $current = [Environment]::GetEnvironmentVariable($v.N, $Scope)
    $shown = if ($current) { if ($v.S) { '(set, hidden)' } else { $current } } else { '' }
    $req = if ($v.R) { ' *required*' } else { '' }
    Write-Host "  $($v.N)$req - $($v.T)" -ForegroundColor DarkGray
    $prompt = "  $($v.N) [$shown]"

    $answer = if ($v.S) { Read-Secret $prompt } else { Read-Host -Prompt $prompt }

    if ($answer -eq '-') {
        [Environment]::SetEnvironmentVariable($v.N, $null, $Scope)
        Remove-Item -Path "Env:$($v.N)" -ErrorAction SilentlyContinue
        $changed++
        Write-Host "    cleared" -ForegroundColor DarkYellow
        if ($v.R) { $missingRequired += $v.N }
        continue
    }

    if ([string]::IsNullOrEmpty($answer)) {
        if (-not $current -and $v.R) { $missingRequired += $v.N }
        continue
    }

    $value = $answer.Trim()
    [Environment]::SetEnvironmentVariable($v.N, $value, $Scope)
    Set-Item -Path "Env:$($v.N)" -Value $value
    $changed++
}

Write-Host "`n$changed variable(s) updated at SYSTEM scope." -ForegroundColor Green
if ($missingRequired) {
    Write-Host "Still blank but required by config.py (the app will refuse to start): $($missingRequired -join ', ')" -ForegroundColor Red
}
Write-Host "Open a new terminal (or restart VS Code) so other processes pick up the changes."
