[CmdletBinding()]
param([string]$Cloudflared = (Get-Command cloudflared.exe -ErrorAction Stop).Source)

$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $python = (Resolve-Path -LiteralPath '.venv\Scripts\python.exe').Path
    $connector = (Resolve-Path -LiteralPath $Cloudflared).Path
    # Pin the tested x64 connector. Review and update this hash on upgrades.
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $connector).Hash -ne '6957105ACAF646BD45A85F651057BDE93738A7124DC41D6324F8ABFE530A7264') {
        throw 'Expected cloudflared 2026.12.2 x64. Verify the binary before updating the pin.'
    }
    New-Item -ItemType Directory -Force -Path build,dist | Out-Null
    & $python -c "import sys; assert sys.maxsize > 2**32 and sys.version_info[:2]==(3,13); from app.adapters.automation import UI; from app.portable.icon import icon; icon().save('build/DotBridge.ico',sizes=[(n,n) for n in (16,24,32,48,64,128,256)])"
    if ($LASTEXITCODE) { throw 'Python, UI Automation or icon generation failed' }
    $options = @(
        '--onefile', '--windowed', '--noupx', '--noconfirm',
        '--name', 'DotBridge', '--icon', "$PSScriptRoot\build\DotBridge.ico",
        '--specpath', 'build', '--workpath', 'build', '--distpath', 'dist',
        '--paths', $PSScriptRoot, '--add-data', "$PSScriptRoot\app\static:app/static",
        '--add-binary', "${connector}:.",
        '--hidden-import', 'pystray._win32', '--hidden-import', 'PIL._tkinter_finder',
        '--hidden-import', 'comtypes.gen.UIAutomationClient', '--hidden-import', 'comtypes.gen.stdole',
        '--hidden-import', 'comtypes.client.dynamic', '--hidden-import', 'comtypes.client.lazybind',
        '--hidden-import', 'uvicorn.protocols.websockets.websockets_sansio_impl',
        '--hidden-import', 'uvicorn.protocols.http.h11_impl', '--hidden-import', 'uvicorn.lifespan.on',
        '--hidden-import', 'uvicorn.loops.asyncio', '--hidden-import', 'websockets.asyncio.client',
        '--collect-submodules', 'av', '--collect-all', 'aiortc',
        '--exclude-module', 'pytest', '--exclude-module', 'playwright',
        '--exclude-module', 'IPython', '--exclude-module', 'tools',
        'portable_entry.py'
    )
    & $python -m PyInstaller @options
    if ($LASTEXITCODE) { throw 'Packaging failed' }
    $hash = (Get-FileHash -Algorithm SHA256 -LiteralPath dist\DotBridge.exe).Hash.ToLowerInvariant()
    "$hash  DotBridge.exe" | Set-Content -LiteralPath dist\DotBridge.exe.sha256 -Encoding ascii
    Write-Output "SHA256 $hash"
} finally {
    Pop-Location
}
