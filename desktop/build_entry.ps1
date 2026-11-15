$ErrorActionPreference = 'Stop'
$entryRoot = Split-Path $PSScriptRoot -Parent
$entryOutput = Join-Path $entryRoot '.build-entry'
New-Item -ItemType Directory -Force $entryOutput | Out-Null
$entryVersionText = Get-Content (Join-Path $entryRoot 'VERSION.txt') -Raw
if ($entryVersionText -notmatch 'REMAKE (\d+)\.(\d+)\.(\d+)') { throw 'Invalid application version' }
$entryVersion = "$($Matches[1]).$($Matches[2]).$($Matches[3]).0"
$entryVersionNumbers = "$($Matches[1]),$($Matches[2]),$($Matches[3]),0"
$entryIcon = (Join-Path $entryRoot 'actualizaciones/Farol_icono.ico').Replace('\','\\')
$entryManifest = (Join-Path $entryOutput 'entry.manifest').Replace('\','\\')
@'
<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3"><security><requestedPrivileges>
    <requestedExecutionLevel level="asInvoker" uiAccess="false"/>
  </requestedPrivileges></security></trustInfo>
</assembly>
'@ | Set-Content -Encoding utf8 (Join-Path $entryOutput 'entry.manifest')
@"
#include <windows.h>
LANGUAGE 0, 0
1 ICON "$entryIcon"
1 RT_MANIFEST "$entryManifest"
201 RCDATA { 0L }
1 VERSIONINFO
FILEVERSION $entryVersionNumbers
PRODUCTVERSION $entryVersionNumbers
FILEFLAGSMASK 0x3fL
FILEFLAGS 0
FILEOS 0x40004L
FILETYPE 1
FILESUBTYPE 0
BEGIN
 BLOCK "StringFileInfo"
 BEGIN
  BLOCK "040904B0"
  BEGIN
   VALUE "CompanyName", "Farol Archipelago\0"
   VALUE "FileDescription", "Farol\0"
   VALUE "FileVersion", "$entryVersion\0"
   VALUE "InternalName", "Farol\0"
   VALUE "OriginalFilename", "Farol.exe\0"
   VALUE "ProductName", "Farol\0"
   VALUE "ProductVersion", "$entryVersion\0"
  END
 END
 BLOCK "VarFileInfo"
 BEGIN
  VALUE "Translation", 0x409, 1200
 END
END
"@ | Set-Content -Encoding utf8 (Join-Path $entryOutput 'entry.rc')
$entryVsWhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
$entryVs = (& $entryVsWhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath).Trim()
if (!$entryVs) { throw 'MSVC x64 toolchain not found' }
$entryVcVars = Join-Path $entryVs 'VC/Auxiliary/Build/vcvars64.bat'
$entrySource = Join-Path $PSScriptRoot 'windows_entry.c'
$entryBuild = Join-Path $entryOutput 'build.cmd'
@"
@echo off
call "$entryVcVars" >nul
if errorlevel 1 exit /b 1
cd /d "$entryOutput"
rc /nologo /fo entry.res entry.rc
if errorlevel 1 exit /b 1
cl /nologo /W4 /WX /O2 /MT /DUNICODE /D_UNICODE /utf-8 /Brepro "$entrySource" entry.res /Fe:Farol.exe /link /Brepro /SUBSYSTEM:WINDOWS /MANIFEST:NO user32.lib
exit /b %errorlevel%
"@ | Set-Content -Encoding ascii $entryBuild
& cmd.exe /d /c $entryBuild
if ($LASTEXITCODE -ne 0) { throw 'Native launcher build failed' }
& python (Join-Path $PSScriptRoot 'package_entry.py') $entryOutput
if ($LASTEXITCODE -ne 0) { throw 'Launcher packaging failed' }
