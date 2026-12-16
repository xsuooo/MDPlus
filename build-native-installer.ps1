[CmdletBinding()]
param(
    [string]$OutputDirectory,
    [string]$MakeNsis
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "native-install-common.ps1")
$repository = $PSScriptRoot
$buildDate = Get-Date -Format "yyyy.MM.dd"
if (-not $OutputDirectory) {
    $OutputDirectory = Join-Path $repository (".build/installer-" + (Get-Date -Format "yyyyMMdd-HHmmss"))
}
$output = Get-NativeAbsolutePath $OutputDirectory
$workspacePrefix = $repository.TrimEnd('\', '/') + [IO.Path]::DirectorySeparatorChar
if (-not $output.StartsWith($workspacePrefix, [StringComparison]::OrdinalIgnoreCase)) {
    throw "The installer output must be inside this repository: $repository"
}
Assert-NativeInstallTarget $output
if (Test-Path -LiteralPath $output) { throw "Choose a new installer output directory: $output" }
if (-not $MakeNsis) {
    $command = Get-Command makensis.exe -ErrorAction SilentlyContinue
    if ($command) { $MakeNsis = $command.Source }
    else { $MakeNsis = Join-Path $env:ProgramFiles "NSIS/makensis.exe" }
}
$compiler = Get-NativeAbsolutePath $MakeNsis
if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) { throw "NSIS compiler was not found. Pass -MakeNsis with makensis.exe." }
$version = (Get-Content -LiteralPath (Join-Path $repository "package.json") -Raw | ConvertFrom-Json).version
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw "A three-part application version is required." }
$template = Join-Path $repository "native-installer.nsi"
New-Item -ItemType Directory -Path $output | Out-Null
$packageOutput = Join-Path $output "application"
$payload = Join-Path $packageOutput "MDPlus"
$generator = Join-Path $output "generate-uninstaller.exe"
$uninstaller = Join-Path $payload "uninstall.exe"
$setup = Join-Path $output ("MDPlus_" + $version + "_x64-setup.exe")

# Record the runtime sources before and after compiling the application.
function Get-InstallerSourceManifest {
    $roots = @("mdplus_native", "fixtures", "native-core/src", "config", "assets/fonts", "assets/font-licenses", "assets/icons", "tools/source-tools")
    $inputs = New-Object 'System.Collections.Generic.List[string]'
    foreach ($relative in $roots) {
        $root = Join-Path $repository $relative
        if (Test-Path -LiteralPath $root -PathType Container) {
            foreach ($file in (Get-ChildItem -LiteralPath $root -Recurse -File)) {
                if ($file.FullName -notmatch '[\\/]__pycache__[\\/]' -and $file.FullName -notmatch '[\\/]node_modules[\\/]' -and $file.Extension -ne '.pyc') {
                    $inputs.Add($file.FullName)
                }
            }
        }
    }
    foreach ($relative in @("package.json", "package-lock.json", "native-core/Cargo.toml", "native-core/Cargo.lock", "native-core/build.rs")) {
        $file = Join-Path $repository $relative
        if (Test-Path -LiteralPath $file -PathType Leaf) { $inputs.Add($file) }
    }
    foreach ($file in (Get-ChildItem -LiteralPath $repository -File)) {
        if ($file.Extension -in @('.py', '.ps1', '.spec', '.cjs', '.mjs', '.ts', '.json', '.txt', '.nsi')) { $inputs.Add($file.FullName) }
    }
    return @($inputs | Sort-Object -Unique | ForEach-Object {
        [ordered]@{ path = $_.Substring($repository.Length + 1).Replace('\', '/'); sha256 = Get-NativeSha256 $_ }
    })
}

$before = Get-InstallerSourceManifest
$before | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $output "source-before.json") -Encoding UTF8
& (Join-Path $repository "build-native.ps1") -OutputDirectory $packageOutput *> (Join-Path $output "application-build.log")
if (-not $?) { throw "Native application build failed. Inspect application-build.log." }
$after = Get-InstallerSourceManifest
if (($before | ConvertTo-Json -Depth 4 -Compress) -cne ($after | ConvertTo-Json -Depth 4 -Compress)) {
    throw "Application inputs changed during the build. The candidate has not been packaged."
}

Push-Location $repository
try {
    & $compiler /V3 /INPUTCHARSET UTF8 "/DOUTPUT_FILE=$generator" "/DPRODUCT_VERSION=$version" "/DBUILD_DATE=$buildDate" /DGENERATE_UNINSTALLER "/DUNINSTALLER_FILE=$uninstaller" $template *> (Join-Path $output "uninstaller-build.log")
    if ($LASTEXITCODE -ne 0) { throw "Native uninstaller build failed. Inspect uninstaller-build.log." }
    $process = Start-Process -FilePath $generator -ArgumentList '/S' -WindowStyle Hidden -Wait -PassThru
    if ($process.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $uninstaller -PathType Leaf)) { throw "Native uninstaller generation failed." }

    # Own the uninstaller through the same manifest as every other installed file.
    $manifestPath = Join-Path $payload "package-manifest.json"
    $files = @(Get-ChildItem -LiteralPath $payload -Recurse -File | Where-Object { $_.FullName -ne $manifestPath } | Sort-Object FullName | ForEach-Object {
        [ordered]@{ path = $_.FullName.Substring($payload.Length + 1).Replace('\', '/'); bytes = $_.Length; sha256 = Get-NativeSha256 $_.FullName }
    })
    [ordered]@{
        format = 1; name = "MDPlus"; createdAt = [DateTime]::UtcNow.ToString("o"); browserRuntime = $false
        version = $version; buildDate = $buildDate; files = $files
    } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $payload "package-manifest.json") -Encoding UTF8
    & $compiler /V3 /INPUTCHARSET UTF8 "/DOUTPUT_FILE=$setup" "/DPRODUCT_VERSION=$version" "/DBUILD_DATE=$buildDate" "/DPAYLOAD_DIRECTORY=$payload" $template *> (Join-Path $output "installer-build.log")
    if ($LASTEXITCODE -ne 0) { throw "Native EXE installer build failed. Inspect installer-build.log." }
} finally {
    Pop-Location
}

$final = Get-InstallerSourceManifest
if (($before | ConvertTo-Json -Depth 4 -Compress) -cne ($final | ConvertTo-Json -Depth 4 -Compress)) {
    throw "Application or installer inputs changed during packaging. Do not distribute this build."
}
$packageHash = Get-NativeSha256 $setup
$packageItem = Get-Item -LiteralPath $setup
$sourceHead = & git -C $repository rev-parse HEAD
[ordered]@{
    format = 1; name = "MDPlus EXE installer"; createdAt = [DateTime]::UtcNow.ToString("o")
    version = $version; buildDate = $buildDate; platform = "windows-x64"; browserRuntime = $false
    installer = [ordered]@{ path = $packageItem.Name; bytes = $packageItem.Length; sha256 = $packageHash }
    application = [ordered]@{ path = "application/MDPlus/MDPlus.exe"; sha256 = Get-NativeSha256 (Join-Path $payload "MDPlus.exe") }
    packageManifestSha256 = Get-NativeSha256 (Join-Path $payload "package-manifest.json")
    source = [ordered]@{ head = "$sourceHead"; inputs = $final }
    compiler = [ordered]@{ path = $compiler; sha256 = Get-NativeSha256 $compiler }
    validation = "Build complete; isolated installer acceptance recorded separately."
} | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $output "installer-manifest.json") -Encoding UTF8
($packageHash + "  " + $packageItem.Name) | Set-Content -LiteralPath (Join-Path $output "SHA256SUMS") -Encoding ASCII
Write-Host "MDPlus EXE installer: $setup"
