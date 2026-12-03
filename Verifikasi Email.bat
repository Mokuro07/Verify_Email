@echo off
title Verifikasi Temp Email
cd /d "%~dp0"

set "PY="
where python >nul 2>&1 && set "PY=python"
if not defined PY (
  where py >nul 2>&1 && set "PY=py -3"
)
if not defined PY goto nopython

%PY% "%~dp0verify_mail.py"
echo.
echo Server berhenti. Tekan tombol apa saja untuk menutup.
pause >nul
exit /b

:nopython
echo Python tidak ditemukan di komputer ini.
echo Install dari https://python.org (centang "Add Python to PATH") lalu jalankan file ini lagi.
echo.
pause
exit /b
