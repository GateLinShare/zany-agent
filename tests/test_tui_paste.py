"""无标记粘贴收集(PyCharm/ConPTY 不透传 bracketed paste)自检: python tests/test_tui_paste.py
重放探针实测时序: 整块 <1ms 到齐、行间 \\r、末尾孤立 \\r 晚 ~100ms。
"""
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from rich.console import Console

from core import tui
from core.tui import Term, ZanyTui


def make_tui():
    out = io.StringIO()

    class FakeAgent:
        tools = ["read_file"]

    t = ZanyTui(".", agent=FakeAgent(),
                term=Term(out=out, inp=io.StringIO()),
                console=io.StringIO() and __import__("rich").console.Console(file=io.StringIO(), width=80))
    return t


class Flow:
    """more_input 桩: 按脚本决定窗口内是否还有输入在途。"""
    def __init__(self, answers):
        self.answers = list(answers)

    def __call__(self, window=0.02):
        return self.answers.pop(0) if self.answers else False


def feed(t, keys, more):
    """依次喂键; more 为该键时 more_input 的应答序列(None=不桩, 用真值 False)。"""
    t.term.more_input = Flow(more) if more else (lambda w=0.02: False)
    for k in keys:
        t._on_key(k)


def main():
    tmp = tempfile.mkdtemp()

    # ---- 1. 探针时序重放: 整块高速注入 + 末尾孤立 \r → 折叠占位符, 不自动提交 ----
    t = make_tui()
    submitted = []
    t._submit = lambda text: submitted.append(text)
    t.hist_idx = -1
    body = "技能安装=解压一个子目录\r\n十一、重连排障实录\r\n最后一段 " + "x" * 900
    # more 应答: 每个换行键(\r、\n 各算一键)问一次 + 首字符开流一次;
    # 末孤立 \r 应 False = 流断 → 折叠。中间换行应 True = 流继续
    feed(t, list(body) + ["\r"],
         [True, True, True, True, True, False])
    assert t._np is None, "流断后应退出收集态"
    assert "[Pasted text #1 +" in t.ed.text(), t.ed.text()
    assert t.ed.text().count("\n") == 0, "折叠后输入框应是单行占位符"
    assert not submitted, "粘贴流断不应自动提交"
    t.term.more_input = lambda w=0.02: False
    t._on_key("\r")  # 用户回车提交
    assert len(submitted) == 1, submitted
    full = submitted[0]
    assert "技能安装=解压一个子目录\n十一、重连排障实录\n最后一段 " in full, full[:80]
    assert "x" * 900 in full, "expand 应还原粘贴原文"

    # ---- 2. 手打不误判: more_input False → 直插编辑器 ----
    t = make_tui()
    t._submit = lambda text: None
    feed(t, list("hello"), [False] * 5)
    assert t._np is None and t.ed.text() == "hello", (t._np, t.ed.text())

    # ---- 3. 收集中控制键混入: 内容放回编辑器再走正常分支 ----
    t = make_tui()
    t._submit = lambda text: None
    t.hist = []
    feed(t, ["a"] + list("bc"), [True])   # 'a' 开流, 'b''c' 攒
    t._on_key("UP")                        # UP → flush 放回 + 历史导航(空历史无操作)
    assert t._np is None and "ab" in t.ed.text() or t.ed.text() == "abc", t.ed.text()
    assert t.ed.text() == "abc", t.ed.text()

    # ---- 4. 流尾无换行的短粘贴: flush 后原样放回(不折叠), 光标停住等回车 ----
    t = make_tui()
    submitted2 = []
    t._submit = lambda text: submitted2.append(text)
    feed(t, list("短粘贴"), [True])
    assert t._np == "短粘贴", t._np
    t._np_flush()
    assert t._np is None and t.ed.text() == "短粘贴", t.ed.text()
    assert not submitted2

    # ---- 5. 以换行开头的无标记粘贴: \r 开流 ----
    t = make_tui()
    t._submit = lambda text: None
    t.term.more_input = Flow([True, False])  # \r 开流; 末 \r 后无后续 → 流断
    t._on_key("\r")            # 开流
    t._on_key("a")
    t._on_key("\r")            # 流断 → flush(末 \r 是粘贴内容的一部分, 照攒)
    assert t._np is None and t.ed.text() == "\na\n", repr(t.ed.text())

    print("ok")


if __name__ == "__main__":
    main()
