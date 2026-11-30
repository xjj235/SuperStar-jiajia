# -*- coding: utf-8 -*-
"""自迭代题库：复用已答题、提交后回读标准答案并纠错"""
from __future__ import annotations

import atexit
import os
import re
import sqlite3
import threading
import time
from typing import Dict, Iterable, List, Optional, Tuple

from api.logger import logger

DEFAULT_PATH = "question_bank.sqlite3"

# 来源可信度，越大越可信
SOURCE_RANK = {
    "correct": 100, "verified": 90, "manual": 80,
    "ai": 50, "provider": 40, "cache": 30, "random": 0,
}

_SCHEMA = """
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
CREATE INDEX IF NOT EXISTS idx_sub_batch ON submissions(batch);
CREATE INDEX IF NOT EXISTS idx_sub_qkey  ON submissions(qkey);
"""


def _now() -> float:
    return time.time()


class QuestionBank:
    def __init__(self, path: str = DEFAULT_PATH, enabled: bool = True):
        self.path = path or DEFAULT_PATH
        self.enabled = bool(enabled)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._last_error = 0.0
        self._mem: Dict[str, Tuple[Optional[dict], float]] = {}
        self._mem_ttl = 120.0

    def _db(self) -> Optional[sqlite3.Connection]:
        if not self.enabled:
            return None
        with self._lock:
            if self._conn is None:
                try:
                    parent = os.path.dirname(os.path.abspath(self.path))
                    if parent and not os.path.isdir(parent):
                        os.makedirs(parent, exist_ok=True)
                    conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    conn.executescript(_SCHEMA)
                    conn.commit()
                    self._conn = conn
                    logger.info(f"题库已加载 -> {os.path.abspath(self.path)}")
                except Exception as e:
                    self._warn(f"题库初始化失败，本次不启用: {e}")
                    self.enabled = False
                    return None
            return self._conn

    def _warn(self, msg: str):
        now = _now()
        if now - self._last_error > 60:
            self._last_error = now
            logger.warning(msg)

    def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.commit()
                    # WAL 里的数据必须落回主库，否则只缓存主文件会丢最近的答案
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def register(self, q: dict, qkey: str):
        conn = self._db()
        if conn is None:
            return
        try:
            with self._lock, conn:
                conn.execute(
                    """INSERT INTO questions(qkey,title,qtype,options,first_seen,last_seen,hits)
                       VALUES(?,?,?,?,?,?,1)
                       ON CONFLICT(qkey) DO UPDATE SET
                         last_seen=excluded.last_seen, hits=hits+1,
                         qtype=excluded.qtype, options=excluded.options""",
                    (qkey, str(q.get("title") or ""), q.get("type"),
                     str(q.get("options") or "")[:4000], _now(), _now()),
                )
        except Exception as e:
            self._warn(f"题库登记失败: {e}")

    def lookup(self, qkey: str, min_confidence: float = 0.0) -> Optional[dict]:
        if not self.enabled:
            return None
        cached = self._mem.get(qkey)
        if cached and _now() - cached[1] < self._mem_ttl:
            row = cached[0]
        else:
            conn = self._db()
            if conn is None:
                return None
            try:
                with self._lock:
                    r = conn.execute(
                        "SELECT answer,source,confidence,verified,ok,fail FROM answers WHERE qkey=?",
                        (qkey,)).fetchone()
                row = dict(r) if r else None
            except Exception as e:
                self._warn(f"题库查询失败: {e}")
                return None
            self._mem[qkey] = (row, _now())
        if not row or not str(row.get("answer") or "").strip():
            return None
        if float(row.get("confidence") or 0) < min_confidence and not row.get("verified"):
            return None
        return row

    def record(self, q: dict, qkey: str, answer: str, source: str = "ai",
               confidence: float = 0.5) -> bool:
        """写入答案：来源更强才覆盖，已验证答案不被弱来源冲掉"""
        answer = str(answer or "").strip()
        if not answer or not self.enabled:
            return False
        rank = SOURCE_RANK.get(source, 10)
        conn = self._db()
        if conn is None:
            return False
        try:
            with self._lock, conn:
                old = conn.execute(
                    "SELECT answer,source,confidence,verified,ok,fail FROM answers WHERE qkey=?",
                    (qkey,)).fetchone()
                if old is None:
                    conn.execute(
                        """INSERT INTO answers(qkey,answer,source,confidence,verified,ok,fail,updated_at)
                           VALUES(?,?,?,?,?,0,0,?)""",
                        (qkey, answer, source, float(confidence),
                         1 if source == "correct" else 0, _now()))
                else:
                    old = dict(old)
                    old_rank = SOURCE_RANK.get(old.get("source") or "", 10)
                    old_conf = float(old.get("confidence") or 0)
                    if str(old.get("answer") or "").strip() == answer:
                        conn.execute(
                            """UPDATE answers SET verified=?, ok=ok+1,
                                   confidence=MAX(confidence,?), updated_at=? WHERE qkey=?""",
                            (1 if source in ("correct", "verified") else old.get("verified") or 0,
                             float(confidence), _now(), qkey))
                    else:
                        blocked = bool(old.get("verified")) and source != "correct" \
                            and int(old.get("fail") or 0) < 3
                        better = rank > old_rank or (rank == old_rank and confidence > old_conf + 1e-9)
                        if blocked:
                            logger.debug(f"题库保留已验证答案，忽略 {source}: {answer[:30]}")
                        elif better or source == "correct":
                            conn.execute(
                                """UPDATE answers SET answer=?, source=?, confidence=?,
                                       verified=?, updated_at=? WHERE qkey=?""",
                                (answer, source, float(confidence),
                                 1 if source == "correct" else 0, _now(), qkey))
                            conn.execute(
                                "INSERT INTO history(qkey,old_answer,new_answer,source,ts) VALUES(?,?,?,?,?)",
                                (qkey, old.get("answer"), answer, source, _now()))
                            logger.info(f"题库更新[{source}] {old.get('answer')!r} -> {answer!r}")
                self._mem.pop(qkey, None)
                return True
        except Exception as e:
            self._warn(f"题库写入失败: {e}")
            return False

    def record_submissions(self, batch: str, items: Iterable[Tuple[str, str, str]]) -> int:
        if not self.enabled:
            return 0
        rows = [(batch, k, a, st, _now()) for k, a, st in items]
        if not rows:
            return 0
        conn = self._db()
        if conn is None:
            return 0
        try:
            with self._lock, conn:
                conn.executemany(
                    "INSERT INTO submissions(batch,qkey,answer,status,created_at) VALUES(?,?,?,?,?)",
                    rows)
            return len(rows)
        except Exception as e:
            self._warn(f"记录提交流水失败: {e}")
            return 0

    def settle(self, batch: str, learned: Dict[str, str]) -> int:
        """提交后结算：learned={qkey: 标准答案}，不一致则纠错"""
        if not self.enabled or not batch:
            return 0
        conn = self._db()
        if conn is None:
            return 0
        fixed = 0
        try:
            with self._lock, conn:
                subs = conn.execute(
                    "SELECT qkey,answer FROM submissions WHERE batch=?", (batch,)).fetchall()
                for s in subs:
                    qkey = s["qkey"]
                    mine = str(s["answer"] or "").strip()
                    correct = str(learned.get(qkey) or "").strip()
                    if correct and mine and mine != correct:
                        cur = conn.execute(
                            """UPDATE answers SET answer=?,source='correct',confidence=1.0,
                                   verified=1,fail=fail+1,updated_at=? WHERE qkey=?""",
                            (correct, _now(), qkey))
                        if cur.rowcount == 0:
                            conn.execute(
                                """INSERT INTO answers(qkey,answer,source,confidence,verified,ok,fail,updated_at)
                                   VALUES(?,?,'correct',1.0,1,0,1,?)""",
                                (qkey, correct, _now()))
                        conn.execute(
                            "INSERT INTO history(qkey,old_answer,new_answer,source,ts) VALUES(?,?,?,?,?)",
                            (qkey, mine, correct, "correct", _now()))
                        fixed += 1
                        logger.info(f"题库纠错 -> {correct}（原 {mine or '空'}）")
                    elif correct:
                        cur = conn.execute(
                            """UPDATE answers SET ok=ok+1,verified=1,confidence=1.0,
                                   updated_at=? WHERE qkey=?""", (_now(), qkey))
                        if cur.rowcount == 0:
                            conn.execute(
                                """INSERT INTO answers(qkey,answer,source,confidence,verified,ok,fail,updated_at)
                                   VALUES(?,?,'correct',1.0,1,1,0,?)""",
                                (qkey, correct, _now()))
                    conn.execute(
                        "UPDATE submissions SET status='done' WHERE batch=? AND qkey=?",
                        (batch, qkey))
                self._mem.clear()
        except Exception as e:
            self._warn(f"题库结算失败: {e}")
        return fixed

    def learn_from_html(self, html: str) -> Dict[str, str]:
        """解析已批阅作业页，返回 {qkey: 标准答案}"""
        if not html or not self.enabled:
            return {}
        try:
            from bs4 import BeautifulSoup
            from api.quiz import match_answer, question_key
        except Exception as e:
            self._warn(f"学习模块导入失败: {e}")
            return {}

        learned: Dict[str, str] = {}
        try:
            soup = BeautifulSoup(html, "lxml")
            for div in soup.find_all("div", class_="singleQuesId"):
                q = _parse_review_question(div)
                if not q or not q["title"]:
                    continue
                raw = _extract_correct_answer(div) or _extract_my_answer(div)
                if not raw:
                    continue
                mr = match_answer(raw, q)
                if mr.ok:
                    learned[question_key(q["title"], q["type"])] = mr.value
        except Exception as e:
            self._warn(f"解析标准答案失败: {e}")
        return learned

    def stats(self) -> dict:
        conn = self._db()
        if conn is None:
            return {"enabled": False}
        try:
            with self._lock:
                q = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
                a = conn.execute("SELECT COUNT(*) FROM answers").fetchone()[0]
                v = conn.execute("SELECT COUNT(*) FROM answers WHERE verified=1").fetchone()[0]
                s = conn.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]
            return {"enabled": True, "path": os.path.abspath(self.path),
                    "questions": q, "answers": a, "verified": v, "submissions": s}
        except Exception as e:
            self._warn(f"题库统计失败: {e}")
            return {"enabled": True, "error": str(e)}


_ANS_PATTERNS = [
    re.compile(r"正确答案\s*[:：]\s*([^\s<]{1,80})"),
    re.compile(r"正确答案\s*[:：]\s*([^<\n]{1,80})"),
    re.compile(r"标准答案\s*[:：]\s*([^<\n]{1,80})"),
    re.compile(r"答案\s*[:：]\s*([^<\n]{1,80})"),
]


def _looks_like_label(s: str) -> bool:
    """「正确答案：」这类纯标签，不能当作答案"""
    t = (s or "").strip()
    if not t:
        return True
    if t.endswith(("：", ":")):
        return True
    return bool(re.fullmatch(r"(?:正确答案|标准答案|我的答案|答案|得分|回答)", t))


def _extract_correct_answer(div) -> str:
    try:
        # 已批阅页格式：正确答案单独放在 correctAnswer 区
        for sel in (".correctAnswer .answerCon", ".correctAnswerBx .correctAnswer", ".correctAnswer"):
            el = div.select_one(sel)
            if el is None:
                continue
            cand = _clean_answer_fragment(el.get_text(" ", strip=True))
            if cand and not _looks_like_label(cand) and not re.search(r"我的答案|回答|得分", cand):
                return cand

        for cls in ("rightAnswer", "colorDeep", "Py_answer", "answerTxt"):
            for el in div.find_all(class_=cls):
                txt = el.get_text(" ", strip=True)
                if not txt:
                    continue
                for pat in _ANS_PATTERNS:
                    m = pat.search(txt)
                    if m:
                        frag = _clean_answer_fragment(m.group(1))
                        if frag and not _looks_like_label(frag):
                            return frag
                cand = _clean_answer_fragment(txt)
                if cand and len(cand) <= 60 and not _looks_like_label(cand) \
                        and not re.search(r"我的答案|回答|得分", cand):
                    return cand

        for line in div.get_text("\n", strip=True).split("\n"):
            for pat in _ANS_PATTERNS:
                m = pat.search(line)
                if m:
                    frag = _clean_answer_fragment(m.group(1))
                    if frag and not _looks_like_label(frag):
                        return frag
    except Exception:
        return ""
    return ""


_REVIEW_TYPE_LABELS = (
    ("单选题", "single"),
    ("多选题", "multiple"),
    ("判断题", "judgement"),
    ("填空题", "completion"),
)


def _qtype_from_label(text: str) -> str:
    for label, qtype in _REVIEW_TYPE_LABELS:
        if label in (text or ""):
            return qtype
    return "shortanswer"


def _parse_review_question(div) -> Optional[dict]:
    """已批阅页的题目卡片：题干 / 选项 / 题型"""
    try:
        title_el = div.select_one(".qtContent") or div.select_one(".Zy_TItle")
        title = title_el.get_text(" ", strip=True) if title_el else ""
        options = []
        for li in div.select("ul.Zy_ulTop li"):
            letter_el = li.select_one("i.fl")
            a_el = li.select_one("a")
            letter = (letter_el.get_text(" ", strip=True) if letter_el else "").rstrip("、.． ")
            body = a_el.get_text(" ", strip=True) if a_el else li.get_text(" ", strip=True)
            options.append(f"{letter}.{body}" if letter else body)
        return {"id": div.get("data") or "", "title": title,
                "type": _qtype_from_label(title), "options": options}
    except Exception:
        return None


def _extract_my_answer(div) -> str:
    """答对的题没有标准答案区，我的答案就是正确答案"""
    try:
        if div.select_one(".marking_dui") is None:
            return ""
        el = div.select_one(".myAnswer .answerCon") or div.select_one(".myAnswerBx .answerCon")
        if el is None:
            return ""
        return _clean_answer_fragment(el.get_text(" ", strip=True))
    except Exception:
        return ""


def _clean_answer_fragment(text: str) -> str:
    if not text:
        return ""
    s = str(text).strip()
    s = re.sub(r"^[（(]\s*([A-Ha-h])\s*[)）]\s*", r"\1", s)
    s = re.sub(r"[（(]\s*\d+(?:\.\d+)?\s*分\s*[)）]", "", s)
    return s.strip().strip("。；;，,、|").strip()


_bank_lock = threading.Lock()
_bank: Optional[QuestionBank] = None
_atexit_done = False


def _close_on_exit():
    global _bank
    try:
        if _bank is not None:
            _bank.close()
    except Exception:
        pass


def get_bank(path: Optional[str] = None, enabled: bool = True) -> QuestionBank:
    global _bank, _atexit_done
    with _bank_lock:
        want = path or os.environ.get("TIKU_BANK_PATH") or DEFAULT_PATH
        if _bank is None or _bank.path != want or _bank.enabled != bool(enabled):
            if _bank is not None:
                _bank.close()
            _bank = QuestionBank(path=want, enabled=enabled)
            if not _atexit_done:
                atexit.register(_close_on_exit)  # 退出前把 WAL 落盘
                _atexit_done = True
        return _bank
