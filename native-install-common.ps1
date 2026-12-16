function Get-NativeAbsolutePath {
    param([Parameter(Mandatory = $true)][string]$Path)
    $absolute = [IO.Path]::GetFullPath($Path)
    $root = [IO.Path]::GetPathRoot($absolute)
    if ($absolute -eq $root) { return $root }
    return $absolute.TrimEnd('\', '/')
}

function Get-NativeSha256 {
    param([Parameter(Mandatory = $true)][string]$Path)
    $algorithm = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($Path)
    try {
        return [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace("-", "").ToLowerInvariant()
    } finally {
        $stream.Dispose()
        $algorithm.Dispose()
    }
}

function Get-NativeUninstallCommand {
    param([Parameter(Mandatory = $true)][string]$Target)
    $absolute = Get-NativeAbsolutePath $Target
    $executable = Join-Path $absolute "uninstall.exe"
    if (Test-Path -LiteralPath $executable -PathType Leaf) { return '"' + $executable + '"' }
    $script = Join-Path $absolute "uninstall-native.ps1"
    # This flag applies only to the uninstaller process. A fresh Windows
    # PowerShell host can otherwise refuse the unsigned local script even when
    # the installer ran successfully in PowerShell 7.
    return 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "' + $script + '" -InstallDirectory "' + $absolute + '"'
}

function Assert-NativeInstallTarget {
    param([Parameter(Mandatory = $true)][string]$Target)
    if ($Target -eq [IO.Path]::GetPathRoot($Target) -or -not [IO.Path]::GetDirectoryName($Target)) {
        throw "A drive or filesystem root cannot be an installation target."
    }
    # Check each existing ancestor before a move or recursive removal, so an
    # apparent child path cannot resolve through a junction into another tree.
    $ancestor = $Target
    while ($ancestor) {
        if (Test-Path -LiteralPath $ancestor) {
            $item = Get-Item -LiteralPath $ancestor -Force
            if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw "Installation target contains a file or reparse-point ancestor: $ancestor"
            }
        }
        $ancestor = [IO.Path]::GetDirectoryName($ancestor)
    }
}

function Assert-NativePlainTree {
    param([Parameter(Mandatory = $true)][string]$Root)
    $rootItem = Get-Item -LiteralPath $Root -Force
    if (-not $rootItem.PSIsContainer -or ($rootItem.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "A package or installation must be a regular directory: $Root"
    }
    $pending = New-Object 'System.Collections.Generic.Stack[string]'
    $pending.Push($Root)
    while ($pending.Count) {
        foreach ($entry in (Get-ChildItem -LiteralPath $pending.Pop() -Force)) {
            if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Package or installation contains a reparse point: $($entry.FullName)"
            }
            if ($entry.PSIsContainer) { $pending.Push($entry.FullName) }
        }
    }
}

function Assert-NativeNotRunning {
    param(
        [Parameter(Mandatory = $true)][string]$Executable,
        [Parameter(Mandatory = $true)][string]$Message
    )
    $expected = Get-NativeAbsolutePath $Executable
    $active = @(Get-Process -Name MDPlusNative -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and (Get-NativeAbsolutePath $_.Path) -eq $expected })
    if (-not $active.Count) {
        $active = @(Get-CimInstance -ClassName Win32_Process -Filter "Name = 'MDPlusNative.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.ExecutablePath -and (Get-NativeAbsolutePath $_.ExecutablePath) -eq $expected })
    }
    if ($active.Count) { throw $Message }
}

function Assert-NativeInstallMarker {
    param([Parameter(Mandatory = $true)][string]$Target)
    $marker = Join-Path $Target ".mdplus-native-install.json"
    if (-not (Test-Path -LiteralPath $marker -PathType Leaf)) {
        throw "This directory is not a marked MDPlus Native installation."
    }
    $identity = Get-Content -LiteralPath $marker -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($identity.format -ne 1 -or -not $identity.target -or (Get-NativeAbsolutePath $identity.target) -ne $Target) {
        throw "Installation marker does not match the absolute target."
    }
}
