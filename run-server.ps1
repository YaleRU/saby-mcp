#Requires -Version 7
<#
.SYNOPSIS
  Load .env next to this script and start the Saby tasks MCP server.

.DESCRIPTION
  Existing process environment variables win over .env. The password and the
  HTTP token are not printed. HTTP mode checks that SABY_MCP_TOKEN is at least
  32 characters before uv starts.

.EXAMPLE
  pwsh -File .\run-server.ps1

.EXAMPLE
  pwsh -File .\run-server.ps1 -Transport http -Port 8765
#>
[CmdletBinding()]
param(
    [ValidateSet("stdio", "http")]
    [string]$Transport,
    [int]$Port = 0
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
Set-Location -LiteralPath $PSScriptRoot

function Import-DotEnv {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        return
    }
    foreach ($raw in Get-Content -LiteralPath $Path -Encoding utf8) {
        $line = $raw.Trim()
        if (-not $line -or $line.StartsWith("#")) {
            continue
        }
        if ($line.StartsWith("export ")) {
            $line = $line.Substring(7).Trim()
        }
        $eq = $line.IndexOf("=")
        if ($eq -lt 1) {
            continue
        }
        $name = $line.Substring(0, $eq).Trim()
        if ($name -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') {
            continue
        }
        $value = $line.Substring($eq + 1).Trim()
        $quoted = $value.Length -ge 2 -and (
            ($value.StartsWith('"') -and $value.EndsWith('"')) -or
            ($value.StartsWith("'") -and $value.EndsWith("'"))
        )
        if ($quoted) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        $current = [Environment]::GetEnvironmentVariable($name, "Process")
        if (-not [string]::IsNullOrEmpty($current)) {
            continue
        }
        Set-Item -Path "Env:$name" -Value $value
    }
}

Import-DotEnv (Join-Path $PSScriptRoot ".env")

if ($Transport) {
    $env:SABY_MCP_TRANSPORT = $Transport
}
if ($Port -gt 0) {
    $env:SABY_MCP_PORT = "$Port"
}

if ([string]::IsNullOrWhiteSpace($env:SABY_LOGIN) -or [string]::IsNullOrWhiteSpace($env:SABY_PASSWORD)) {
    Write-Error "Set SABY_LOGIN and SABY_PASSWORD in the environment or in .env next to this script."
}

$mode = "stdio"
if (-not [string]::IsNullOrWhiteSpace($env:SABY_MCP_TRANSPORT)) {
    $mode = $env:SABY_MCP_TRANSPORT.Trim().ToLowerInvariant().Replace("_", "-")
}
if ($mode -eq "streamable-http") {
    $mode = "http"
}
if ($mode -eq "http") {
    $token = $env:SABY_MCP_TOKEN
    $tokenText = ""
    if ($null -ne $token) {
        $tokenText = $token.Trim()
    }
    $tokenHasSpace = $tokenText -match '\s'
    if ($tokenText.Length -lt 32 -or $tokenHasSpace) {
        Write-Error @"
HTTP mode needs SABY_MCP_TOKEN of at least 32 characters and no whitespace.
Generate one with:
  uv run python -c "import secrets; print(secrets.token_urlsafe(32))"
"@
    }
}

$server = Join-Path $PSScriptRoot "server.py"
& uv run $server
$code = $LASTEXITCODE
if ($null -eq $code) {
    $code = 1
}
exit $code
