@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title 자막 메이커 설치
echo.
echo  ===== 자막 메이커 설치 =====
echo  처음엔 10~20분쯤 걸려요. 창을 닫지 말고 기다려 주세요.
echo.

rem ---------- 1. 파이썬 찾기 (없으면 설치)
set "PY="
for %%P in ("%LOCALAPPDATA%\Programs\Python\Python313\python.exe" "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" "%LOCALAPPDATA%\Programs\Python\Python311\python.exe") do (
  if not defined PY if exist %%P set "PY=%%~P"
)
if defined PY goto have_py
echo  [1/4] 파이썬을 설치할게요...
winget install -e --id Python.Python.3.13 --scope user --silent --accept-package-agreements --accept-source-agreements
if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if defined PY goto have_py
echo.
echo  파이썬을 자동으로 설치하지 못했어요.
echo  python.org 에서 Python 3.13 을 받아 설치한 뒤, 이 파일을 다시 실행해 주세요.
pause
exit /b 1

:have_py
echo  [1/4] 파이썬 확인: %PY%

rem ---------- 2. 필요한 부품 (그래픽카드용 부품 때문에 2~3GB)
echo.
echo  [2/4] 필요한 부품을 받는 중... (오래 걸려요)
"%PY%" -m pip install --upgrade pip -q --disable-pip-version-check
"%PY%" -m pip install -r requirements.txt --disable-pip-version-check
if errorlevel 1 goto pip_fail

rem ---------- 3. 바탕화면 바로가기
echo.
echo  [3/4] 바탕화면에 '자막 메이커' 바로가기를 만들어요
for %%D in ("%PY%") do set "PYW=%%~dpDpythonw.exe"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\자막 메이커.lnk'); $s.TargetPath='%PYW%'; $s.Arguments='\"%~dp0app.py\"'; $s.WorkingDirectory='%~dp0'; $s.IconLocation='%~dp0icon.ico'; $s.Save()"

rem ---------- 4. Claude Code (내 Claude 구독으로 번역)
echo.
if exist "%USERPROFILE%\.local\bin\claude.exe" goto have_claude
echo  [4/4] 번역에 쓸 Claude Code 가 없어요.
echo        Claude 유료 구독(Pro 이상)이 있으면 설치하세요. 없으면 N (나중에 DeepL 키로도 번역할 수 있어요)
choice /C YN /M "  Claude Code 를 설치할까요"
if errorlevel 2 goto done
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://claude.ai/install.ps1 | iex"
if not exist "%USERPROFILE%\.local\bin\claude.exe" (
  echo  Claude Code 설치에 실패했어요. 사용법.md 의 '직접 설치' 를 봐 주세요.
  goto done
)

:have_claude
echo  [4/4] Claude Code 확인. 이제 Claude 계정으로 로그인할게요.
echo        새 창이 열리면 안내대로 브라우저에서 로그인하고,
echo        로그인이 끝나면 그 창에 /exit 를 입력해 닫아 주세요. (이미 로그인했으면 그냥 /exit)
pause
start "Claude 로그인" /D "%USERPROFILE%" "%USERPROFILE%\.local\bin\claude.exe"

:done
echo.
echo  ===== 설치 끝 =====
echo  바탕화면의 '자막 메이커' 를 더블클릭해서 켜세요.
echo  이 폴더는 옮기거나 지우지 마세요. (바로가기가 이 폴더를 가리켜요)
echo.
pause
exit /b 0

:pip_fail
echo.
echo  부품 설치 중 오류가 났어요. 인터넷 연결을 확인하고 이 파일을 다시 실행해 주세요.
echo  그래도 안 되면 이 창을 캡처해서 보내 주세요.
pause
exit /b 1
