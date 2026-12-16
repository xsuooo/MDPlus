Unicode true
RequestExecutionLevel user
ManifestSupportedOS all
ManifestDPIAware true
SetCompressor /SOLID lzma
SetCompressorDictSize 32
CRCCheck on

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "x64.nsh"

!ifndef OUTPUT_FILE
  !error "OUTPUT_FILE is required"
!endif
!ifndef PRODUCT_VERSION
  !error "PRODUCT_VERSION is required"
!endif
!ifndef BUILD_DATE
  !error "BUILD_DATE is required"
!endif

Name "MDPlus"
Caption "MDPlus ${PRODUCT_VERSION}"
OutFile "${OUTPUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\MDPlus"
Icon "assets\icons\icon.ico"
UninstallIcon "assets\icons\icon.ico"
VIProductVersion "${PRODUCT_VERSION}.0"
VIAddVersionKey "ProductName" "MDPlus"
VIAddVersionKey "ProductVersion" "${PRODUCT_VERSION} (${BUILD_DATE})"
VIAddVersionKey "FileDescription" "MDPlus 安装程序"
VIAddVersionKey "FileVersion" "${PRODUCT_VERSION}.0"
VIAddVersionKey "CompanyName" "MDPlus Team"
VIAddVersionKey "LegalCopyright" "MDPlus contributors"

ShowInstDetails show
!define MUI_ABORTWARNING
!define MUI_ICON "assets\icons\icon.ico"
!define MUI_UNICON "assets\icons\icon.ico"

!ifndef GENERATE_UNINSTALLER
  !ifndef PAYLOAD_DIRECTORY
    !error "PAYLOAD_DIRECTORY is required"
  !endif
  !define MUI_WELCOMEPAGE_TITLE "安装 MDPlus"
  !define MUI_WELCOMEPAGE_TEXT "安装原生 Markdown 桌面编辑器，包含离线字体、公式和图表支持。$\r$\n$\r$\n安装前请保存文稿并关闭 MDPlus。升级时会保留旧安装目录以便回退。$\r$\n$\r$\n点击“下一步”继续。"
  !insertmacro MUI_PAGE_WELCOME
  !insertmacro MUI_PAGE_DIRECTORY
  !insertmacro MUI_PAGE_INSTFILES
  !define MUI_FINISHPAGE_TITLE "MDPlus 安装完成"
  !define MUI_FINISHPAGE_TEXT "可以从开始菜单启动 MDPlus。$\r$\n$\r$\n卸载入口位于 Windows 设置的“已安装的应用”，也可运行安装目录中的 uninstall.exe。"
  !define MUI_FINISHPAGE_RUN "$INSTDIR\MDPlus.exe"
  !define MUI_FINISHPAGE_RUN_NOTCHECKED
  !define MUI_FINISHPAGE_RUN_TEXT "启动 MDPlus"
  !insertmacro MUI_PAGE_FINISH
!endif

!ifdef GENERATE_UNINSTALLER
  ShowUninstDetails show
  !insertmacro MUI_UNPAGE_CONFIRM
  !insertmacro MUI_UNPAGE_INSTFILES
  !insertmacro MUI_UNPAGE_FINISH
!endif
!insertmacro MUI_LANGUAGE "SimpChinese"

Var IntegrationArguments
Var Parameters
Var IntegrationOption
Var PowerShellExe

!macro ResolvePowerShell outVar
  IfFileExists "$WINDIR\Sysnative\WindowsPowerShell\v1.0\powershell.exe" 0 +3
    StrCpy ${outVar} "$WINDIR\Sysnative\WindowsPowerShell\v1.0\powershell.exe"
    Goto +2
    StrCpy ${outVar} "$SYSDIR\WindowsPowerShell\v1.0\powershell.exe"
!macroend

!macro ReadIntegrationArguments
  StrCpy $IntegrationArguments ""
  ${GetParameters} $Parameters
  ClearErrors
  ${GetOptions} $Parameters "/NOINTEGRATION" $IntegrationOption
  ${IfNot} ${Errors}
    StrCpy $IntegrationArguments " -NoShortcuts -NoFileAssociations"
  ${EndIf}
!macroend

Function .onInit
  SetShellVarContext current
  ${IfNot} ${RunningX64}
    MessageBox MB_OK|MB_ICONSTOP "MDPlus 需要 64 位 Windows。" /SD IDOK
    SetErrorLevel 2
    Quit
  ${EndIf}
  !insertmacro ReadIntegrationArguments
FunctionEnd

!ifdef GENERATE_UNINSTALLER
  Function un.onInit
    SetShellVarContext current
    !insertmacro ReadIntegrationArguments
  FunctionEnd
!endif

!ifdef GENERATE_UNINSTALLER
  !ifndef UNINSTALLER_FILE
    !error "UNINSTALLER_FILE is required"
  !endif
  SilentInstall silent
  Section
    WriteUninstaller "${UNINSTALLER_FILE}"
    SetErrorLevel 0
    Quit
  SectionEnd
!else
  Section "MDPlus" SEC_NATIVE
    SetDetailsPrint textonly
    DetailPrint "正在解压程序、离线字体与渲染组件……"
    InitPluginsDir
    ClearErrors
    SetOutPath "$PLUGINSDIR\payload"
    File /r "${PAYLOAD_DIRECTORY}\*"
    ${If} ${Errors}
      SetErrorLevel 2
      MessageBox MB_OK|MB_ICONSTOP "安装包解压失败，请检查磁盘空间后重试。" /SD IDOK
      Abort
    ${EndIf}
    DetailPrint "正在校验并安装全部文件，请稍候……"
    SetDetailsPrint both
    !insertmacro ResolvePowerShell $PowerShellExe
    nsExec::ExecToStack /TIMEOUT=900000 '"$PowerShellExe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\payload\install-native.ps1" -SourceDirectory "$PLUGINSDIR\payload" -InstallDirectory "$INSTDIR"$IntegrationArguments'
    Pop $0
    Pop $1
    DetailPrint "$1"
    ${If} $0 != 0
      SetErrorLevel 2
      MessageBox MB_OK|MB_ICONSTOP "安装未完成。请保存文稿、关闭 MDPlus 后重试。$\r$\n$\r$\n$1" /SD IDOK
      Abort
    ${EndIf}
    SetErrorLevel 0
  SectionEnd
!endif

!ifdef GENERATE_UNINSTALLER
  Section "Uninstall"
    InitPluginsDir
    SetOutPath "$PLUGINSDIR"
    File "uninstall-native.ps1"
    File "native-install-common.ps1"
    File "register-file-associations.ps1"
    DetailPrint "正在卸载程序，保留文稿和应用数据……"
    !insertmacro ResolvePowerShell $PowerShellExe
    nsExec::ExecToStack /TIMEOUT=900000 '"$PowerShellExe" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\uninstall-native.ps1" -InstallDirectory "$INSTDIR"$IntegrationArguments'
    Pop $0
    Pop $1
    DetailPrint "$1"
    ${If} $0 != 0
      SetErrorLevel 2
      MessageBox MB_OK|MB_ICONSTOP "卸载未完成。请关闭 MDPlus 后重试。$\r$\n$\r$\n$1" /SD IDOK
      Abort
    ${EndIf}
    SetErrorLevel 0
  SectionEnd
!endif
