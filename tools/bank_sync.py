"""合并 GitHub Actions 跑出来的题库到本地。

用法：
    gh run download <run_id> -n question-bank -D _bank_dl
    python tools/bank_sync.py _bank_dl/question_bank.sqlite3

规则：来源更强的答案胜出（correct > verified > ai > provider），
同来源比 confidence，再比 updated_at；ok/fail 取较大值，避免虚增。
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.path.join(ROOT, "question_bank.sqlite3")
RANK = {"correct": 100, "verified": 90, "manual": 80, "ai": 50, "provider": 40, "cache": 30, "random": 0}
SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    qkey TEXT PRIMARY KEY, title TEXT NOT NULL, qtype TEXT, options TEXT,
    first_seen REAL, last_seen REAL, hits INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS answers (
    qkey TEXT PRIMARY KEY, answer TEXT NOT NULL, source TEXT,
    confidence REAL DEFAULT 0, verified INTEGER DEFAULT 0,
    ok INTEGER DEFAULT 0, fail INTEGER DEFAULT 0, updated_at REAL);
CREATE TABLE IF NOT EXISTS submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT, qkey TEXT,
    answer TEXT, status TEXT DEFAULT 'pending', created_at REAL);
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, qkey TEXT, old_answer TEXT,
    new_answer TEXT, source TEXT, ts REAL);
"""


def _stats(conn: sqlite3.Connection, label: str):
    q = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    a = conn.execute("SELECT COUNT(*) FROM answers").fetchone()[0]
    v = conn.execute("SELECT COUNT(*) FROM answers WHERE verified=1").fetchone()[0]
    s = conn.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]
    print(f"{label}: 题目 {q} / 答案 {a} / 已验证 {v} / 提交记录 {s}")


def merge(local_path: str, other_path: str) -> dict:
    if not os.path.exists(other_path):
        raise SystemExit(f"找不到要合并的库: {other_path}")
    conn = sqlite3.connect(local_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    conn.execute("ATTACH DATABASE ? AS src", (other_path,))
    src_tables = {r[0] for r in conn.execute("SELECT name FROM src.sqlite_master WHERE type='table'")}
    if "answers" not in src_tables:
        conn.close()
        raise SystemExit("对方库里没有 answers 表，不是题库文件")
    # 老版本产物可能缺表，缺了就当空的，别整段崩
    has_questions = "questions" in src_tables
    has_submissions = "submissions" in src_tables
    has_history = "history" in src_tables

    added = updated = 0
    src_answers = [dict(r) for r in conn.execute("SELECT * FROM src.answers")]
    for row in src_answers:
        old = conn.execute("SELECT * FROM answers WHERE qkey=?", (row["qkey"],)).fetchone()
        new_rank = RANK.get(row.get("source") or "", 10)
        if old is None:
            conn.execute(
                "INSERT INTO answers(qkey,answer,source,confidence,verified,ok,fail,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (row["qkey"], row["answer"], row.get("source"), row.get("confidence") or 0,
                 row.get("verified") or 0, row.get("ok") or 0, row.get("fail") or 0,
                 row.get("updated_at")))
            added += 1
            continue
        old = dict(old)
        old_rank = RANK.get(old.get("source") or "", 10)
        old_conf = float(old.get("confidence") or 0)
        new_conf = float(row.get("confidence") or 0)
        take = (new_rank, new_conf, row.get("updated_at") or 0) > (old_rank, old_conf, old.get("updated_at") or 0)
        ok = max(old.get("ok") or 0, row.get("ok") or 0)
        fail = max(old.get("fail") or 0, row.get("fail") or 0)
        verified = max(old.get("verified") or 0, row.get("verified") or 0)
        if take:
            conn.execute(
                "UPDATE answers SET answer=?, source=?, confidence=?, verified=?, ok=?, fail=?, updated_at=?"
                " WHERE qkey=?",
                (row["answer"], row.get("source"), new_conf, verified, ok, fail,
                 row.get("updated_at"), row["qkey"]))
            updated += 1
        elif (ok, fail, verified) != (old.get("ok") or 0, old.get("fail") or 0, old.get("verified") or 0):
            conn.execute("UPDATE answers SET ok=?, fail=?, verified=? WHERE qkey=?", (ok, fail, verified, row["qkey"]))

    if has_questions:
        conn.execute("""
            INSERT INTO questions(qkey,title,qtype,options,first_seen,last_seen,hits)
            SELECT qkey,title,qtype,options,first_seen,last_seen,COALESCE(hits,0) FROM src.questions
            WHERE qkey NOT IN (SELECT qkey FROM questions)
        """)
        conn.execute("""
            UPDATE questions SET
                hits = MAX(COALESCE(hits,0), COALESCE((SELECT hits FROM src.questions s WHERE s.qkey=questions.qkey), 0)),
                last_seen = MAX(COALESCE(last_seen,0), COALESCE((SELECT last_seen FROM src.questions s WHERE s.qkey=questions.qkey),0))
            WHERE qkey IN (SELECT qkey FROM src.questions)
              AND (COALESCE(hits,0) < COALESCE((SELECT hits FROM src.questions s WHERE s.qkey=questions.qkey), 0)
                   OR COALESCE(last_seen,0) < COALESCE((SELECT last_seen FROM src.questions s WHERE s.qkey=questions.qkey),0))
        """)
    if has_submissions:
        conn.execute("""
            INSERT INTO submissions(batch,qkey,answer,status,created_at)
            SELECT batch,qkey,answer,status,created_at FROM src.submissions s
            WHERE NOT EXISTS (SELECT 1 FROM submissions d WHERE d.batch=s.batch AND d.qkey=s.qkey)
        """)
    if has_history:
        conn.execute("""
            INSERT INTO history(qkey,old_answer,new_answer,source,ts)
            SELECT qkey,old_answer,new_answer,source,ts FROM src.history s
            WHERE NOT EXISTS (SELECT 1 FROM history d
                              WHERE d.qkey=s.qkey AND COALESCE(d.new_answer,'')=COALESCE(s.new_answer,'') AND d.ts=s.ts)
        """)
    conn.commit()
    conn.execute("DETACH DATABASE src")
    conn.close()
    return {"added": added, "updated": updated}


def _count(path: str) -> int:
    if not os.path.exists(path):
        return 0
    try:
        conn = sqlite3.connect(path)
        n = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
        conn.close()
        return int(n)
    except sqlite3.Error:
        return 0


def _signature(path: str) -> str:
    """题库语义指纹：只含会影响答题结果的字段，忽略 hits/last_seen 这类统计量"""
    conn = sqlite3.connect(path)
    try:
        rows = list(conn.execute(
            "SELECT qkey, answer, COALESCE(source,''), COALESCE(confidence,0),"
            " COALESCE(verified,0), COALESCE(ok,0), COALESCE(fail,0), COALESCE(updated_at,0)"
            " FROM answers ORDER BY qkey"))
        qkeys = [r[0] for r in conn.execute("SELECT qkey FROM questions ORDER BY qkey")]
    except sqlite3.Error:
        return ""
    finally:
        conn.close()
    raw = repr(rows) + "|" + repr(qkeys)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def writeback(seed_path: str) -> int:
    """把本地题库并回种子；只增不减，且无实质变化时不改文件"""
    seed_path = os.path.abspath(seed_path)
    if not os.path.exists(LOCAL):
        print(f"本地题库不存在，跳过回写: {LOCAL}")
        return 0
    if _count(LOCAL) == 0:
        print("本地题库为空，跳过回写")
        return 0
    if not os.path.exists(seed_path):
        os.makedirs(os.path.dirname(seed_path) or ".", exist_ok=True)
        conn = sqlite3.connect(seed_path)
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()
    with open(seed_path, "rb") as f:
        backup = f.read()
    before = _signature(seed_path)
    try:
        res = merge(seed_path, LOCAL)
    except BaseException as exc:  # 合并中途出错就把种子还原，别留下半个库
        with open(seed_path, "wb") as f:
            f.write(backup)
        print(f"回写失败，种子已还原: {exc}")
        return 1
    after = _signature(seed_path)
    if before == after:
        with open(seed_path, "wb") as f:
            f.write(backup)
        print("题库没有实质变化，跳过回写")
        return 0
    print(f"回写完成：新增 {res['added']} 条答案，更新 {res['updated']} 条")
    return 0


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--writeback":
        sys.exit(writeback(sys.argv[2]))
    if len(sys.argv) < 2:
        print(__doc__)
        conn = sqlite3.connect(LOCAL)
        _stats(conn, "本地题库")
        return
    other = os.path.abspath(sys.argv[1])
    if not os.path.exists(LOCAL):
        print(f"本地没有题库，直接复制 {other} -> {LOCAL}")
        with open(other, "rb") as f, open(LOCAL, "wb") as g:
            g.write(f.read())
    else:
        res = merge(LOCAL, other)
        print(f"合并完成：新增 {res['added']} 条答案，更新 {res['updated']} 条")
    conn = sqlite3.connect(LOCAL)
    _stats(conn, "本地题库")


if __name__ == "__main__":
    main()
