#!/usr/bin/env bash
# 把 archive/ 的變更 commit 並 push 回目前分支（GitHub Actions 用；也可在本地對測試 repo 執行）
set -euo pipefail

ARCHIVE_PATH="${ARCHIVE_PATH:-archive}"
BRANCH="${BRANCH:-$(git rev-parse --abbrev-ref HEAD)}"

if [ ! -d "$ARCHIVE_PATH" ] || [ -z "$(git status --porcelain -- "$ARCHIVE_PATH")" ]; then
  echo "archive 無變更，略過 commit"
  exit 0
fi

git config user.name  >/dev/null 2>&1 || git config user.name  "github-actions[bot]"
git config user.email >/dev/null 2>&1 || git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

git add -- "$ARCHIVE_PATH"
git commit -m "chore(archive): daily digest $(TZ=Asia/Taipei date +%Y-%m-%d)"

# 期間若有人 push，rebase 後重試
for attempt in 1 2 3; do
  if git push origin "HEAD:${BRANCH}"; then
    echo "存檔已 push（第 ${attempt} 次嘗試）"
    exit 0
  fi
  echo "push 失敗，rebase 後重試..."
  git pull --rebase origin "$BRANCH"
done

echo "push 失敗超過 3 次" >&2
exit 1
