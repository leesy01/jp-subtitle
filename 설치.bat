@echo off
rem Korean text lives in install.ps1 (cmd misreads UTF-8 batch files on some PCs)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1"
