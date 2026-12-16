#Requires -Version 7.0
param(
    [Parameter(Mandatory = $true)][string]$InstallerDirectory,
    [Parameter(Mandatory = $true)][string]$EvidenceDirectory
)

$ErrorActionPreference = 'Stop'
$repository = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../..'))
. (Join-Path $repository 'native-install-common.ps1')
$build = Get-NativeAbsolutePath $InstallerDirectory
$evidence = Get-NativeAbsolutePath $EvidenceDirectory
if (-not $evidence.StartsWith($repository + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw 'Delivery evidence must be inside this repository.'
}
Assert-NativeInstallTarget $evidence
if (Test-Path -LiteralPath $evidence) { throw 'Choose a new delivery evidence directory.' }
$manifest = Get-Content -LiteralPath (Join-Path $build 'installer-manifest.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.format -ne 1 -or $manifest.name -ne 'MDPlus EXE installer' -or $manifest.browserRuntime -ne $false) {
    throw 'Expected a browser-free native installer manifest.'
}

function Assert-ManifestFile($Root, $Entry) {
    $path = [IO.Path]::GetFullPath((Join-Path $Root $Entry.path))
    if (-not $path.StartsWith($Root + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Manifest path escapes its directory.'
    }
    if ((Get-NativeSha256 $path) -cne $Entry.sha256) { throw "Digest mismatch: $path" }
    if ($null -ne $Entry.bytes -and (Get-Item -LiteralPath $path).Length -ne $Entry.bytes) { throw "Size mismatch: $path" }
}

Assert-ManifestFile $build $manifest.installer
Assert-ManifestFile $build $manifest.application
foreach ($entry in $manifest.source.inputs) { Assert-ManifestFile $repository $entry }
$payload = Join-Path $build 'application/MDPlus'
if ((Get-NativeSha256 (Join-Path $payload 'package-manifest.json')) -cne $manifest.packageManifestSha256) {
    throw 'Package manifest digest does not match the build.'
}
$package = Get-Content -LiteralPath (Join-Path $payload 'package-manifest.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $package.files -or $package.browserRuntime -ne $false) { throw 'Invalid native package manifest.' }
foreach ($entry in $package.files) { Assert-ManifestFile $payload $entry }

New-Item -ItemType Directory -Path $evidence | Out-Null
$target = Join-Path $evidence 'installed 中文 space'
$profile = Join-Path $evidence 'profile'
$runtime = Join-Path $evidence 'runtime'
$temporary = Join-Path $evidence 'temp'
New-Item -ItemType Directory -Path $profile, $runtime, $temporary | Out-Null
$document = Join-Path $evidence '用户文稿.md'
[IO.File]::WriteAllText($document, "# 交付验收`r`n`r`n中文 **正文**。`r`n", [Text.UTF8Encoding]::new($false))
$documentHash = Get-NativeSha256 $document
$sentinel = Join-Path $profile 'keep.txt'
[IO.File]::WriteAllText($sentinel, 'retain profile', [Text.UTF8Encoding]::new($false))
$savedEnvironment = @{}
foreach ($name in @('TEMP', 'TMP', 'QT_QPA_PLATFORM', 'MDPLUS_NATIVE_RUNTIME_DIR', 'PYTHONPATH', 'PYTHONHOME', 'MDPLUS_NATIVE_CORE', 'MDPLUS_NODE')) {
    $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
$results = [Collections.Generic.List[object]]::new()

function Invoke-DeliveryProcess([string]$Executable, [string[]]$Arguments, [string]$Name, [string]$NsisInstallDirectory) {
    $startedAt = [DateTime]::UtcNow
    Write-Host ("[{0}] Starting {1}: {2}" -f $startedAt.ToString('o'), $Name, $Executable)
    $start = [Diagnostics.ProcessStartInfo]::new($Executable)
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $captureLogs = -not [bool]$NsisInstallDirectory
    if ($NsisInstallDirectory) {
        # NSIS consumes the unquoted remainder of the command line after /D=.
        # ArgumentList quotes a path containing spaces, so NSIS misses the override.
        $start.Arguments = "/S /NOINTEGRATION /D=$NsisInstallDirectory"
    } else {
        foreach ($argument in $Arguments) { $start.ArgumentList.Add($argument) }
        $start.RedirectStandardOutput = $true
        $start.RedirectStandardError = $true
        $start.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
        $start.StandardErrorEncoding = [Text.UTF8Encoding]::new($false)
    }
    $stdoutPath = Join-Path $evidence ($Name + '.stdout.log')
    $stderrPath = Join-Path $evidence ($Name + '.stderr.log')
    $stdoutBuf = [Text.StringBuilder]::new()
    $stderrBuf = [Text.StringBuilder]::new()
    $process = [Diagnostics.Process]::Start($start)
    if ($captureLogs) {
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
    }
    try {
        if (-not $process.WaitForExit(180000)) {
            $pidValue = $process.Id
            $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $pidValue" -ErrorAction SilentlyContinue | ForEach-Object { "$($_.ProcessId):$($_.Name) $($_.CommandLine)" })
            $process.Kill($true)
            if ($captureLogs) {
                if ($stdoutTask.Wait(3000)) { [void]$stdoutBuf.Append($stdoutTask.Result) }
                if ($stderrTask.Wait(3000)) { [void]$stderrBuf.Append($stderrTask.Result) }
                [IO.File]::WriteAllText($stdoutPath, $stdoutBuf.ToString(), [Text.UTF8Encoding]::new($false))
                [IO.File]::WriteAllText($stderrPath, $stderrBuf.ToString(), [Text.UTF8Encoding]::new($false))
            }
            Write-Host "[$Name] Timed out after 180s. Children: $($children -join ' | ')"
            if ($stderrBuf.Length -gt 0) { Write-Host "[$Name] STDERR: $($stderrBuf.ToString())" }
            if ($stdoutBuf.Length -gt 0) { Write-Host "[$Name] STDOUT: $($stdoutBuf.ToString())" }
            throw "$Name timed out."
        }
        if ($captureLogs) {
            if ($stdoutTask.Wait(5000)) { [void]$stdoutBuf.Append($stdoutTask.Result) }
            if ($stderrTask.Wait(5000)) { [void]$stderrBuf.Append($stderrTask.Result) }
            [IO.File]::WriteAllText($stdoutPath, $stdoutBuf.ToString(), [Text.UTF8Encoding]::new($false))
            [IO.File]::WriteAllText($stderrPath, $stderrBuf.ToString(), [Text.UTF8Encoding]::new($false))
        }
        $elapsed = ([DateTime]::UtcNow - $startedAt).TotalSeconds
        Write-Host ("[{0}] Finished {1} in {2:N1}s (exit={3})" -f [DateTime]::UtcNow.ToString('o'), $Name, $elapsed, $process.ExitCode)
        if ($process.ExitCode -ne 0) {
            if ($stderrBuf.Length -gt 0) { Write-Host "[$Name] STDERR: $($stderrBuf.ToString())" }
            if ($stdoutBuf.Length -gt 0) { Write-Host "[$Name] STDOUT: $($stdoutBuf.ToString())" }
            throw "$Name exited with $($process.ExitCode)."
        }
        $results.Add([ordered]@{ name = $Name; exitCode = $process.ExitCode })
    } finally { $process.Dispose() }
}

function Assert-InstalledPackage {
    Assert-NativeInstallTarget $target
    Assert-NativePlainTree $target
    Assert-NativeInstallMarker $target
    foreach ($entry in $package.files) { Assert-ManifestFile $target $entry }
    if ((Get-NativeSha256 (Join-Path $target 'package-manifest.json')) -cne $manifest.packageManifestSha256) {
        throw 'Installed package manifest differs.'
    }
}

function Wait-NativeDeliveryState([bool]$Installed, [string]$Stage) {
    $marker = Join-Path $target '.mdplus-native-install.json'
    $deadline = [DateTime]::UtcNow.AddSeconds(180)
    while ((Test-Path -LiteralPath $marker) -ne $Installed) {
        if ([DateTime]::UtcNow -gt $deadline) { throw "$Stage did not finish creating the installation marker." }
        Start-Sleep -Milliseconds 200
    }
}

try {
    $env:TEMP = $temporary
    $env:TMP = $temporary
    $env:QT_QPA_PLATFORM = 'offscreen'
    $env:MDPLUS_NATIVE_RUNTIME_DIR = $runtime
    foreach ($name in @('PYTHONPATH', 'PYTHONHOME', 'MDPLUS_NATIVE_CORE', 'MDPLUS_NODE')) {
        [Environment]::SetEnvironmentVariable($name, $null, 'Process')
    }
    $setup = Join-Path $build $manifest.installer.path
    Invoke-DeliveryProcess $setup @() 'install' -NsisInstallDirectory $target
    Wait-NativeDeliveryState $true 'Install'
    Assert-InstalledPackage
    $inside = Join-Path $target 'keep.md'
    [IO.File]::WriteAllText($inside, '# keep user document', [Text.UTF8Encoding]::new($false))
    $insideHash = Get-NativeSha256 $inside
    Invoke-DeliveryProcess $setup @() 'upgrade' -NsisInstallDirectory $target
    Wait-NativeDeliveryState $true 'Upgrade'
    Assert-InstalledPackage
    $previous = @(Get-ChildItem -LiteralPath $evidence -Directory -Force | Where-Object Name -Like '.mdplus-native-previous-*')
    if ($previous.Count -ne 1) { throw 'Expected one rollback directory.' }
    if ((Get-NativeSha256 (Join-Path $previous[0].FullName 'keep.md')) -cne $insideHash) { throw 'Upgrade lost the previous document.' }
    foreach ($entry in $package.files) { Assert-ManifestFile $previous[0].FullName $entry }
    # Also verify uninstall preserves a document added to the active installation.
    [IO.File]::WriteAllText($inside, '# keep user document', [Text.UTF8Encoding]::new($false))
    $insideHash = Get-NativeSha256 $inside
    $exe = Join-Path $target 'MDPlus.exe'
    $smoke = Join-Path $evidence 'smoke'
    Invoke-DeliveryProcess $exe @('--smoke', '--output', $smoke, '--data-dir', $profile) 'packaged-smoke'
    $ready = Get-Content -LiteralPath (Join-Path $smoke 'ready.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $ready.source_unchanged -or $ready.render_errors.Count -ne 0 -or $ready.special_nodes -lt 1 -or $ready.image_nodes -lt 1 -or $ready.loaded_image_nodes -ne $ready.image_nodes -or $ready.renderer.browser_dependency -ne $false) {
        throw 'Packaged mixed document did not render completely.'
    }
    foreach ($name in @('mixed.html', 'mixed.pdf', 'window.png')) {
        if ((Get-Item -LiteralPath (Join-Path $smoke $name)).Length -eq 0) { throw "Empty smoke output: $name" }
    }
    $probe = Join-Path $evidence 'open'
    Invoke-DeliveryProcess $exe @('--file', $document, '--data-dir', $profile, '--probe-dir', $probe, '--exit-after', '0.1') 'packaged-open'
    $opened = Get-Content -LiteralPath (Join-Path $probe 'ready.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($opened.startup_path -ne 'normal' -or -not $opened.startup_complete -or -not $opened.source_unchanged -or $opened.pages.Count -ne 1 -or $opened.pages[0].source_sha256 -cne $documentHash) {
        throw 'Packaged file open did not preserve the document.'
    }
    Invoke-DeliveryProcess (Join-Path $target 'uninstall.exe') @('/S', '/NOINTEGRATION') 'uninstall'
    # NSIS hands off to a temporary process. Its owned files must disappear;
    # the original EXE exiting alone does not prove uninstall completion.
    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    while (Test-Path -LiteralPath (Join-Path $target '.mdplus-native-install.json')) {
        if ([DateTime]::UtcNow -gt $deadline) { throw 'Uninstall did not remove its installation marker.' }
        Start-Sleep -Milliseconds 100
    }
    foreach ($entry in $package.files) {
        if (Test-Path -LiteralPath (Join-Path $target $entry.path)) { throw "Uninstall retained owned file: $($entry.path)" }
    }
    if ((Get-NativeSha256 $inside) -cne $insideHash -or (Get-NativeSha256 $document) -cne $documentHash -or [IO.File]::ReadAllText($sentinel) -cne 'retain profile') {
        throw 'Delivery changed a user document or removed the profile.'
    }
    [ordered]@{
        status = 'passed'; installerSha256 = $manifest.installer.sha256
        applicationSha256 = $manifest.application.sha256; sourceInputs = $manifest.source.inputs.Count
        verifiedPackageFiles = $package.files.Count; integration = 'disabled'
        qtPlatform = $ready.platform; processes = $results; rollback = $previous[0].Name
        documentsAndProfilePreserved = $true
    } | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $evidence 'verification.json') -Encoding UTF8
    Write-Host "Native delivery passed: $evidence"
} finally {
    foreach ($name in $savedEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($name, $savedEnvironment[$name], 'Process')
    }
}
