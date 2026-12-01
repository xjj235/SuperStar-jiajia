"""从 Actions 产物里恢复题库到种子。

用法：
    python tools/recover_banks.py              # 只合并，不提交
    python tools/recover_banks.py --push       # 合并后提交并推送（空提交信息）
    python tools/recover_banks.py --run 46603573547

场景：某个 run 的「回写题库种子」失败/被取消，但产物已上传，
      用它把那次跑出来的答案补回 seed/question_bank*.sqlite3。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import bank_sync  # noqa: E402

ART_TO_SEED = {
    "question-bank": os.path.join(ROOT, "seed", "question_bank.sqlite3"),
    "question-bank-acc3": os.path.join(ROOT, "seed", "question_bank_acc3.sqlite3"),
    "question-bank-acc4": os.path.join(ROOT, "seed", "question_bank_acc4.sqlite3"),
}


def _gh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace")


def _counts(path: str) -> tuple[int, int, int]:
    conn = sqlite3.connect(path)
    try:
        q = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
        a = conn.execute("SELECT COUNT(*) FROM answers").fetchone()[0]
        v = conn.execute("SELECT COUNT(*) FROM answers WHERE verified=1").fetchone()[0]
    finally:
        conn.close()
    return q, a, v


def list_artifacts(run_id: str | None) -> list[dict]:
    if run_id:
        p = _gh("api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/artifacts")
    else:
        p = _gh("api", "repos/{owner}/{repo}/actions/artifacts?per_page=100")
    if p.returncode != 0:
        raise SystemExit(f"gh api 失败: {p.stderr.strip()[:200]}")
    return json.loads(p.stdout).get("artifacts", [])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--push", action="store_true", help="合并后提交并推送")
    ap.add_argument("--run", default=None, help="只处理指定 run 的产物")
    args = ap.parse_args()

    arts = [a for a in list_artifacts(args.run) if a["name"] in ART_TO_SEED and not a["expired"]]
    if not arts:
        print("没有可用的题库产物")
        return

    tmp = tempfile.mkdtemp(prefix="bank_recover_")
    touched = []
    try:
        for art in arts:
            name = art["name"]
            dest = os.path.join(tmp, f"{name}_{art['id']}")
            os.makedirs(dest, exist_ok=True)
            p = _gh("run", "download", str(art["workflow_run"]["id"]), "-n", name, "-D", dest)
            if p.returncode != 0:
                print(f"下载失败 {name} {art['workflow_run']['id']}: {p.stderr.strip()[:120]}")
                continue
            dbs = glob.glob(os.path.join(dest, "*.sqlite3"))
            if not dbs:
                print(f"产物里没有 sqlite3: {name}")
                continue
            seed = ART_TO_SEED[name]
            before = _counts(seed)
            res = bank_sync.merge(seed, dbs[0])
            after = _counts(seed)
            if res["added"] or res["updated"]:
                touched.append(seed)
                print(f"{name} run {art['workflow_run']['id']}: {before} -> {after}（新增 {res['added']}，更新 {res['updated']}）")
            else:
                print(f"{name} run {art['workflow_run']['id']}: 无新内容")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if touched and args.push:
        git = ["git", "-C", ROOT]
        subprocess.run(git + ["add", "seed"], check=False)
        changed = subprocess.run(git + ["diff", "--cached", "--quiet"], capture_output=True)
        if changed.returncode == 0:
            print("种子没有变化，不提交")
            return
        subprocess.run(git + ["config", "user.name", "github-actions[bot]"], check=False)
        subprocess.run(git + ["config", "user.email", "github-actions[bot]@users.noreply.github.com"], check=False)
        subprocess.run(git + ["commit", "--allow-empty-message", "-m", ""], check=False)
        subprocess.run(["git", "-C", ROOT, "-c", "http.version=HTTP/1.1", "push", "origin", "main"], check=False)
        print("已提交并推送")


if __name__ == "__main__":
    main()
