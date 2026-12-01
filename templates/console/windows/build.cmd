@echo off
setlocal
set "TOOLCHAIN=%~1"
if not defined TOOLCHAIN set "TOOLCHAIN=1.99.1"
set "OUTDIR=%~2"
if not defined OUTDIR set "OUTDIR=%~dp0build-next"
set "VSROOT="
if exist "%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" for /f "usebackq delims=" %%I in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -property installationPath`) do set "VSROOT=%%I"
set "VCVARS=%VSROOT%\VC\Auxiliary\Build\vcvars64.bat"
if not exist "%VCVARS%" set "VCVARS=C:\Program Files\Microsoft Visual Studio\18\Community\VC\Auxiliary\Build\vcvars64.bat"
call "%VCVARS%" >nul 2>&1
if errorlevel 1 goto failed
cd /d "%~dp0src"
"%USERPROFILE%\.cargo\bin\cargo.exe" +%TOOLCHAIN% build --release --locked --target-dir "%OUTDIR%" > "%~dp0build.log" 2>&1
set "RC=%ERRORLEVEL%"
goto done
:failed
set "RC=%ERRORLEVEL%"
echo Visual Studio environment setup failed > "%~dp0build.log"
:done
echo EXIT=%RC%
exit /b %RC%
