[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$SourceDirectory,
    [string]$InstallDirectory = (Join-Path $env:LOCALAPPDATA "Programs\MDPlus"),
    [switch]$NoShortcuts,
    [switch]$NoFileAssociations
)

$ErrorActionPreference = "Stop"
if (-not $SourceDirectory) { $SourceDirectory = $PSScriptRoot }
. (Join-Path $PSScriptRoot "native-install-common.ps1")
$source = Get-NativeAbsolutePath $SourceDirectory
$target = Get-NativeAbsolutePath $InstallDirectory
Assert-NativeInstallTarget $target
$sourceExe = Join-Path $source "MDPlus.exe"
$manifestFile = Join-Path $source "package-manifest.json"
if (-not (Test-Path -LiteralPath $sourceExe -PathType Leaf) -or -not (Test-Path -LiteralPath $manifestFile -PathType Leaf)) {
    throw "Source is not a complete MDPlus package."
}
if ($source -eq $target -or $target.StartsWith($source + '\', [StringComparison]::OrdinalIgnoreCase) -or $source.StartsWith($target + '\', [StringComparison]::OrdinalIgnoreCase)) {
    throw "Package and installation directories must not overlap."
}
$parent = [IO.Path]::GetDirectoryName($target)
Assert-NativePlainTree $source
if (Test-Path -LiteralPath $target) {
    Assert-NativePlainTree $target
    Assert-NativeInstallMarker $target
}
$expectedExe = Join-Path $target "MDPlus.exe"
Assert-NativeNotRunning -Executable $expectedExe -Message "Close MDPlus before installing or upgrading."
$manifest = Get-Content -LiteralPath $manifestFile -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.format -ne 1 -or $manifest.name -ne "MDPlus" -or -not $manifest.files) { throw "Invalid package manifest." }
$verified = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
foreach ($entry in $manifest.files) {
    if (-not $entry.path -or [IO.Path]::IsPathRooted($entry.path) -or $entry.path.Contains(':')) {
        throw "Package manifest contains an invalid relative path."
    }
    $file = [IO.Path]::GetFullPath((Join-Path $source $entry.path))
    if (-not $file.StartsWith($source + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Package manifest contains a path outside its directory."
    }
    if (-not $verified.Add($file)) { throw "Package manifest contains a duplicate path." }
    if (-not (Test-Path -LiteralPath $file -PathType Leaf) -or (Get-Item -LiteralPath $file).Length -ne $entry.bytes -or (Get-NativeSha256 $file) -ne $entry.sha256) {
        throw "Package verification failed: $($entry.path)"
    }
}
foreach ($file in (Get-ChildItem -LiteralPath $source -Recurse -Force -File)) {
    if ($file.FullName -ne $manifestFile -and -not $verified.Contains($file.FullName)) {
        throw "Package contains an unverified file: $($file.FullName)"
    }
}
foreach ($required in @("MDPlus.exe", "uninstall-native.ps1", "register-file-associations.ps1", "native-install-common.ps1")) {
    if (-not $verified.Contains((Join-Path $source $required))) { throw "Package is missing required file: $required" }
}
if (-not $PSCmdlet.ShouldProcess($target, "Install or upgrade the verified native application")) { return }
New-Item -ItemType Directory -Path $parent -Force | Out-Null
$nonce = [Guid]::NewGuid().ToString("N")
$staging = [IO.Path]::GetFullPath((Join-Path $parent (".mdplus-native-staging-" + $nonce)))
$backup = [IO.Path]::GetFullPath((Join-Path $parent (".mdplus-native-previous-" + $nonce)))
foreach ($generated in @($staging, $backup)) {
    if ([IO.Path]::GetDirectoryName($generated) -ne $parent) { throw "Invalid installation staging path." }
}
Copy-Item -LiteralPath $source -Destination $staging -Recurse
[ordered]@{
    format = 1
    target = $target
    installedAt = [DateTime]::UtcNow.ToString("o")
    files = @($manifest.files | ForEach-Object { $_.path }) + @("package-manifest.json")
} |
    ConvertTo-Json | Set-Content -LiteralPath (Join-Path $staging ".mdplus-native-install.json") -Encoding UTF8
# Check the copied bytes and directory identities at the swap boundary.
Assert-NativeInstallTarget $target
Assert-NativeInstallTarget $staging
Assert-NativeInstallTarget $backup
Assert-NativePlainTree $staging
foreach ($entry in $manifest.files) {
    $copied = [IO.Path]::GetFullPath((Join-Path $staging $entry.path))
    if (-not (Test-Path -LiteralPath $copied -PathType Leaf) -or (Get-Item -LiteralPath $copied).Length -ne $entry.bytes -or (Get-NativeSha256 $copied) -ne $entry.sha256) {
        throw "Staged package verification failed: $($entry.path)"
    }
}
$hadPrevious = Test-Path -LiteralPath $target
if ($hadPrevious) {
    Assert-NativePlainTree $target
    Assert-NativeInstallMarker $target
}
try {
    if ($hadPrevious) { Move-Item -LiteralPath $target -Destination $backup }
    Move-Item -LiteralPath $staging -Destination $target
} catch {
    if ((Test-Path -LiteralPath $backup) -and -not (Test-Path -LiteralPath $target)) {
        Move-Item -LiteralPath $backup -Destination $target
    }
    throw
}
if (-not $NoFileAssociations) {
    & (Join-Path $target "register-file-associations.ps1") -Executable $expectedExe
}
if (-not $NoShortcuts) {
    $menu = Join-Path ([Environment]::GetFolderPath("StartMenu")) "Programs\MDPlus.lnk"
    $shellObject = New-Object -ComObject WScript.Shell
    $shortcut = $shellObject.CreateShortcut($menu)
    $shortcut.TargetPath = $expectedExe
    $shortcut.WorkingDirectory = $target
    $shortcut.IconLocation = $expectedExe
    $shortcut.Save()
}
$uninstall = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\MDPlusNative"
if (-not $NoShortcuts -or -not $NoFileAssociations) {
    New-Item -Path $uninstall -Force | Out-Null
    New-ItemProperty -LiteralPath $uninstall -Name DisplayName -Value "MDPlus" -Force | Out-Null
    New-ItemProperty -LiteralPath $uninstall -Name InstallLocation -Value $target -Force | Out-Null
    New-ItemProperty -LiteralPath $uninstall -Name UninstallString -Value (Get-NativeUninstallCommand $target) -Force | Out-Null
}
if ($hadPrevious) { Write-Host "Previous installation retained for rollback: $backup" }
Write-Host "Installed: $expectedExe"
