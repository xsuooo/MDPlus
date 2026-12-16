"""Exercise the real installer without touching user shortcuts or associations."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


PROTOTYPE = Path(__file__).resolve().parents[1]
REPOSITORY = PROTOTYPE
EVIDENCE = REPOSITORY / ".build/installer-tests"
SHELLS = [path for name in ("powershell.exe", "pwsh.exe") if (path := shutil.which(name))]
SCRIPTS = (
    "install-native.ps1",
    "uninstall-native.ps1",
    "register-file-associations.ps1",
    "native-install-common.ps1",
)


@unittest.skipUnless(os.name == "nt" and SHELLS, "Windows PowerShell installer")
class InstallerTests(unittest.TestCase):
    def setUp(self):
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="case-", dir=EVIDENCE))
        self.assertTrue(self.root.resolve().is_relative_to(EVIDENCE.resolve()))
        # Keep these small fixtures as evidence. Real uninstall tests only remove
        # an explicitly named, marked child of this directory.

    def package(self, name: str, content: bytes = b"native executable fixture") -> Path:
        package = self.root / name
        package.mkdir()
        (package / "MDPlus.exe").write_bytes(content)
        for script in SCRIPTS:
            shutil.copyfile(PROTOTYPE / script, package / script)
        nested = package / "_internal"
        nested.mkdir()
        (nested / "resource.txt").write_text("offline resource", encoding="utf-8")
        self.write_manifest(package)
        return package

    def write_manifest(self, package: Path) -> None:
        files = [
            {
                "path": path.relative_to(package).as_posix(),
                "bytes": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
            for path in sorted(package.rglob("*"))
            if path.is_file() and path.name != "package-manifest.json"
        ]
        (package / "package-manifest.json").write_text(
            json.dumps({"format": 1, "name": "MDPlus", "files": files}), encoding="utf-8"
        )

    def run_script(self, shell: str, script: Path, *arguments: str, success: bool = True):
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script), *map(str, arguments)],
            cwd=REPOSITORY,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    def install(self, shell: str, package: Path, target: Path, *extra: str, success: bool = True):
        return self.run_script(
            shell, package / "install-native.ps1",
            "-SourceDirectory", package, "-InstallDirectory", target,
            "-NoShortcuts", "-NoFileAssociations", *extra, success=success,
        )

    def test_install_upgrade_and_uninstall_keep_rollback_and_sibling_documents(self):
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                package = self.package(f"package-{index}", b"version one")
                target = self.root / f"installed-{index}"
                document = self.root / f"notes-{index}.md"
                document.write_text("# User document", encoding="utf-8")
                self.install(shell, package, target)
                self.assertEqual((target / "MDPlus.exe").read_bytes(), b"version one")
                marker = json.loads((target / ".mdplus-native-install.json").read_text(encoding="utf-8-sig"))
                self.assertEqual(Path(marker["target"]), target)
                (package / "MDPlus.exe").write_bytes(b"version two")
                self.write_manifest(package)
                self.install(shell, package, target)
                self.assertEqual((target / "MDPlus.exe").read_bytes(), b"version two")
                previous = [
                    path for path in self.root.glob(".mdplus-native-previous-*")
                    if json.loads((path / ".mdplus-native-install.json").read_text(encoding="utf-8-sig"))["target"] == str(target)
                ]
                self.assertEqual(len(previous), 1)
                self.assertEqual((previous[0] / "MDPlus.exe").read_bytes(), b"version one")
                self.run_script(
                    shell, target / "uninstall-native.ps1",
                    "-NoShortcuts", "-NoFileAssociations",
                )
                self.assertFalse(target.exists())
                self.assertEqual(document.read_text(encoding="utf-8"), "# User document")
                self.assertTrue(previous[0].exists())

    def test_whatif_does_not_install_or_uninstall(self):
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                package = self.package(f"package-{index}")
                target = self.root / f"installed-{index}"
                self.install(shell, package, target, "-WhatIf")
                self.assertFalse(target.exists())
                self.install(shell, package, target)
                self.run_script(
                    shell, target / "uninstall-native.ps1", "-InstallDirectory", target,
                    "-NoShortcuts", "-NoFileAssociations", "-WhatIf",
                )
                self.assertTrue((target / "MDPlus.exe").is_file())

    def test_uninstall_preserves_unmanaged_documents_inside_installation(self):
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                package = self.package(f"package-{index}")
                target = self.root / f"installed-{index}"
                self.install(shell, package, target)
                notes = target / "notes"
                notes.mkdir()
                document = notes / "draft.md"
                document.write_text("# Keep my draft", encoding="utf-8")
                self.run_script(
                    shell, target / "uninstall-native.ps1", "-InstallDirectory", target,
                    "-NoShortcuts", "-NoFileAssociations",
                )
                self.assertEqual(document.read_text(encoding="utf-8"), "# Keep my draft")
                self.assertFalse((target / "MDPlus.exe").exists())
                self.assertFalse((target / "_internal").exists())
                self.assertFalse((target / ".mdplus-native-install.json").exists())

    def test_registered_uninstall_command_prefers_packaged_executable(self):
        command_script = self.root / "uninstall-command.ps1"
        common = str(PROTOTYPE / "native-install-common.ps1").replace("'", "''")
        command_script.write_text(
            "param([string]$Target, [string]$Output)\n"
            f". '{common}'\n"
            "Get-NativeUninstallCommand -Target $Target | Set-Content -LiteralPath $Output -Encoding UTF8\n",
            encoding="utf-8-sig",
        )
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                target = self.root / f"installed 中文 {index}"
                target.mkdir()
                uninstaller = target / "uninstall.exe"
                uninstaller.write_bytes(b"packaged uninstaller fixture")
                command_file = self.root / f"uninstall-command-{index}.txt"
                self.run_script(shell, command_script, "-Target", target, "-Output", command_file)
                command = command_file.read_text(encoding="utf-8-sig").strip()
                self.assertEqual(command, f'"{uninstaller}"')
                self.assertEqual(uninstaller.read_bytes(), b"packaged uninstaller fixture")

    def test_registered_uninstall_command_runs_with_restricted_inherited_policy(self):
        command_script = self.root / "uninstall-command.ps1"
        common = str(PROTOTYPE / "native-install-common.ps1").replace("'", "''")
        command_script.write_text(
            "param([string]$Target, [string]$Output)\n"
            f". '{common}'\n"
            "Get-NativeUninstallCommand -Target $Target | Set-Content -LiteralPath $Output -Encoding UTF8\n",
            encoding="utf-8-sig",
        )
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                package = self.package(f"package-{index}")
                target = self.root / f"installed 中文 {index}"
                self.install(shell, package, target)
                document = target / "keep.md"
                document.write_text("# Keep this document", encoding="utf-8")
                command_file = self.root / f"uninstall-command-{index}.txt"
                self.run_script(shell, command_script, "-Target", target, "-Output", command_file)
                command = command_file.read_text(encoding="utf-8-sig").strip()
                environment = os.environ.copy()
                environment["PSExecutionPolicyPreference"] = "Restricted"
                result = subprocess.run(
                    command + " -NoShortcuts -NoFileAssociations",
                    cwd=REPOSITORY,
                    env=environment,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertFalse((target / "MDPlus.exe").exists())
                self.assertEqual(document.read_text(encoding="utf-8"), "# Keep this document")

    def test_uninstall_rejects_marker_path_escape_before_any_removal(self):
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                package = self.package(f"package-{index}")
                target = self.root / f"installed-{index}"
                self.install(shell, package, target)
                document = self.root / f"outside-{index}.md"
                document.write_text("keep me", encoding="utf-8")
                marker = target / ".mdplus-native-install.json"
                identity = json.loads(marker.read_text(encoding="utf-8-sig"))
                identity["files"].append("../" + document.name)
                marker.write_text(json.dumps(identity), encoding="utf-8")
                result = self.run_script(
                    shell, target / "uninstall-native.ps1", "-InstallDirectory", target,
                    "-NoShortcuts", "-NoFileAssociations", success=False,
                )
                self.assertIn("outside its package files", result.stdout)
                self.assertEqual(document.read_text(encoding="utf-8"), "keep me")
                self.assertTrue((target / "MDPlus.exe").is_file())

    def test_corrupt_or_extra_package_files_are_rejected(self):
        for index, shell in enumerate(SHELLS):
            for kind in ("corrupt", "extra"):
                with self.subTest(shell=shell, kind=kind):
                    package = self.package(f"package-{index}-{kind}")
                    target = self.root / f"installed-{index}-{kind}"
                    if kind == "corrupt":
                        (package / "MDPlus.exe").write_bytes(b"modified")
                    else:
                        (package / "unverified.cmd").write_text("unexpected", encoding="utf-8")
                    result = self.install(shell, package, target, success=False)
                    self.assertIn("Package verification failed" if kind == "corrupt" else "Package contains an unverified file", result.stdout)
                    self.assertFalse(target.exists())
                    self.assertFalse(list(self.root.glob(".mdplus-native-staging-*")))

    def test_unmarked_or_mismatched_destination_is_preserved(self):
        for index, shell in enumerate(SHELLS):
            for kind in ("unmarked", "mismatched"):
                with self.subTest(shell=shell, kind=kind):
                    package = self.package(f"package-{index}-{kind}")
                    target = self.root / f"installed-{index}-{kind}"
                    target.mkdir()
                    document = target / "notes.md"
                    document.write_text("keep me", encoding="utf-8")
                    if kind == "mismatched":
                        (target / ".mdplus-native-install.json").write_text(
                            json.dumps({"format": 1, "target": str(self.root / "different")}), encoding="utf-8"
                        )
                    result = self.install(shell, package, target, success=False)
                    self.assertIn("not a marked" if kind == "unmarked" else "does not match", result.stdout)
                    result = self.run_script(
                        shell, PROTOTYPE / "uninstall-native.ps1", "-InstallDirectory", target,
                        "-NoShortcuts", "-NoFileAssociations", success=False,
                    )
                    self.assertIn("not a marked" if kind == "unmarked" else "does not match", result.stdout)
                    self.assertEqual(document.read_text(encoding="utf-8"), "keep me")

    def test_overlap_root_and_manifest_escape_are_rejected(self):
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                package = self.package(f"package-{index}")
                overlap = self.install(shell, package, package / "nested", success=False)
                self.assertIn("must not overlap", overlap.stdout)
                self.assertFalse((package / "nested").exists())
                root_result = self.install(shell, package, Path(self.root.anchor), success=False)
                self.assertIn("filesystem root", root_result.stdout)
                manifest_path = package / "package-manifest.json"
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest["files"][0]["path"] = "../outside.exe"
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                target = self.root / f"installed-{index}"
                result = self.install(shell, package, target, success=False)
                self.assertIn("path outside its directory", result.stdout)
                self.assertFalse(target.exists())

    def test_junction_targets_and_nested_junctions_are_rejected(self):
        create_junction = self.root / "create-junction.ps1"
        create_junction.write_text(
            'param([string]$Path, [string]$Target)\n'
            'New-Item -ItemType Junction -Path $Path -Target $Target -ErrorAction Stop | Out-Null\n',
            encoding="utf-8",
        )
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                package = self.package(f"package-{index}")
                target = self.root / f"installed-{index}"
                document_dir = self.root / f"documents-{index}"
                document_dir.mkdir()
                document = document_dir / "notes.md"
                document.write_text("keep me", encoding="utf-8")
                linked_target = self.root / f"junction-{index}"
                self.run_script(shell, create_junction, "-Path", linked_target, "-Target", document_dir)
                result = self.install(shell, package, linked_target, success=False)
                self.assertIn("reparse-point ancestor", result.stdout)
                self.install(shell, package, target)
                self.run_script(shell, create_junction, "-Path", target / "linked", "-Target", document_dir)
                result = self.run_script(
                    shell, PROTOTYPE / "uninstall-native.ps1", "-InstallDirectory", target,
                    "-NoShortcuts", "-NoFileAssociations", success=False,
                )
                self.assertIn("contains a reparse point", result.stdout)
                self.assertEqual(document.read_text(encoding="utf-8"), "keep me")
                self.assertTrue((target / "MDPlus.exe").is_file())

    def test_open_with_registration_supports_dry_run(self):
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                package = self.package(f"package-{index}")
                result = self.run_script(
                    shell, package / "register-file-associations.ps1", "-Executable", package / "MDPlus.exe", "-WhatIf",
                )
                self.assertIn("Register MDPlus in Open With", result.stdout)

    def test_open_with_registration_and_removal_preserve_other_applications(self):
        for index, shell in enumerate(SHELLS):
            with self.subTest(shell=shell):
                package = self.package(f"package-{index}")
                script = self.root / f"check-associations-{index}.ps1"
                output = self.root / f"associations-{index}.json"
                script.write_text(
                    "param([string]$RegistrationScript, [string]$Executable, [string]$Output)\n"
                    "$ErrorActionPreference = 'Stop'\n"
                    "$relative = 'Software\\MDPlusNativeInstallerTests-' + [Guid]::NewGuid().ToString('N')\n"
                    "$root = 'HKCU:\\' + $relative\n"
                    "function Capture-Existing {\n"
                    "  $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey($relative + '\\.txt\\OpenWithProgids')\n"
                    "  try {\n"
                    "    @($key.GetValueNames() | Where-Object { $_ -ne 'MDPlus.Native.Markdown' } | Sort-Object | ForEach-Object {\n"
                    "      [ordered]@{ name=$_; kind=$key.GetValueKind($_).ToString(); data=$key.GetValue($_) }\n"
                    "    }) | ConvertTo-Json -Depth 5 -Compress\n"
                    "  } finally { $key.Dispose() }\n"
                    "}\n"
                    "try {\n"
                    "  $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey($relative + '\\.txt\\OpenWithProgids')\n"
                    "  try {\n"
                    "    $key.SetValue('ExistingEmpty', [byte[]]@(), [Microsoft.Win32.RegistryValueKind]::None)\n"
                    "    $key.SetValue('ExistingBinary', [byte[]]@(1,2,3), [Microsoft.Win32.RegistryValueKind]::Binary)\n"
                    "    $key.SetValue('ExistingText', 'keep this app', [Microsoft.Win32.RegistryValueKind]::String)\n"
                    "  } finally { $key.Dispose() }\n"
                    "  $before = Capture-Existing\n"
                    "  & $RegistrationScript -Executable $Executable -RegistryRoot $root | Out-Null\n"
                    "  $registered = Capture-Existing\n"
                    "  $installed = (Get-Item -LiteralPath ($root + '\\.txt\\OpenWithProgids')).GetValueNames() -contains 'MDPlus.Native.Markdown'\n"
                    "  & $RegistrationScript -Executable $Executable -RegistryRoot $root -Remove | Out-Null\n"
                    "  $after = Capture-Existing\n"
                    "  $removed = -not ((Get-Item -LiteralPath ($root + '\\.txt\\OpenWithProgids')).GetValueNames() -contains 'MDPlus.Native.Markdown')\n"
                    "  [ordered]@{ before=$before; registered=$registered; after=$after; installed=$installed; removed=$removed } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $Output -Encoding UTF8\n"
                    "} finally {\n"
                    "  if ($relative -notmatch '^Software\\\\MDPlusNativeInstallerTests-[0-9a-f]{32}$') { throw 'Invalid isolated registry test root.' }\n"
                    "  [Microsoft.Win32.Registry]::CurrentUser.DeleteSubKeyTree($relative, $false)\n"
                    "}\n",
                    encoding="utf-8-sig",
                )
                self.run_script(
                    shell, script, "-RegistrationScript", package / "register-file-associations.ps1",
                    "-Executable", package / "MDPlus.exe", "-Output", output,
                )
                result = json.loads(output.read_text(encoding="utf-8-sig"))
                self.assertEqual(json.loads(result["before"]), json.loads(result["registered"]))
                self.assertEqual(json.loads(result["before"]), json.loads(result["after"]))
                self.assertTrue(result["installed"])
                self.assertTrue(result["removed"])

    def test_nsis_uses_sysnative_powershell_and_common_detects_running_process_via_cim(self):
        nsi = (PROTOTYPE / "native-installer.nsi").read_text(encoding="utf-8")
        self.assertIn(r"$WINDIR\Sysnative\WindowsPowerShell\v1.0\powershell.exe", nsi)
        self.assertNotIn(r'"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoProfile', nsi)
        common = str(PROTOTYPE / "native-install-common.ps1").replace("'", "''")
        probe = self.root / "check-not-running.ps1"
        probe.write_text(
            "param([string]$Target)\n"
            "$ErrorActionPreference = 'Stop'\n"
            f". '{common}'\n"
            "function Get-Process { [pscustomobject]@{ Path = $null } }\n"
            "function Get-CimInstance { [pscustomobject]@{ ExecutablePath = $Target } }\n"
            "Assert-NativeNotRunning -Executable $Target -Message 'Active process detected.'\n",
            encoding="utf-8-sig",
        )
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = self.run_script(shell, probe, "-Target", self.root / "MDPlus.exe", success=False)
                self.assertIn("Active process detected.", result.stdout)


if __name__ == "__main__":
    unittest.main()
