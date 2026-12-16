[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$InstallDirectory,
    [switch]$NoShortcuts,
    [switch]$NoFileAssociations
)

$ErrorActionPreference = "Stop"
if (-not $InstallDirectory) { $InstallDirectory = $PSScriptRoot }
. (Join-Path $PSScriptRoot "native-install-common.ps1")
$target = Get-NativeAbsolutePath $InstallDirectory
Assert-NativeInstallTarget $target
Assert-NativePlainTree $target
Assert-NativeInstallMarker $target
$marker = Join-Path $target ".mdplus-native-install.json"
$identity = Get-Content -LiteralPath $marker -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $identity.files) { throw "Installation marker does not list owned package files." }
$owned = New-Object 'System.Collections.Generic.HashSet[string]' ([StringComparer]::OrdinalIgnoreCase)
foreach ($relative in $identity.files) {
    if (-not ($relative -is [string]) -or [IO.Path]::IsPathRooted($relative) -or $relative.Contains(':')) {
        throw "Installation marker contains an invalid relative path."
    }
    $file = [IO.Path]::GetFullPath((Join-Path $target $relative))
    if (-not $file.StartsWith($target + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase) -or $file -eq $marker) {
        throw "Installation marker contains a path outside its package files."
    }
    [void]$owned.Add($file)
}
$exe = Join-Path $target "MDPlus.exe"
Assert-NativeNotRunning -Executable $exe -Message "Close MDPlus before uninstalling."
if (-not $PSCmdlet.ShouldProcess($target, "Remove installed application files; retain documents and application data")) { return }
if (-not $NoFileAssociations) {
    & (Join-Path $target "register-file-associations.ps1") -Executable $exe -Remove
}
if (-not $NoShortcuts) {
    $menu = Join-Path ([Environment]::GetFolderPath("StartMenu")) "Programs\MDPlus.lnk"
    if (Test-Path -LiteralPath $menu) {
        $shellObject = New-Object -ComObject WScript.Shell
        $shortcut = $shellObject.CreateShortcut($menu)
        if ($shortcut.TargetPath -eq $exe) { Remove-Item -LiteralPath $menu }
    }
}
$uninstall = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\MDPlusNative"
if ((-not $NoShortcuts -or -not $NoFileAssociations) -and (Test-Path -LiteralPath $uninstall)) {
    $registration = Get-ItemProperty -LiteralPath $uninstall
    if ($registration.InstallLocation -eq $target) { Remove-Item -LiteralPath $uninstall }
}
# Recheck the exact absolute target immediately before removing owned files.
Assert-NativeInstallTarget $target
Assert-NativePlainTree $target
Assert-NativeInstallMarker $target
foreach ($file in $owned) {
    if (Test-Path -LiteralPath $file -PathType Leaf) { Remove-Item -LiteralPath $file }
}
Remove-Item -LiteralPath $marker
# Unknown files may be user documents. Only empty directories are removed.
foreach ($directory in (Get-ChildItem -LiteralPath $target -Recurse -Directory -Force | Sort-Object { $_.FullName.Length } -Descending)) {
    if (-not (Get-ChildItem -LiteralPath $directory.FullName -Force | Select-Object -First 1)) {
        Remove-Item -LiteralPath $directory.FullName
    }
}
if (-not (Get-ChildItem -LiteralPath $target -Force | Select-Object -First 1)) {
    Remove-Item -LiteralPath $target
}
Write-Host "Removed application files. Documents and application data were retained."
