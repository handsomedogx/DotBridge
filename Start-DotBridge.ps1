[CmdletBinding(DefaultParameterSetName = 'Local')]
param(
    [Parameter(ParameterSetName = 'Named')][switch]$NamedTunnel,
    [Parameter(ParameterSetName = 'Quick')][switch]$Tunnel
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Missing .venv. Follow the setup instructions in README.md.'
}

$options = @()
if ($NamedTunnel) { $options += '--named-tunnel' }
if ($Tunnel) { $options += '--tunnel' }

Push-Location -LiteralPath $PSScriptRoot
try {
    & $python -X utf8 -m app.main @options
    if ($LASTEXITCODE -ne 0) { throw "DotBridge exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
