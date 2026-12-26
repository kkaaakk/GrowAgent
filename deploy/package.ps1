# Windows PowerShell 5.1+ or PowerShell 7+, Linux Docker engine, npm and tar. Run at repository root.
$ErrorActionPreference = 'Stop'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Invoke-Checked {
    param([string]$FilePath, [string[]]$Arguments)
    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$FilePath exited with code $LASTEXITCODE" }
}

function Write-LfFile {
    param([string]$Path, [string]$Text)
    $normalized = ($Text -replace "`r`n", "`n") -replace "`r", "`n"
    [IO.File]::WriteAllBytes($Path, $utf8NoBom.GetBytes($normalized))
}

function Convert-LfFile {
    param([string]$Path)
    $text = [IO.File]::ReadAllText($Path, [Text.Encoding]::UTF8)
    Write-LfFile -Path $Path -Text $text
}

function Assert-LfFile {
    param([string]$Path)
    $bytes = [IO.File]::ReadAllBytes($Path)
    if ([Array]::IndexOf($bytes, [byte]13) -ge 0) {
        throw "CRLF is not allowed in release file: $Path"
    }
}

function Get-RelativePath {
    param([string]$Base, [string]$Full)
    $baseFull = [IO.Path]::GetFullPath($Base).TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
    $fullPath = [IO.Path]::GetFullPath($Full)
    if (-not $fullPath.StartsWith($baseFull, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Path is outside the release directory: $Full"
    }
    return $fullPath.Substring($baseFull.Length).Replace('\', '/')
}

$root = (Get-Location).Path
$sha = (& git rev-parse HEAD | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or $sha -notmatch '^[0-9a-f]{40}$') { throw 'Could not resolve HEAD commit SHA' }
$dirty = git status --porcelain -- deploy src/por frontend pyproject.toml uv.lock .dockerignore
if ($LASTEXITCODE -ne 0) { throw 'git status failed' }
if ($dirty) { throw 'Commit release inputs first' }
$out = Join-Path $root ".tmp/releases/$sha"
if (Test-Path (Join-Path $out 'dist')) { throw "Use a clean output directory: $out" }
New-Item -ItemType Directory -Force (Join-Path $out 'deploy') | Out-Null
$env:VITE_USE_MOCKS = 'false'
$env:VITE_API_BASE_URL = '/api'
$env:VITE_PROXY_AUTH = 'true'
$env:VITE_API_TOKEN = ''
Invoke-Checked npm @('--prefix', 'frontend', 'ci', '--no-audit', '--no-fund')
Invoke-Checked npm @('--prefix', 'frontend', 'run', 'build')
Invoke-Checked docker @('build', '--platform', 'linux/amd64', '-f', 'deploy/Dockerfile', '-t', "growagent:$sha", '.')
if (-not (docker image ls -q postgres:17-alpine)) {
    Invoke-Checked docker @('pull', '--platform', 'linux/amd64', 'postgres:17-alpine')
}
$platform = (docker image inspect postgres:17-alpine --format '{{.Os}}/{{.Architecture}}' | Out-String).Trim()
if ($platform -ne 'linux/amd64') { throw 'Expected linux/amd64 postgres:17-alpine' }
Invoke-Checked docker @('save', '-o', (Join-Path $out 'images.tar'), "growagent:$sha", 'postgres:17-alpine')
Copy-Item (Join-Path $root 'frontend/dist') $out -Recurse -Force
$deployFiles = @('compose.yaml', 'init.sql', 'nginx.conf', 'ops.sh', 'env.example', 'README.md', 'CLOUD_RAG.md')
foreach ($name in $deployFiles) {
    Copy-Item (Join-Path $root "deploy/$name") (Join-Path $out "deploy/$name") -Force
}
# Normalize line endings and UTF-8 (no BOM) before hashing so Linux checksums match.
foreach ($name in $deployFiles) {
    $path = Join-Path $out "deploy/$name"
    Convert-LfFile -Path $path
    Assert-LfFile -Path $path
}
Write-LfFile -Path (Join-Path $out 'VERSION') -Text ("$sha`n")
Assert-LfFile -Path (Join-Path $out 'VERSION')
if ([IO.File]::ReadAllText((Join-Path $out 'VERSION'), [Text.Encoding]::UTF8) -ne "$sha`n") {
    throw 'VERSION content mismatch'
}
$entries = @()
foreach ($file in (Get-ChildItem -Path $out -Recurse -File | Sort-Object FullName)) {
    $relative = Get-RelativePath -Base $out -Full $file.FullName
    if ($relative -eq 'SHA256SUMS') { continue }
    $hash = (Get-FileHash -Algorithm SHA256 -Path $file.FullName).Hash.ToLowerInvariant()
    $entries += "$hash  $relative"
}
if ($entries.Count -lt 5) { throw 'Release is unexpectedly incomplete' }
Write-LfFile -Path (Join-Path $out 'SHA256SUMS') -Text (($entries -join "`n") + "`n")
Assert-LfFile -Path (Join-Path $out 'SHA256SUMS')
# Self-verify every entry before archiving.
foreach ($line in [IO.File]::ReadAllLines((Join-Path $out 'SHA256SUMS'))) {
    $match = [regex]::Match($line, '^([0-9a-f]{64})  (.+)$')
    if (-not $match.Success) { throw "Malformed SHA256SUMS line: $line" }
    $name = $match.Groups[2].Value
    $target = Join-Path $out ($name -replace '/', '\')
    $actual = (Get-FileHash -Algorithm SHA256 -Path $target).Hash.ToLowerInvariant()
    if ($actual -ne $match.Groups[1].Value) { throw "Checksum mismatch: $name" }
}
$archive = Join-Path $root ".tmp/releases/$sha.tar"
Push-Location $out
try {
    Invoke-Checked tar @('-cf', $archive, 'VERSION', 'SHA256SUMS', 'images.tar', 'dist', 'deploy')
} finally { Pop-Location }
Write-Output "Archive: $archive"
Write-Output ("Size: " + (Get-Item $archive).Length)
Write-Output ("SHA256: " + (Get-FileHash -Algorithm SHA256 -Path $archive).Hash.ToLowerInvariant())
