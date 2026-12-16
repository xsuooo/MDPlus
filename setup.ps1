param(
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
$repoRoot = $PSScriptRoot
$buildDir = Join-Path $repoRoot ".build"
$venvDir = Join-Path $buildDir "venv"
$pythonExe = Join-Path $venvDir "Scripts/python.exe"
New-Item -ItemType Directory -Path $buildDir -Force | Out-Null

if (-not (Test-Path -LiteralPath $pythonExe)) {
    & $Python -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "Python virtual environment creation failed." }
}
& $pythonExe -m pip install --cache-dir (Join-Path $buildDir "pip-cache") -r (Join-Path $repoRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "Python dependency installation failed." }

Push-Location $repoRoot
try {
    & npm.cmd ci --ignore-scripts --no-audit --no-fund --cache (Join-Path $buildDir "npm-cache")
    if ($LASTEXITCODE -ne 0) { throw "Math renderer dependency installation failed." }
} finally {
    Pop-Location
}

Push-Location (Join-Path $repoRoot "tools/source-tools")
try {
    & npm.cmd ci --no-audit --no-fund --cache (Join-Path $buildDir "npm-cache")
    if ($LASTEXITCODE -ne 0) { throw "Markdown source-tools dependency installation failed." }
    & node (Join-Path $repoRoot "tools/source-tools/build-source-tools.mjs")
    if ($LASTEXITCODE -ne 0) { throw "Markdown source-tools build failed." }
} finally {
    Pop-Location
}

Push-Location $repoRoot
try {
    & cargo build --manifest-path native-core/Cargo.toml --release --locked
    if ($LASTEXITCODE -ne 0) { throw "Native Rust core build failed." }
    & $pythonExe (Join-Path $repoRoot "prepare-fonts.py")
    if ($LASTEXITCODE -ne 0) { throw "Offline font preparation failed." }
} finally {
    Pop-Location
}
Write-Host "Ready. Run: .\run.ps1"
