[CmdletBinding(SupportsShouldProcess)]
param([ValidateRange(1024, 65535)][int]$Port = 18765)

$ErrorActionPreference = 'Stop'
if (-not $PSBoundParameters.ContainsKey('Port')) {
    $settings = Join-Path $PSScriptRoot '.env'
    $configured = $env:DOTBRIDGE_PORT
    if (-not $configured -and (Test-Path -LiteralPath $settings)) {
        foreach ($line in Get-Content -LiteralPath $settings) {
            if ($line -match '^\s*DOTBRIDGE_PORT\s*=\s*["'']?(\d+)["'']?\s*(?:#.*)?$') {
                $configured = $Matches[1]
            }
        }
    }
    if ($configured) { $Port = [int]$configured }
}
$listener = Get-NetTCPConnection -State Listen -LocalAddress '127.0.0.1' -LocalPort $Port -ErrorAction SilentlyContinue
if (-not $listener) {
    Write-Output "No loopback listener on port $Port."
    return
}

# The Python venv launcher creates a child interpreter which owns the socket.
$python = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '.venv\Scripts\python.exe')).Path
$server = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
$parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($server.ParentProcessId)"
if (($parent.ExecutablePath -ne $python -and $server.ExecutablePath -ne $python) -or
    $server.Name -ne 'python.exe' -or $server.CommandLine -notmatch ' -m app\.main( --(named-)?tunnel)?$') {
    throw "Port $Port does not belong to this DotBridge installation. No action taken."
}
if ($PSCmdlet.ShouldProcess("DotBridge on 127.0.0.1:$Port", 'Stop server and its tunnel connector')) {
    Stop-Process -Id $server.ProcessId
    Write-Output "Stopped DotBridge on port $Port."
}
