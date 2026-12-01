# -*- coding: utf-8 -*-
"""离线自检：python selftest.py（不联网，主要验证题干归一化、答案匹配、题库迭代）"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from api.quiz import normalize_title, match_answer, question_key
from api.question_bank import QuestionBank

FAILED = []


def check(name, cond, extra=""):
    print(("  OK   " if cond else "  FAIL ") + name + ("" if cond else f"  <- {extra}"))
    if not cond:
        FAILED.append(name)


def main():
    print("[1] 题干归一化")
    check("去题型前缀/分值", normalize_title("【单选题】中国的首都是？（2.0分）") == "中国的首都是？")
    check("去题号", normalize_title("1、下列哪个正确") == "下列哪个正确")

    print("[2] 答案匹配")
    single = {"type": "single", "options": "A.上海\nB.北京\nC.广州"}
    multi = {"type": "multiple", "options": "A.甲\nB.乙\nC.丙"}
    judge = {"type": "judgement", "options": "A.正确\nB.错误"}
    comp = {"type": "completion", "options": ""}
    check("单选字母", match_answer("B", single).value == "B")
    check("单选文本", match_answer("北京", single).value == "B")
    check("单选未知不盲选", match_answer("不知道", single).value == "")
    check("多选字母归一", match_answer("C,A", multi).value == "AC")
    check("多选文本", match_answer("甲、丙", multi).value == "AC")
    check("判断正确", match_answer("√", judge).value == "true")
    check("判断错误", match_answer("不正确", judge).value == "false")
    check("判断「不错」", match_answer("不错", judge).value == "true")
    check("填空去前缀", match_answer("答案：北京", comp).value == "北京")

    print("[3] 题库迭代")
    bank = QuestionBank(path=os.path.join(tempfile.mkdtemp(), "bank.sqlite3"))
    q = {"title": "中国的首都是？", "type": "single", "options": single["options"]}
    k = question_key(normalize_title(q["title"]), "single")
    check("空库无答案", bank.lookup(k) is None)
    bank.record(q, k, "B", source="ai", confidence=0.8)
    check("写入可查", (bank.lookup(k) or {}).get("answer") == "B")
    bank.record(q, k, "A", source="provider", confidence=0.9)
    bank._mem.clear()
    check("弱来源不覆盖", bank.lookup(k)["answer"] == "B")
    bank.record_submissions("b1", [(k, "B", "cover")])
    check("提交后纠错", bank.settle("b1", {k: "A"}) == 1)
    bank._mem.clear()
    hit = bank.lookup(k) or {}
    check("纠错已生效", hit.get("answer") == "A" and hit.get("verified") == 1)

    print("[4] 已批阅页学习")
    review_html = """
    <div class="TiMu newTiMu ans-cc singleQuesId" data="1" id="question1">
      <div class="Zy_TItle"><div class="qtContent"><span class="newZy_TItle">【单选题】</span><p>水的化学式是？</p></div></div>
      <ul class="Zy_ulTop"><li><i class="fl">A、</i><a><p>CO2</p></a></li><li><i class="fl">B、</i><a><p>H2O</p></a></li></ul>
      <div class="newAnswerBx"><div class="correctAnswer"><div class="answerCon"> B </div></div></div>
    </div>
    <div class="TiMu newTiMu ans-cc singleQuesId" data="2" id="question2">
      <div class="Zy_TItle"><div class="qtContent"><span class="newZy_TItle">【判断题】</span><p>太阳从西边升起。</p></div></div>
      <ul class="Zy_ulTop"><li><i class="fl">A、</i><a><p>正确</p></a></li><li><i class="fl">B、</i><a><p>错误</p></a></li></ul>
      <div class="newAnswerBx"><div class="myAnswer"><span>我的答案：</span><div class="answerCon"> B </div></div><span class="marking_dui"></span></div>
    </div>
    """
    learned = bank.learn_from_html(review_html)
    check("正确答案区", learned.get(question_key("水的化学式是？", "single")) == "B")
    check("答对按我的答案", learned.get(question_key("太阳从西边升起。", "judgement")) == "false")

    print()
    print("[5] 投票/问卷")
    from api.base import Chaoxing
    marg = Chaoxing._parse_marg(
        'mArg = "";\ntry{\n  mArg = {"attachments":[{"jtoken":"abc","property":{"mid":"m1"}}],'
        '"defaults":{"knowledgeid":"123"}};\n}catch(e){}'
    )
    check("mArg 解析", (marg.get("defaults") or {}).get("knowledgeid") == "123")
    check("mArg 附件 jtoken", (marg.get("attachments") or [{}])[0].get("jtoken") == "abc")

    print()
    print("FAILED:", FAILED if FAILED else "none")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
