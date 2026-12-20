# 자막 메이커 설치 (설치.bat 이 실행함)
$ErrorActionPreference = 'Continue'
$Here = $PSScriptRoot
$Test = [bool]$env:JPSUB_INSTALL_TEST
$Host.UI.RawUI.WindowTitle = '자막 메이커 설치'
function Say($t, $c = 'Gray') { Write-Host $t -ForegroundColor $c }
function Wait-Key($t) { if (-not $Test) { Read-Host $t | Out-Null } }

Say ''
Say ' ===== 자막 메이커 설치 =====' Cyan
Say ' 처음엔 10~20분쯤 걸려요. 창을 닫지 말고 기다려 주세요.'
Say ''

# ---------- 1. 파이썬
function Find-Python {
    foreach ($v in '313', '312', '311') {
        foreach ($root in "$env:LOCALAPPDATA\Programs\Python", "$env:ProgramFiles", "${env:ProgramFiles(x86)}") {
            $p = Join-Path $root "Python$v\python.exe"
            if (Test-Path $p) { return $p }
        }
    }
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py) {
        foreach ($v in '3.13', '3.12', '3.11') {
            $p = & py "-$v" -c "import sys;print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $p -and (Test-Path $p)) { return $p.Trim() }
        }
    }
    return $null
}
$Py = Find-Python
if (-not $Py) {
    Say ' [1/5] 파이썬을 설치할게요...' Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        winget install -e --id Python.Python.3.13 --scope user --silent --accept-package-agreements --accept-source-agreements
        $Py = Find-Python
    }
    if (-not $Py) {
        Say ''
        Say ' 파이썬을 자동으로 설치하지 못했어요.' Red
        Say ' 열리는 페이지에서 Python 3.13 을 받아 설치한 뒤 (설치 첫 화면에서 "Add python.exe to PATH" 체크),'
        Say ' 설치.bat 을 다시 실행해 주세요.'
        Start-Process 'https://www.python.org/downloads/windows/'
        Wait-Key ' Enter 를 누르면 닫혀요'
        exit 1
    }
}
Say " [1/5] 파이썬 확인: $Py" Green

# ---------- 2. 부품
Say ''
Say ' [2/5] 필요한 부품을 받는 중... (그래픽카드용 부품 때문에 2~3GB, 오래 걸려요)' Yellow
& $Py -m pip install --upgrade pip -q --disable-pip-version-check
& $Py -m pip install -r (Join-Path $Here 'requirements.txt') --disable-pip-version-check
if ($LASTEXITCODE -ne 0) {
    Say ''
    Say ' 부품 설치 중 오류가 났어요. 인터넷 연결을 확인하고 설치.bat 을 다시 실행해 주세요.' Red
    Say ' 그래도 안 되면 이 창을 캡처해서 보내 주세요.'
    Wait-Key ' Enter 를 누르면 닫혀요'
    exit 1
}
# 노래 목소리 뽑기 부품 (실패해도 괜찮음 — 처음 노래를 만들 때 다시 받음)
& $Py (Join-Path $Here 'vocals.py') --setup | Out-Null
Say ' 부품 설치 끝' Green

# ---------- 3. 자동 업데이트 (이 폴더를 GitHub 저장소와 연결 → 앱이 켜져 있으면 새 버전을 알아서 받음)
Say ''
function Find-Git {
    $g = Get-Command git -ErrorAction SilentlyContinue
    if ($g) { return $g.Source }
    foreach ($p in "$env:ProgramFiles\Git\cmd\git.exe", "$env:LOCALAPPDATA\Programs\Git\cmd\git.exe") {
        if (Test-Path $p) { return $p }
    }
    return $null
}
$Git = Find-Git
if (-not $Git -and -not $Test -and (Get-Command winget -ErrorAction SilentlyContinue)) {
    Say ' [3/5] 자동 업데이트에 쓸 Git 을 설치할게요...' Yellow
    winget install -e --id Git.Git --silent --accept-package-agreements --accept-source-agreements
    $Git = Find-Git
}
if (-not $Git) {
    Say ' [3/5] Git 을 설치하지 못해서 자동 업데이트는 꺼져 있어요. (자막 메이커는 그대로 쓸 수 있어요)' Yellow
} elseif ($Test) {
    Say " [3/5] Git 확인: $Git (시험이라 연결은 건너뜀)" Green
} else {
    if (-not (Test-Path (Join-Path $Here '.git'))) {
        & $Git -C $Here init -q -b main
        & $Git -C $Here remote add origin 'https://github.com/leesy01/jp-subtitle.git'
    }
    Say ' [3/5] GitHub 와 연결하는 중... 로그인 창이 뜨면 내 GitHub 계정으로 로그인해 주세요.' Yellow
    & $Git -C $Here fetch -q origin main
    if ($LASTEXITCODE -eq 0) {
        & $Git -C $Here reset -q --hard origin/main
        & $Git -C $Here branch -q --set-upstream-to=origin/main main 2>$null
        Say ' [3/5] 자동 업데이트 켜짐: 자막 메이커가 켜져 있으면 새 버전을 알아서 받아요' Green
    } else {
        Say ' [3/5] GitHub 연결에 실패했어요. 자동 업데이트 없이 설치를 계속할게요.' Yellow
        Say '       (나중에 설치.bat 을 다시 실행하면 다시 시도해요)'
    }
}

# ---------- 4. 바로가기
Say ''
$name = if ($Test) { '자막 메이커 설치시험.lnk' } else { '자막 메이커.lnk' }
$lnk = Join-Path ([Environment]::GetFolderPath('Desktop')) $name
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$s.TargetPath = Join-Path (Split-Path $Py) 'pythonw.exe'
$s.Arguments = '"' + (Join-Path $Here 'app.py') + '"'
$s.WorkingDirectory = $Here
$s.IconLocation = Join-Path $Here 'icon.ico'
$s.Save()
Say " [4/5] 바탕화면에 '자막 메이커' 바로가기를 만들었어요" Green

# ---------- 5. Claude Code
Say ''
$Claude = Join-Path $env:USERPROFILE '.local\bin\claude.exe'
if (-not (Test-Path $Claude)) {
    Say ' [5/5] 번역에 쓸 Claude Code 가 없어요.' Yellow
    Say '       Claude 유료 구독(Pro 이상)이 있으면 Y, 없으면 N (나중에 DeepL 키로도 번역할 수 있어요)'
    $a = if ($Test) { 'N' } else { Read-Host '  Claude Code 를 설치할까요? (Y/N)' }
    if ($a -match '^[yYㅛ]') {
        powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://claude.ai/install.ps1 | iex"
        if (-not (Test-Path $Claude)) { Say ' Claude Code 설치에 실패했어요. 이 창을 캡처해서 보내 주세요.' Red }
    }
}
if (Test-Path $Claude) {
    Say ' [5/5] Claude Code 확인. 이제 Claude 계정으로 로그인할게요.' Green
    Say '       새 창이 열리면 질문은 Enter 로 넘기고, 브라우저에서 내 Claude 계정으로 로그인하세요.'
    Say '       로그인이 끝나면 그 창에 /exit 를 입력해 닫아 주세요. (이미 로그인했으면 그냥 /exit)'
    Wait-Key ' 준비되면 Enter'
    if (-not $Test) { Start-Process $Claude -WorkingDirectory $env:USERPROFILE }
}

Say ''
Say ' ===== 설치 끝 =====' Cyan
Say " 바탕화면의 '자막 메이커' 를 더블클릭해서 켜세요."
Say ' 이 폴더는 옮기거나 지우지 마세요. (바로가기가 이 폴더를 가리켜요)'
Wait-Key ' Enter 를 누르면 닫혀요'
