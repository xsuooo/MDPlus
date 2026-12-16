param(
    [string]$File,
    [string]$DataDirectory,
    [switch]$Demo,
    [switch]$NewInstance
)

$ErrorActionPreference = "Stop"
$repoRoot = $PSScriptRoot
$pythonExe = Join-Path $repoRoot ".build/venv/Scripts/python.exe"
if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw "Run .\setup.ps1 first."
}
$appArguments = @((Join-Path $repoRoot "app.py"))
if ($File) {
    $appArguments += @("--file", [System.IO.Path]::GetFullPath($File))
}
if ($DataDirectory) { $appArguments += @("--data-dir", [IO.Path]::GetFullPath($DataDirectory)) }
if ($Demo) { $appArguments += "--demo" }
if ($NewInstance) { $appArguments += "--new-instance" }
& $pythonExe @appArguments
exit $LASTEXITCODE
