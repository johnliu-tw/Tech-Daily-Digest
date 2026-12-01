"""
本地 e2e：真實爬蟲 + 真實 Gemini，LINE 改送到本地假 server（不會真的推播），
存檔寫到暫存目錄，最後對一個暫存 git repo + bare remote 跑 commit_archive.sh。

用法：
  GEMINI_API_KEY=... .venv/bin/python scripts/e2e_local.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.helpers import FakeLineServer  # noqa: E402


def sh(cmd, cwd, env=None):
    print(f"$ {cmd}")
    subprocess.run(cmd, cwd=cwd, env=env, shell=True, check=True)


def main():
    work = Path(tempfile.mkdtemp(prefix="digest-e2e-"))
    line = FakeLineServer(200)
    try:
        # 1. 準備假 remote + clone，模擬 Actions 的 checkout
        remote, clone = work / "remote.git", work / "clone"
        sh(f"git init -q --bare -b main {remote}", work)
        sh(f"git clone -q {remote} {clone}", work)
        sh("git -c user.name=e2e -c user.email=e2e@example.com commit -q --allow-empty -m init && git push -q origin main", clone)

        # 2. 跑真正的 main.py，存檔寫進 clone/archive
        env = {**os.environ,
               "LINE_PUSH_URL": line.url,
               "LINE_CHANNEL_ACCESS_TOKEN": "e2e-dummy-token",
               "LINE_TARGET_ID": "Ue2e",
               "ARCHIVE_DIR": str(clone / "archive")}
        env.setdefault("GEMINI_MODEL", "gemini-3.5-flash-lite")
        subprocess.run([sys.executable, str(ROOT / "src" / "main.py")], env=env, check=True)

        assert len(line.requests) == 1, f"預期 1 次 LINE 推播，實際 {len(line.requests)}"
        sent = line.requests[0]["json"]["messages"][0]["text"]
        files = list((clone / "archive").glob("*.md"))
        assert len(files) == 1, files
        archived = files[0].read_text(encoding="utf-8")

        # 推播與存檔內容一致：推播裡的每個 URL 都要出現在存檔
        urls = [l[2:].strip() for l in sent.splitlines() if l.startswith("→ ")]
        assert urls and all(u in archived for u in urls), "存檔缺少推播中的連結"
        cats = Counter(l.split("[", 1)[1].split("]", 1)[0]
                       for l in sent.split("◆ 新手友善")[0].splitlines()
                       if l[:1].isdigit() and "[" in l)
        print(f"\n今日精選 category 分布: {dict(cats)}")
        assert cats.get("Security", 0) <= 2, "Security 超過上限"

        # 3. commit + push 到假 remote
        sh("bash " + str(ROOT / "scripts" / "commit_archive.sh"), clone)
        log = subprocess.run(f"git --git-dir={remote} log --oneline -1 --stat", shell=True,
                             capture_output=True, text=True, check=True).stdout
        print(log)
        assert "chore(archive)" in log and files[0].name in log
        # 再跑一次：沒有變更應該略過
        sh("bash " + str(ROOT / "scripts" / "commit_archive.sh"), clone)

        print("\n===== 存檔內容 =====\n" + archived)
        print("E2E PASSED ✓")
    finally:
        line.close()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
