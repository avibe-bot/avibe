; Tauri includes hooks before MUI_LANGUAGE, so use the stable Windows language
; IDs here. Both languages are enabled in tauri.conf.json.
!include LogicLib.nsh
LangString AvibeRuntimePreparing 1033 "Preparing Avibe Runtime..."
LangString AvibeRuntimePreparing 2052 "正在准备 Avibe Runtime..."
LangString AvibeRuntimePrepareFailed 1033 "Avibe Runtime could not be prepared. Please run the installer again."
LangString AvibeRuntimePrepareFailed 2052 "无法准备 Avibe Runtime。请重新运行安装程序。"

Var AvibeRenamedDriver
Var AvibeDriverBlocked
Var AvibeDriverTimeHi
Var AvibeDriverTimeLo

!macro NSIS_HOOK_PREINSTALL
  Push $0
  Push $1
  StrCpy $AvibeRenamedDriver ""
  StrCpy $AvibeDriverBlocked 0
  StrCpy $AvibeDriverTimeHi ""
  StrCpy $AvibeDriverTimeLo ""
  Delete "$INSTDIR\computer-use\cua-driver.old.*.exe"
  ${If} ${FileExists} "$INSTDIR\computer-use\cua-driver.exe"
    StrCpy $1 0
    ${DoWhile} $1 < 100
      ${IfNot} ${FileExists} "$INSTDIR\computer-use\cua-driver.old.$1.exe"
        ${ExitDo}
      ${EndIf}
      IntOp $1 $1 + 1
    ${Loop}
    ${If} $1 < 100
      ; Windows allows renaming a running executable; retry up to 15s (60x250ms) only if rename fails.
      StrCpy $0 0
      ${Do}
        ${IfNot} ${FileExists} "$INSTDIR\computer-use\cua-driver.exe"
          ${ExitDo}
        ${EndIf}
        ClearErrors
        Rename "$INSTDIR\computer-use\cua-driver.exe" "$INSTDIR\computer-use\cua-driver.old.$1.exe"
        ${IfNot} ${Errors}
          StrCpy $AvibeRenamedDriver "$INSTDIR\computer-use\cua-driver.old.$1.exe"
          ${ExitDo}
        ${EndIf}
        ${If} $0 >= 60
          ${ExitDo}
        ${EndIf}
        Sleep 250
        IntOp $0 $0 + 1
      ${Loop}
    ${EndIf}
    ${If} ${FileExists} "$INSTDIR\computer-use\cua-driver.exe"
      StrCpy $AvibeDriverBlocked 1
      ClearErrors
      GetFileTime "$INSTDIR\computer-use\cua-driver.exe" $AvibeDriverTimeHi $AvibeDriverTimeLo
      ${If} ${Errors}
        StrCpy $AvibeDriverTimeHi ""
        StrCpy $AvibeDriverTimeLo ""
      ${EndIf}
    ${EndIf}
  ${EndIf}
  ClearErrors
  Pop $1
  Pop $0
!macroend

!macro NSIS_HOOK_POSTINSTALL
  Push $0
  Push $1
  StrCpy $AvibeRenamedDriver ""
  ${If} $AvibeDriverBlocked == 1
    ${IfNot} ${FileExists} "$INSTDIR\computer-use\cua-driver.exe"
      StrCpy $AvibeDriverBlocked 0
    ${ElseIf} $AvibeDriverTimeHi != ""
      ClearErrors
      GetFileTime "$INSTDIR\computer-use\cua-driver.exe" $0 $1
      ${IfNot} ${Errors}
        ${If} $0 != $AvibeDriverTimeHi
        ${OrIf} $1 != $AvibeDriverTimeLo
          StrCpy $AvibeDriverBlocked 0
        ${EndIf}
      ${EndIf}
    ${EndIf}
  ${EndIf}
  ${If} $AvibeDriverBlocked == 1
    ClearErrors
    FileOpen $1 "$INSTDIR\computer-use\cua-driver.stale" w
    ${IfNot} ${Errors}
      FileWrite $1 "blocked$\r$\n"
      FileClose $1
    ${EndIf}
    DetailPrint "Avibe Computer Use driver is in use; continuing update without replacing it."
  ${Else}
    Delete "$INSTDIR\computer-use\cua-driver.stale"
    ${IfNot} ${FileExists} "$INSTDIR\computer-use\cua-driver.exe"
      DetailPrint "Avibe Computer Use driver is missing after installation; continuing without it."
    ${EndIf}
  ${EndIf}
  DetailPrint "$(AvibeRuntimePreparing)"
  ; Keep the executable's path out of the progress text.
  SetDetailsPrint none
  ClearErrors
  ExecWait '"$INSTDIR\${MAINBINARYNAME}.exe" --prepare-runtime' $0
  SetDetailsPrint lastused
  ${If} ${Errors}
    StrCpy $0 1
  ${EndIf}
  ${If} $0 != 0
    DetailPrint "$(AvibeRuntimePrepareFailed)"
    ${IfNot} ${Silent}
    ${AndIf} $UpdateMode != 1
    ${AndIf} $PassiveMode != 1
      MessageBox MB_OK|MB_ICONSTOP "$(AvibeRuntimePrepareFailed)"
    ${EndIf}
    Pop $1
    Pop $0
    SetErrorLevel 1
    Abort
  ${EndIf}
  Delete "$INSTDIR\computer-use\cua-driver.old.*.exe"
  ClearErrors
  Pop $1
  Pop $0
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  Delete "$INSTDIR\computer-use\cua-driver.stale"
  Delete "$INSTDIR\computer-use\cua-driver.old.*.exe"
  RMDir /REBOOTOK "$INSTDIR\computer-use"
  RMDir "$INSTDIR"
  ; The command the App has put within reach of a terminal (runtime-host/src/terminal.rs).
  ; Only its own, told by the first three lines; any other vibe.cmd there stays.
  ${If} $UpdateMode != 1
    Push $0
    Push $1
    Push $2
    Push $3
    StrCpy $1 ""
    StrCpy $2 ""
    StrCpy $3 ""
    ClearErrors
    FileOpen $0 "$LOCALAPPDATA\Microsoft\WindowsApps\vibe.cmd" r
    ${IfNot} ${Errors}
      FileRead $0 $1
      FileRead $0 $2
      FileRead $0 $3
      FileClose $0
    ${EndIf}
    ${If} $1 S== "@echo off$\r$\n"
    ${AndIf} $2 S== "rem AVIBE_DESKTOP_TRAMPOLINE_V1$\r$\n"
    ${AndIf} $3 S== "rem Avibe Desktop standalone launcher$\r$\n"
      Delete "$LOCALAPPDATA\Microsoft\WindowsApps\vibe.cmd"
    ${EndIf}
    Pop $3
    Pop $2
    Pop $1
    Pop $0
  ${EndIf}
  ClearErrors
!macroend

Function .onInstFailed
  ${If} $AvibeRenamedDriver != ""
  ${AndIfNot} ${FileExists} "$INSTDIR\computer-use\cua-driver.exe"
    Rename "$AvibeRenamedDriver" "$INSTDIR\computer-use\cua-driver.exe"
    ClearErrors
  ${EndIf}
  StrCpy $AvibeRenamedDriver ""
FunctionEnd
