[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$Executable,
    [switch]$Remove,
    [string]$RegistryRoot = "HKCU:\Software\Classes"
)

$ErrorActionPreference = "Stop"
if (-not $Executable) { $Executable = Join-Path $PSScriptRoot "MDPlus.exe" }
$exe = [IO.Path]::GetFullPath($Executable)
$progId = "MDPlus.Native.Markdown"
$applicationKey = Join-Path $RegistryRoot $progId

if ($Remove) {
    if (Test-Path -LiteralPath $applicationKey) {
        $commandKey = Join-Path $applicationKey "shell\open\command"
        $current = if (Test-Path -LiteralPath $commandKey) { (Get-Item -LiteralPath $commandKey).GetValue("") } else { "" }
        if ($current -and $current -ne ('"' + $exe + '" --file "%1"')) {
            throw "File association belongs to another installation; it was not removed."
        }
        if ($PSCmdlet.ShouldProcess($applicationKey, "Remove this installation's Open With registration")) {
            Remove-Item -LiteralPath $applicationKey -Recurse
        }
    }
    foreach ($extension in @(".md", ".markdown", ".txt")) {
        $openWith = Join-Path $RegistryRoot "$extension\OpenWithProgids"
        if (Test-Path -LiteralPath $openWith) {
            if ($PSCmdlet.ShouldProcess($openWith, "Remove MDPlus entry")) {
                Remove-ItemProperty -LiteralPath $openWith -Name $progId -ErrorAction SilentlyContinue
            }
        }
    }
    return
}

if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw "Application does not exist: $exe" }
if ($PSCmdlet.ShouldProcess($applicationKey, "Register MDPlus in Open With")) {
    if (-not (Test-Path -LiteralPath $applicationKey)) { New-Item -Path $applicationKey -Force | Out-Null }
    Set-Item -LiteralPath $applicationKey -Value "MDPlus Markdown document"
    $icon = Join-Path $applicationKey "DefaultIcon"
    if (-not (Test-Path -LiteralPath $icon)) { New-Item -Path $icon -Force | Out-Null }
    Set-Item -LiteralPath $icon -Value ('"' + $exe + '",0')
    $command = Join-Path $applicationKey "shell\open\command"
    if (-not (Test-Path -LiteralPath $command)) { New-Item -Path $command -Force | Out-Null }
    Set-Item -LiteralPath $command -Value ('"' + $exe + '" --file "%1"')
    foreach ($extension in @(".md", ".markdown", ".txt")) {
        $openWith = Join-Path $RegistryRoot "$extension\OpenWithProgids"
        if (-not (Test-Path -LiteralPath $openWith)) { New-Item -Path $openWith -Force | Out-Null }
        New-ItemProperty -LiteralPath $openWith -Name $progId -PropertyType Binary -Value ([byte[]]@()) -Force | Out-Null
    }
}
