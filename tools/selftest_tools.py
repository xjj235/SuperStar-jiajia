"""题库工具的离线自检（不联网、不碰真实种子）。

用法: python tools/selftest_tools.py
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bank_sync  # noqa: E402

OK = 0
BAD = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global OK, BAD
    if cond:
        OK += 1
        print(f"  OK   {name}")
    else:
        BAD += 1
        print(f"  FAIL {name} {extra}")


def _make(path: str, rows) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(bank_sync.SCHEMA)
    for qkey, title, answer, source, conf, verified in rows:
        conn.execute(
            "INSERT INTO questions(qkey,title,qtype,options,first_seen,last_seen,hits) VALUES(?,?,?,?,0,0,1)",
            (qkey, title, "single", "A.甲\nB.乙"),
        )
        conn.execute(
            "INSERT INTO answers(qkey,answer,source,confidence,verified,ok,fail,updated_at)"
            " VALUES(?,?,?,?,?,0,0,1)",
            (qkey, answer, source, conf, verified),
        )
    conn.commit()
    conn.close()


def main() -> int:
    d = tempfile.mkdtemp(prefix="bank_tool_test_")
    try:
        src = os.path.join(d, "src.sqlite3")
        dst = os.path.join(d, "dst.sqlite3")
        _make(src, [("k1", "题1", "A", "ai", 0.5, 0), ("k2", "题2", "B", "correct", 1.0, 1)])
        _make(dst, [("k1", "题1", "C", "ai", 0.4, 0)])

        res = bank_sync.merge(dst, src)
        check("合并新增一条", res["added"] == 1, str(res))
        conn = sqlite3.connect(dst)
        ans1 = conn.execute("SELECT answer FROM answers WHERE qkey='k1'").fetchone()[0]
        conn.close()
        check("同来源按 confidence 取胜", ans1 == "A", ans1)
        check("再次合并幂等", bank_sync.merge(dst, src)["added"] == 0)

        # 缺表的老库也应该能合并
        old = os.path.join(d, "old.sqlite3")
        conn = sqlite3.connect(old)
        conn.execute(
            "CREATE TABLE questions(qkey TEXT PRIMARY KEY, title TEXT, qtype TEXT, options TEXT,"
            " first_seen REAL, last_seen REAL, hits INTEGER DEFAULT 0)"
        )
        conn.execute(
            "CREATE TABLE answers(qkey TEXT PRIMARY KEY, answer TEXT NOT NULL, source TEXT,"
            " confidence REAL, verified INTEGER DEFAULT 0, ok INTEGER DEFAULT 0, fail INTEGER DEFAULT 0,"
            " updated_at REAL)"
        )
        conn.execute("INSERT INTO answers VALUES('k3','D','ai',0.5,0,0,0,1)")
        conn.commit()
        conn.close()
        res = bank_sync.merge(dst, old)
        check("缺 submissions/history 表也能合并", res["added"] == 1, str(res))

        # writeback 语义指纹：没有实质变化时不改文件
        seed = os.path.join(d, "seed.sqlite3")
        shutil.copy(dst, seed)
        before = open(seed, "rb").read()
        bank_sync.LOCAL = os.path.join(d, "local.sqlite3")
        shutil.copy(dst, bank_sync.LOCAL)
        code = bank_sync.writeback(seed)
        check("没有新内容时回写退出码为 0", code == 0, str(code))
        check("没有新内容时种子字节不变", open(seed, "rb").read() == before)
    finally:
        shutil.rmtree(d, ignore_errors=True)

    print(f"\n工具自检: 通过 {OK} / 失败 {BAD}")
    return 0 if BAD == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
