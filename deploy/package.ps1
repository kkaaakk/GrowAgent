# PowerShell 7, Linux Docker engine, npm and tar. Run at repository root.
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$sha = git rev-parse HEAD
if (git status --porcelain -- deploy src/por frontend pyproject.toml uv.lock .dockerignore) {
    throw 'Commit release inputs first'
}
$out = ".tmp/releases/$sha"
if (Test-Path "$out/dist") { throw "Use a clean output directory: $out" }
New-Item -ItemType Directory -Force "$out/deploy" | Out-Null
$env:VITE_USE_MOCKS = 'false'
$env:VITE_API_BASE_URL = '/api'
$env:VITE_PROXY_AUTH = 'true'
$env:VITE_API_TOKEN = ''
npm --prefix frontend ci --no-audit --no-fund
npm --prefix frontend run build
docker build --platform linux/amd64 -f deploy/Dockerfile -t "growagent:$sha" .
if (-not (docker image ls -q postgres:17-alpine)) { docker pull --platform linux/amd64 postgres:17-alpine }
if ((docker image inspect postgres:17-alpine --format '{{.Os}}/{{.Architecture}}') -ne 'linux/amd64') { throw 'Expected linux/amd64 postgres:17-alpine' }
docker save -o "$out/images.tar" "growagent:$sha" postgres:17-alpine
Copy-Item frontend/dist "$out/" -Recurse -Force
foreach ($name in 'compose.yaml','init.sql','nginx.conf','ops.sh','env.example','README.md','CLOUD_RAG.md') {
    Copy-Item "deploy/$name" "$out/deploy/"
}
[IO.File]::WriteAllText("$PWD/$out/VERSION", "$sha`n")
Push-Location $out
try {
    $lines = Get-ChildItem -Recurse -File | ForEach-Object {
        $path = [IO.Path]::GetRelativePath($PWD.Path, $_.FullName).Replace('\','/')
        (Get-FileHash $_.FullName).Hash.ToLowerInvariant() + "  $path"
    }
    [IO.File]::WriteAllText("$PWD/SHA256SUMS", ($lines -join "`n") + "`n")
    tar -cf "../$sha.tar" VERSION SHA256SUMS images.tar dist deploy
    Get-FileHash "../$sha.tar" | Format-List
} finally { Pop-Location }
