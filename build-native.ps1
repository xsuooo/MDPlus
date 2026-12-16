[CmdletBinding()]
param(
    [string]$OutputDirectory,
    [switch]$SkipCoreBuild,
    [switch]$SkipFonts
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "native-install-common.ps1")
$repository = $PSScriptRoot
$python = Join-Path $repository ".build/venv/Scripts/python.exe"
if (-not (Test-Path -LiteralPath $python)) { throw "Run setup.ps1 first." }
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $repository ".build/package" }
$output = Get-NativeAbsolutePath $OutputDirectory
$nonce = [Guid]::NewGuid().ToString("N")
$build = Join-Path $repository (".build/pyinstaller/" + $nonce)
$distribution = Join-Path $output (".build-" + $nonce)
$candidate = Join-Path $output "MDPlus"
$workspacePrefix = $repository.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
if (-not $output.StartsWith($workspacePrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw "The build output must be inside this repository: $repository"
}
Assert-NativeInstallTarget $output
Assert-NativeInstallTarget $build
if (Test-Path -LiteralPath $candidate) {
    Assert-NativePlainTree $candidate
    $oldManifestPath = Join-Path $candidate "package-manifest.json"
    if (-not (Test-Path -LiteralPath $oldManifestPath -PathType Leaf)) {
        throw "Refusing to replace a build directory without a package manifest."
    }
    $oldManifest = Get-Content -LiteralPath $oldManifestPath -Raw | ConvertFrom-Json
    if ($oldManifest.format -ne 1 -or $oldManifest.name -ne "MDPlus") {
        throw "Existing build directory is not an MDPlus package."
    }
}

Push-Location $repository
try {
    if (-not $SkipCoreBuild) {
        & cargo build --manifest-path native-core/Cargo.toml --release --locked
        if ($LASTEXITCODE -ne 0) { throw "Native Rust core build failed." }
    }
    if (-not $SkipFonts) {
        & $python (Join-Path $repository "prepare-fonts.py")
        if ($LASTEXITCODE -ne 0) { throw "Offline font preparation failed." }
    }
    & node (Join-Path $repository "tools/source-tools/build-source-tools.mjs")
    if ($LASTEXITCODE -ne 0) { throw "Markdown semantic worker build failed." }
    & $python -m PyInstaller --distpath $distribution --workpath $build (Join-Path $repository "mdplus.spec")
    if ($LASTEXITCODE -ne 0) { throw "Native application packaging failed." }
    $staged = Join-Path $distribution "MDPlus"
    Copy-Item -LiteralPath (Join-Path $repository "install-native.ps1") -Destination $staged
    Copy-Item -LiteralPath (Join-Path $repository "uninstall-native.ps1") -Destination $staged
    Copy-Item -LiteralPath (Join-Path $repository "register-file-associations.ps1") -Destination $staged
    Copy-Item -LiteralPath (Join-Path $repository "native-install-common.ps1") -Destination $staged
    $files = @(Get-ChildItem -LiteralPath $staged -Recurse -File | ForEach-Object {
        [ordered]@{
            path = $_.FullName.Substring($staged.Length + 1).Replace('\', '/')
            bytes = $_.Length
            sha256 = Get-NativeSha256 $_.FullName
        }
    })
    [ordered]@{
        format = 1
        name = "MDPlus"
        createdAt = [DateTime]::UtcNow.ToString("o")
        browserRuntime = $false
        files = $files
    } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $staged "package-manifest.json") -Encoding UTF8
    Assert-NativeInstallTarget $candidate
    Assert-NativeInstallTarget $staged
    if (Test-Path -LiteralPath $candidate) {
        $previous = Join-Path $output (".previous-" + $nonce)
        Assert-NativeInstallTarget $previous
        Move-Item -LiteralPath $candidate -Destination $previous
    }
    try {
        Move-Item -LiteralPath $staged -Destination $candidate
    } catch {
        if ($previous -and (Test-Path -LiteralPath $previous) -and -not (Test-Path -LiteralPath $candidate)) {
            Move-Item -LiteralPath $previous -Destination $candidate
        }
        throw
    }
    Write-Host "MDPlus package: $(Join-Path $candidate 'MDPlus.exe')"
} finally {
    Pop-Location
}
