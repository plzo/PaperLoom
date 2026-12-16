@echo off
setlocal
powershell.exe -NoLogo -NoProfile -NonInteractive -File "%~dp0scripts\build.ps1" -Target Portable %*
set "BUILD_EXIT=%ERRORLEVEL%"
if not "%BUILD_EXIT%"=="0" echo Portable build failed. Read the error above.
if not defined PAPERLOOM_NO_PAUSE pause
exit /b %BUILD_EXIT%
