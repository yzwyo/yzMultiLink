; yzMultiLink 安装程序（NSIS 3.10，Unicode）
; 体积：仅比主程序大几百 KB —— 不再是"内嵌 Qt 运行时"的 106 MB。
; 卸载由 NSIS 原生流程完成：提权 → 删文件/目录/注册表 → 不留残留。

Unicode true
SetCompressor /SOLID lzma
SetCompressorDictSize 32

!define APP_NAME      "yzMultiLink"
!define APP_TITLE     "yzMultiLink 多链路聚合客户端"
!define APP_VERSION   "1.8.5"
!define APP_PUBLISHER "yzwyo"
!define APP_EXE       "yzMultiLink.exe"
!define APP_URL       "https://github.com/yzwyo"
!define UNINST_KEY    "Software\Microsoft\Windows\CurrentVersion\Uninstall\yzMultiLink"

Name "${APP_TITLE}"
BrandingText "${APP_TITLE}"
; 用 makensis /DTEST_USER 编译出的版本不需要提权（注册表写 HKCU），
; 只用于自动化验证安装/卸载逻辑；正式包用 admin + HKLM。
!ifdef TEST_USER
  !define REGROOT HKCU
  !define OUTNAME "yzMultiLink_Setup_test.exe"
  OutFile "..\图\_setup_test\${OUTNAME}"
  InstallDir "$TEMP\yzMultiLink"
  InstallDirRegKey HKCU "${UNINST_KEY}" "InstallLocation"
  RequestExecutionLevel user
!else
  !define REGROOT HKLM
  OutFile "..\客户端\yzMultiLink_Setup.exe"
  InstallDir "$PROGRAMFILES64\${APP_NAME}"
  InstallDirRegKey HKLM "${UNINST_KEY}" "InstallLocation"
  RequestExecutionLevel admin
!endif
ShowInstDetails show
ShowUninstDetails show

VIProductVersion "1.8.5.0"
VIAddVersionKey /LANG=2052 "ProductName"     "${APP_TITLE}"
VIAddVersionKey /LANG=2052 "FileDescription" "yzMultiLink 安装程序"
VIAddVersionKey /LANG=2052 "CompanyName"     "${APP_PUBLISHER}"
VIAddVersionKey /LANG=2052 "LegalCopyright"  "Copyright (C) 2026 yzwyo. All rights reserved."
VIAddVersionKey /LANG=2052 "FileVersion"     "1.8.5.0"
VIAddVersionKey /LANG=2052 "ProductVersion"  "1.8.5"

!include "MUI2.nsh"
!define MUI_ICON "..\src\multilink\assets\app.ico"
!define MUI_UNICON "..\src\multilink\assets\app.ico"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP_EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "立即启动 ${APP_NAME}"
!define MUI_WELCOMEPAGE_TITLE "欢迎安装 ${APP_TITLE}"
!define MUI_WELCOMEPAGE_TEXT "安装程序将把 ${APP_NAME} ${APP_VERSION} 安装到本机。$\r$\n$\r$\n· 主程序：${APP_EXE}（单文件，已内嵌 TUN 组件）$\r$\n· 运行目录：<安装目录>\run\（配置、日志、TUN 组件）$\r$\n· 网卡模式需要以管理员身份启动程序$\r$\n$\r$\n点击「下一步」选择安装位置。"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"

; ------------------------------------------------------------------ 安装
Section "主程序" SecMain
  SectionIn RO
  SetOutPath "$INSTDIR"
  SetOverwrite on
  File "..\客户端\${APP_EXE}"

  CreateDirectory "$INSTDIR\run"
  CreateDirectory "$INSTDIR\run\logs"
  CreateDirectory "$INSTDIR\run\tools"

  FileOpen $0 "$INSTDIR\run\运行目录说明.txt" w
  FileWrite $0 "此目录由安装程序创建，用于存放配置与日志（与绿色版一致）。$\r$\n"
  FileWrite $0 "config.json 配置 / logs 日志 / tools TUN 组件（首次启动自动释放）。$\r$\n"
  FileClose $0

  WriteUninstaller "$INSTDIR\Uninstall.exe"

  CreateShortcut "$DESKTOP\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
  CreateDirectory "$SMPROGRAMS\${APP_NAME}"
  CreateShortcut "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk" "$INSTDIR\${APP_EXE}" "" "$INSTDIR\${APP_EXE}" 0
  CreateShortcut "$SMPROGRAMS\${APP_NAME}\卸载 ${APP_NAME}.lnk" "$INSTDIR\Uninstall.exe"

  WriteRegStr ${REGROOT} "${UNINST_KEY}" "DisplayName" "${APP_TITLE}"
  WriteRegStr ${REGROOT} "${UNINST_KEY}" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr ${REGROOT} "${UNINST_KEY}" "Publisher" "${APP_PUBLISHER}"
  WriteRegStr ${REGROOT} "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\${APP_EXE}"
  WriteRegStr ${REGROOT} "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr ${REGROOT} "${UNINST_KEY}" "URLInfoAbout" "${APP_URL}"
  WriteRegStr ${REGROOT} "${UNINST_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr ${REGROOT} "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD ${REGROOT} "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD ${REGROOT} "${UNINST_KEY}" "NoRepair" 1

SectionEnd

; ------------------------------------------------------------------ 卸载
Section "Uninstall"
  ; 关键：先结束正在运行的进程。否则文件删了、进程还在内存里跑，用户会看到
  ; "卸载完成、托盘里图标还在"（v1.5.0 用户实测）。taskkill 返回 0 说明确实有进程。
  ExecWait '"$SYSDIR\taskkill.exe" /F /IM ${APP_EXE} /T' $0
  ${If} $0 == "0"
    ; 被强杀时程序来不及还原系统代理 / 停 TUN，这里兜底清理，否则下次开机浏览器全挂
    ExecWait '"$SYSDIR\\taskkill.exe" /F /IM sing-box.exe /T' $1
    WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Internet Settings" "ProxyEnable" 0
    IfSilent +2
      MessageBox MB_OK|MB_ICONINFORMATION "yzMultiLink 正在运行，已自动关闭它，并恢复系统代理设置。"
  ${EndIf}

  ; 再删文件，最后删注册表：删不掉时注册表还在，用户可以再点一次卸载重试
  Delete "$INSTDIR\${APP_EXE}"
  ; run 里可能有 config.json / logs / 释放出来的 sing-box.exe，整目录递归删，
  ; 不给用户留"卸完了还有 80 MB 组件在 C 盘"的观感
  RMDir /r "$INSTDIR\run"
  Delete "$INSTDIR\Uninstall.exe"

  Delete "$DESKTOP\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\${APP_NAME}.lnk"
  Delete "$SMPROGRAMS\${APP_NAME}\卸载 ${APP_NAME}.lnk"
  RMDir "$SMPROGRAMS\${APP_NAME}"

  DeleteRegKey ${REGROOT} "${UNINST_KEY}"
  RMDir "$INSTDIR"
SectionEnd
