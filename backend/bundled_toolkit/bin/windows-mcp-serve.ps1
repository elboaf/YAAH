# windows-mcp-serve.ps1 - start the windows-mcp MCP server inside the Windows
# Sandbox VM from YAAH's VENDORED copy (backend/bundled_toolkit/vendor/
# windows_mcp), so it works even if the upstream project disappears from PyPI.
# launcher-version: 7  (seeder force-syncs this file when the app ships a
#  newer stamp; the file holds no user state, so overwriting is safe.
#  Stamp 7: #1275 changed the vendored windows_mcp tree — image: locs and
#  the plain-screenshot cursor marker — the stamp bump is what makes
#  already-seeded toolkits re-sync it.)
# Run INSIDE the VM via sandbox_run:
#   powershell -ExecutionPolicy Bypass -File <toolkit>\bin\windows-mcp-serve.ps1
#
# Env overrides: WMCP_PORT (default 8000), WMCP_KEY (default sandbox-demo-key).
#
# Host side connects to:  http://<vm-ip>:<port>/mcp   (NO trailing slash!)
#   header: Authorization: Bearer <key>
#   flow: POST initialize -> grab mcp-session-id header -> POST
#         notifications/initialized -> tools/list & tools/call with the
#         mcp-session-id header on every request.
# Gotchas: /mcp/ (trailing slash) 307-redirects and DROPS the POST body.
#          Type/Click tools need loc:[x,y] or label from a Snapshot call.

$ErrorActionPreference = 'Stop'
$toolkit = 'C:\Users\WDAGUtilityAccount\Desktop\toolkit'
$port    = if ($env:WMCP_PORT) { $env:WMCP_PORT } else { '8000' }
$key     = if ($env:WMCP_KEY)  { $env:WMCP_KEY }  else { 'sandbox-demo-key' }
$vendor  = Join-Path $toolkit 'vendor\windows_mcp'
if (-not (Test-Path $vendor)) { throw "vendored windows_mcp not found at $vendor" }

# Python interpreter: the toolkit may carry it under any of a few names
# (python312 was the original pin; python314/python313/python appear as
# toolkits evolve). First hit wins; WMCP_PYTHON overrides everything.
# Upstream windows-mcp 0.9.0 declares requires-python >=3.14, but the
# vendored copy runs from source (PYTHONPATH), so a 3.12/3.13 toolkit
# python still boots it — verified live.
$candidates = @('python314\python.exe', 'python313\python.exe', 'python312\python.exe', 'python\python.exe')
$py = if ($env:WMCP_PYTHON) { $env:WMCP_PYTHON } else {
    $found = $null
    foreach ($c in $candidates) {
        $p = Join-Path $toolkit $c
        if (Test-Path $p) { $found = $p; break }
    }
    if (-not $found) { throw "no toolkit python found (tried: $($candidates -join ', '))" }
    $found
}
Write-Host "Using python: $py"

# 1. Dependencies: install pinned deps once. The marker encodes the vendored
#    VERSION, so a vendored-copy update (0.8.5 -> 0.9.0) forces a fresh
#    install instead of silently reusing the old deps. The dist-info is a
#    SIBLING of the package dir (vendor\windows_mcp-0.9.0.dist-info).
$distInfo = Get-ChildItem -Path (Split-Path $vendor -Parent) -Directory -Filter 'windows_mcp-*.dist-info' -ErrorAction SilentlyContinue |
    Select-Object -First 1
$ver = if ($distInfo) { $distInfo.Name -replace '^windows_mcp-(\d+\..+)\.dist-info$','$1' } else { 'unknown' }
# Scope the marker to the SELECTED interpreter too: a marker keyed only on
# the vendored version stays valid if deps were installed with python313 and
# WMCP_PYTHON later selects python312 (a different site-packages), so the
# fast path would skip pip for an interpreter with no MCP deps. Add the
# python version so each environment reinstates its own deps.
$pyVersion = (& $py -c "import sys; print('{}.{}'.format(sys.version_info.major, sys.version_info.minor))" 2>$null)
if (-not $pyVersion) { $pyVersion = 'unknown' }
# The tag encodes the resolved interpreter PATH: two same-version
# environments selected through WMCP_PYTHON have separate site-packages,
# so a version-only marker let the second env skip pip with no MCP deps.
# The path makes each environment install its own deps; repeats in the
# SAME environment still hit the fast path.
$pyTag = ($py -replace '[^A-Za-z0-9]', '-').ToLowerInvariant()
$marker = Join-Path $toolkit "vendor\.windows-mcp-deps-ok-$ver-$pyVersion-$pyTag"

if (-not (Test-Path $marker)) {
    Write-Host "[1/3] Installing pinned windows-mcp $ver dependencies (first run for this version)..."
    & $py -m pip install --quiet -r (Join-Path $toolkit 'vendor\windows-mcp-requirements.txt')
    if ($LASTEXITCODE -ne 0) { throw 'pip install of windows-mcp deps failed' }
    New-Item -ItemType File -Path $marker -Force | Out-Null
} else {
    Write-Host "[1/3] Dependencies already installed for $ver."
}

# 2. Restart clean, then launch from the vendored source.
Write-Host '[2/3] Starting vendored windows-mcp on 0.0.0.0:'$port '(bearer auth on)'
Get-Process windows-mcp, python -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -like "$toolkit*" } | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1

$env:WINDOWS_MCP_AUTH_KEY = $key
# PYTHONPATH must be the VENDOR ROOT (the directory that CONTAINS the
# windows_mcp package), not the package dir itself — a package-dir path
# makes `python -m windows_mcp` fail with 'No module named windows_mcp'
# (verified live; the 0.8.5 launcher carried this bug too).
$env:PYTHONPATH = Split-Path $vendor -Parent
Start-Process -FilePath $py `
    -ArgumentList '-m','windows_mcp','serve','--transport','streamable-http',`
        '--host','0.0.0.0','--port',$port `
    -WindowStyle Hidden

# 3. Wait for readiness (401 without auth == up and listening).
Write-Host '[3/3] Waiting for readiness...'
$up = $false; $code = ''
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Seconds 1
    $code = curl.exe -s -o NUL -w "%{http_code}" "http://localhost:$port/mcp"
    if ($code -eq '401' -or $code -eq '200') { $up = $true; break }
}
if (-not $up) { throw 'Server did not become ready within 20s' }
Write-Host "Server ready (HTTP $code on /mcp)."

$ip = (Get-NetIPAddress -AddressFamily IPv4 |
    Where-Object { $_.IPAddress -notmatch '^127\.|^169\.254\.' } |
    Select-Object -First 1).IPAddress

Write-Host ''
Write-Host '=== HOST CONNECTION INFO ==='
Write-Host "URL:      http://${ip}:${port}/mcp     <-- no trailing slash"
Write-Host "Auth:     Authorization: Bearer $key"
Write-Host 'Flow:      POST initialize -> grab mcp-session-id header -> POST'
Write-Host '           notifications/initialized -> then tools/list / tools/call'
Write-Host '           with the mcp-session-id header on every request.'
Write-Host 'Gotchas:   /mcp/ (trailing slash) 307-redirects and DROPS the POST body.'
Write-Host '           Type/Click tools need loc:[x,y] or label from a Snapshot call.'
