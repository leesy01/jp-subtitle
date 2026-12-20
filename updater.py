"""GitHub 에서 새 버전 받기 (설치.bat 이 이 폴더를 GitHub 저장소와 연결해 둠).

조용히만 한다: 로그인 창을 띄우지 않고 (처음 설치할 때 로그인해 둔 것만 씀),
이 폴더의 파일을 누가 고쳐 놨거나 GitHub 보다 앞선 버전이면 (개발하는 컴퓨터) 아무것도 안 바꾼다.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BRANCH = "main"
NO_WINDOW = 0x08000000


def find_git():
    for p in (shutil.which("git"), r"C:\Program Files\Git\cmd\git.exe",
              os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\cmd\git.exe")):
        if p and os.path.exists(p):
            return p
    return None


def _git(git, *args, timeout=60):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    r = subprocess.run([git, "-C", str(HERE), *args], capture_output=True, timeout=timeout,
                       env=env, creationflags=NO_WINDOW)
    return r.returncode, r.stdout.decode("utf-8", "replace").strip()


def check_and_update():
    """새 버전을 받았으면 바뀐 파일 목록, 아니면 None. 실패해도 조용히 None."""
    git = find_git()
    if not git or not (HERE / ".git").exists():
        return None
    try:
        # 자주 묻기 때문에 먼저 GitHub 의 최신 버전 번호만 가볍게 물어보고, 바뀌었을 때만 받는다
        code, out = _git(git, "ls-remote", "origin", f"refs/heads/{BRANCH}", timeout=30)
        if code or not out:
            return None                                     # 인터넷·로그인 문제 → 다음에
        remote = out.split()[0]
        if remote == _git(git, "rev-parse", "HEAD")[1]:
            return None                                     # 이미 최신
        if remote != _git(git, "rev-parse", f"origin/{BRANCH}")[1]:
            if _git(git, "fetch", "-q", "origin", BRANCH, timeout=120)[0]:
                return None
        head = _git(git, "rev-parse", "HEAD")[1]
        new = _git(git, "rev-parse", f"origin/{BRANCH}")[1]
        if not head or head == new:
            return None
        if _git(git, "merge-base", "--is-ancestor", "HEAD", f"origin/{BRANCH}")[0]:
            return None                                     # GitHub 보다 앞서 있음 (개발 중)
        if _git(git, "status", "--porcelain", "--untracked-files=no")[1]:
            return None                                     # 고친 파일이 있음 → 덮어쓰지 않음
        files = _git(git, "diff", "--name-only", "HEAD", f"origin/{BRANCH}")[1].splitlines()
        if _git(git, "merge", "--ff-only", "-q", f"origin/{BRANCH}")[0]:
            return None
        if "requirements.txt" in files:                     # 새 부품이 생겼으면 설치
            py = Path(sys.executable)
            if py.name.lower() == "pythonw.exe":
                py = py.with_name("python.exe")
            subprocess.run([str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                            "-r", str(HERE / "requirements.txt")],
                           capture_output=True, timeout=1800, creationflags=NO_WINDOW)
        return files
    except Exception:       # noqa: BLE001 — 업데이트 실패가 앱을 멈추면 안 됨
        return None
