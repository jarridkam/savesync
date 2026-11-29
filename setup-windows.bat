@echo off
rem savesync setup for Windows: double-click this file.
setlocal
cd /d "%~dp0"
title savesync setup

echo.
echo  savesync setup
echo  ==============
echo.

rem --- find Python (the Microsoft Store "python" stub doesn't count) ---
set "PY="
python --version >nul 2>nul && set "PY=python"
if not defined PY py -3 --version >nul 2>nul && set "PY=py -3"
if not defined PY goto nopython

rem --- pair with your other devices ---
if exist "%USERPROFILE%\.savesync\config.json" goto paired
echo Paste the pairing code from your other device (from "savesync.py init"),
echo or press Enter to make a new code here.
set "CODE="
set /p "CODE=Pairing code: "
if defined CODE goto joincode
%PY% savesync.py init --name "%COMPUTERNAME%"
if errorlevel 1 goto failed
goto vault
:joincode
%PY% savesync.py init --name "%COMPUTERNAME%" --code "%CODE%"
if errorlevel 1 goto failed
goto vault

:paired
echo This PC is already set up. Search for more games to sync, or press Enter to skip.
%PY% savesync.py find

rem --- Save Vault ---
:vault
echo.
set "HOST=Y"
set /p "HOST=Keep the Save Vault on this PC? [Y/n]: "
if /i "%HOST%"=="n" goto firewall
if /i "%HOST%"=="no" goto firewall
%PY% savesync.py vault host
if errorlevel 1 goto failed

rem --- let the other devices reach this PC ---
:firewall
echo.
echo Allowing savesync through Windows Firewall. Click Yes on the Windows prompt.
powershell -NoProfile -Command "try { Start-Process cmd -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '/c netsh advfirewall firewall delete rule name=savesync >nul & netsh advfirewall firewall add rule name=savesync dir=in action=allow protocol=TCP localport=47821 profile=private,domain & netsh advfirewall firewall add rule name=savesync dir=in action=allow protocol=UDP localport=47820 profile=private,domain' } catch { Write-Host 'Skipped. If your other devices cannot see this PC, run this setup again and click Yes.' }"
powershell -NoProfile -Command "if ((Get-NetConnectionProfile -ErrorAction SilentlyContinue).NetworkCategory -contains 'Public') { Write-Host ''; Write-Host 'Your network is set to Public, which blocks savesync.' -ForegroundColor Yellow; Write-Host 'Settings > Network & internet > Wi-Fi (or Ethernet) > your network > Private network.' -ForegroundColor Yellow }"

rem --- run in the background from now on ---
echo.
%PY% savesync.py install-autostart
if errorlevel 1 goto failed
%PY% savesync.py install-shortcut
echo.
%PY% savesync.py status
echo.
echo All done. Open savesync any time from the icon on your Desktop or the Start menu.
pause
exit /b 0

:nopython
echo Python isn't installed.
echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH",
echo then double-click this file again.
pause
exit /b 1

:failed
echo.
echo Something went wrong (see above).
pause
exit /b 1
