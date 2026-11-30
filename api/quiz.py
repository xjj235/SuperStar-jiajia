# -*- coding: utf-8 -*-
"""答题工具：题干归一化、选项解析、答案匹配（匹配不到返回空，不盲猜）"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

LETTERS = "ABCDEFGH"

_RADICAL_MAP = str.maketrans({
    "⻛": "风", "⻔": "门", "⻋": "车", "⻢": "马", "⻅": "见",
    "⻓": "长", "⻩": "黄", "⻬": "齐", "⻜": "飞", "⻰": "龙",
})

_TITLE_BRACKET = re.compile(r"^\s*[【\[][^】\]]{0,16}[】\]]\s*")
_TITLE_NUMBER = re.compile(r"^\s*(?:\(\d+\)|（\d+）|第?\d+\s*(?:[、.．)）]|题|(?=[【\[])))")
_TITLE_SCORE = re.compile(r"[（(]\s*\d+(?:\.\d+)?\s*分\s*[)）]\s*$")
_OPTION_PREFIX = re.compile(r"^\s*([A-Ha-h])\s*[.、)．:：]\s*")


@dataclass
class MatchResult:
    value: str = ""
    method: str = "blank"
    confidence: float = 0.0
    detail: str = ""

    @property
    def ok(self) -> bool:
        return bool(str(self.value).strip())

    def __bool__(self) -> bool:
        return self.ok


def normalize_title(title: Any) -> str:
    """去【单选题】/题号/分值，替代固定长度切片"""
    if title is None:
        return ""
    t = str(title).replace("\r", "").replace("\t", "")
    t = re.sub(r"\s*\n\s*", " ", t).strip()
    # 题号可能在【题型】前，也可能在后，多剥几轮直到稳定
    for _ in range(4):
        before = t
        t = _TITLE_BRACKET.sub("", t)
        t = _TITLE_NUMBER.sub("", t)
        t = _TITLE_SCORE.sub("", t).strip()
        if t == before:
            break
    return re.sub(r"\s+", " ", t).strip()


def norm_text(text: Any) -> str:
    """比较用的强归一化"""
    if text is None:
        return ""
    s = str(text).translate(_RADICAL_MAP)
    s = _OPTION_PREFIX.sub("", s).replace("\u3000", " ")
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"[，。！？；：、,.!?;:()（）\[\]【】《》<>\"“”‘’\-_/\\|~`@#$%^&*+=]", "", s)
    return s.lower()


def question_key(title: Any, qtype: str = "") -> str:
    """题库主键"""
    base = norm_text(normalize_title(title)) or str(title or "")
    return hashlib.sha1(base.encode("utf-8", errors="ignore")).hexdigest()


def split_options(options: Any) -> List[str]:
    """'A.上海\\nB.北京' -> ['A.上海','B.北京']"""
    if not options:
        return []
    lines = [ln.strip() for ln in str(options).replace("\r", "").split("\n") if ln.strip()]
    if len(lines) > 1:
        return lines
    one = lines[0] if lines else ""
    if not one:
        return []
    parts = [p.strip() for p in re.split(r"(?=\b[A-H][.、)．:：]\s?)", one) if p.strip()]
    return parts if len(parts) > 1 else [one]


def option_text(option: str) -> str:
    return _OPTION_PREFIX.sub("", str(option)).strip()


def option_letter(option: str, index: int) -> str:
    m = _OPTION_PREFIX.match(str(option))
    if m:
        return m.group(1).upper()
    return LETTERS[index] if index < len(LETTERS) else ""


def is_blank_answer(value: Any) -> bool:
    return not str(value or "").strip()


_TRUE_WORDS = ("正确", "对", "√", "是", "true", "right")
_FALSE_WORDS = ("错误", "错", "×", "否", "false", "wrong", "✗")


def parse_judgement(res: Any, true_list: Optional[List[str]] = None,
                    false_list: Optional[List[str]] = None) -> Optional[bool]:
    """判断题语义解析：True=正确 / False=错误 / None=无法判断"""
    if res is None:
        return None
    s = str(res).strip()
    if not s:
        return None
    low, up = norm_text(s), s.upper().strip()

    if up in ("A", "T", "Y", "TRUE", "RIGHT", "YES", "√") or (true_list and s in true_list):
        return True
    if up in ("B", "F", "N", "FALSE", "WRONG", "NO", "×", "✗") or (false_list and s in false_list):
        return False

    if "不正确" in low or "不对" in low or "错误" in low or "错" in low:
        return False if "不错" not in low else True
    if "不错" in low or "正确" in low:
        return True

    if any(w in s for w in _TRUE_WORDS):
        return True
    if any(w in s for w in _FALSE_WORDS):
        return False
    return None


def _similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def match_text_to_option(text: str, options: List[str]) -> MatchResult:
    """文本 → 选项：完全相等 → 包含 → 相似度(需领先第二名)"""
    target = norm_text(text)
    if not target or not options:
        return MatchResult()

    for i, opt in enumerate(options):
        if norm_text(option_text(opt)) == target:
            return MatchResult(option_letter(opt, i), "exact", 0.95, f"相等: {opt}")

    if len(target) >= 2:
        cands = []
        for i, opt in enumerate(options):
            o = norm_text(option_text(opt))
            if len(o) >= 2 and (target in o or o in target):
                cands.append((len(o), option_letter(opt, i), opt))
        if len(cands) == 1:
            return MatchResult(cands[0][1], "contains", 0.85, f"包含: {cands[0][2]}")
        if len(cands) > 1:
            cands.sort(reverse=True)
            return MatchResult(cands[0][1], "contains", 0.7, f"多重包含取最长: {cands[0][2]}")

    scored = [(_similarity(target, norm_text(option_text(o))), option_letter(o, i), o)
              for i, o in enumerate(options)]
    scored = [x for x in scored if x[0] > 0]
    if not scored:
        return MatchResult()
    scored.sort(key=lambda x: x[0], reverse=True)
    best = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    if best[0] >= 0.86:
        return MatchResult(best[1], "similarity", best[0], f"高度相似: {best[2]}")
    if best[0] >= 0.62 and (best[0] - second) >= 0.12:
        return MatchResult(best[1], "similarity", best[0], f"相似: {best[2]}")
    return MatchResult()


def extract_letters(text: Any) -> List[str]:
    s = str(text or "").upper()
    return sorted(set(ch for ch in s if ch in LETTERS))


def match_answer(res: Any, q: Dict[str, Any],
                 true_list: Optional[List[str]] = None,
                 false_list: Optional[List[str]] = None) -> MatchResult:
    """回答 → 学习通填写值（single 一个字母 / multiple 字母串 / judgement true|false / 填空原文）"""
    qtype = (q or {}).get("type") or "unknown"
    options = split_options((q or {}).get("options"))
    if is_blank_answer(res):
        return MatchResult()
    r = str(res).strip()

    if qtype in ("completion", "shortanswer"):
        text = clean_text_answer(r)
        return MatchResult(text, "text", 0.7, "填空文本") if text else MatchResult()

    if qtype == "judgement":
        val = parse_judgement(r, true_list, false_list)
        if val is not None:
            return MatchResult("true" if val else "false", "judgement", 0.9, f"{r!r}")
        letters = extract_letters(r)
        if letters and options:
            idx = LETTERS.find(letters[0])
            if 0 <= idx < len(options):
                ot = norm_text(option_text(options[idx]))
                if any(w in ot for w in ("正确", "对", "是", "√")):
                    return MatchResult("true", "judgement", 0.8, "按选项字母")
                if any(w in ot for w in ("错误", "错", "否", "×")):
                    return MatchResult("false", "judgement", 0.8, "按选项字母")
        return MatchResult()

    if qtype == "multiple":
        letters = extract_letters(r)
        if letters:
            return MatchResult("".join(letters), "letter", 0.9, "字母")
        chunks = [c for c in re.split(r"[\n,，、;；|/]+", r) if c.strip()] or [r]
        picked = []
        for c in chunks:
            mr = match_text_to_option(c, options)
            if mr.ok and mr.value not in picked:
                picked.append(mr.value)
        if picked:
            return MatchResult("".join(sorted(picked)), "similarity", 0.75, f"{picked}")
        return MatchResult()

    letters = extract_letters(r)
    if letters:
        return MatchResult(letters[0], "letter", 0.9, "字母")
    mr = match_text_to_option(r, options)
    return mr if mr.ok else MatchResult()


_TEXT_PREFIX = re.compile(r"^\s*(?:答案|正确答案|参考答案|答)\s*[:：]\s*")


def clean_text_answer(text: str) -> str:
    """填空答案清洗：去前缀/引号、换行合并"""
    if text is None:
        return ""
    s = str(text).strip()
    for _ in range(3):
        s2 = _TEXT_PREFIX.sub("", s)
        s2 = re.sub(r"^\s*答案\s*(?:是|为)\s*[:：]?\s*", "", s2)
        if s2 == s:
            break
        s = s2
    s = s.strip().strip("\"'“”‘’").strip()
    s = re.sub(r"\s*\n\s*", "，", s)
    s = re.sub(r"[，,]\s*[，,]+", "，", s).strip("，,;； ")
    return s.replace("**", "").replace("__", "").strip()
