#!/usr/bin/env bash
# 把本次运行学到的答案并回题库种子并推送。
# 只增不减；并发冲突时基于最新远端种子重试，最多 3 次；失败也只告警，不影响主任务。
# 用法: bash tools/seed_sync.sh seed/question_bank.sqlite3
set +e

seed="${1:-seed/question_bank.sqlite3}"

if [ ! -f question_bank.sqlite3 ]; then
  echo "没有本地题库，跳过回写"
  exit 0
fi

git config user.name "github-actions[bot]" >/dev/null 2>&1
git config user.email "github-actions[bot]@users.noreply.github.com" >/dev/null 2>&1

for i in 1 2 3; do
  # 每次都基于远端最新种子合并，避免覆盖别人的新答案
  git fetch origin main >/dev/null 2>&1 || true
  git reset --mixed origin/main >/dev/null 2>&1 || true
  git checkout -- "$seed" 2>/dev/null || true
  if ! python tools/bank_sync.py --writeback "$seed"; then
    echo "回写脚本出错，种子保持远端版本"
    exit 0
  fi
  git add "$seed"
  if git diff --cached --quiet; then
    echo "题库没有新内容，跳过提交"
    exit 0
  fi
  git commit --allow-empty-message -m "" >/dev/null 2>&1
  if git push origin HEAD:main >/dev/null 2>&1; then
    echo "回写成功"
    exit 0
  fi
  echo "推送被并发提交顶掉，重试 ($i/3)"
  sleep 5
done

echo "::warning::题库回写失败（并发冲突），答案已保存在本次运行的 artifact 中，可用 tools/recover_banks.py 补回"
exit 0
