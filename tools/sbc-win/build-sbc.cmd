@echo off
rem Builds sbc.dll (libsbc, the SBC encoder of BlueZ/PipeWire) with MSVC, into the project folder.
rem Needs the libsbc source in third_party\sbc:
rem   git clone --depth 1 https://git.kernel.org/pub/scm/bluetooth/sbc.git third_party\sbc
setlocal
set HERE=%~dp0
set ROOT=%HERE%..\..
set SRC=%ROOT%\third_party\sbc
set OUT=%HERE%build
set VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe
set VSDIR=
for /f "usebackq delims=" %%i in (`call "%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do set VSDIR=%%i
if not defined VSDIR (echo Visual Studio C++ build tools not found & exit /b 1)
call "%VSDIR%\VC\Auxiliary\Build\vcvars64.bat" >nul 2>&1 || exit /b 1
if not exist "%OUT%" mkdir "%OUT%"
type nul > "%OUT%\config.h"
cl /nologo /O2 /LD /W1 /TC /FI"%HERE%msvc_compat.h" /I"%OUT%" /I"%SRC%" /I"%SRC%\sbc" ^
  "%SRC%\sbc\sbc.c" "%SRC%\sbc\sbc_primitives.c" ^
  /Fo"%OUT%\\" /Fe"%ROOT%\sbc.dll" /link /DEF:"%HERE%sbc.def" /IMPLIB:"%OUT%\sbc.lib" || exit /b 1
echo built %ROOT%\sbc.dll
