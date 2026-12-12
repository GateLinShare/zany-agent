"""防闪回归检查: 活动区重绘必须单次 write + 内容光标都没变时跳过。
跑法: uv run tests/test_tui_frame.py"""

import io
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.tui import ZanyTui as Tui  # noqa: E402


class _FakeTerm:
    vt = True

    def __init__(self):
        self.buf = io.StringIO()
        self.writes = 0

    def write(self, s):
        self.writes += 1
        self.buf.write(s)


def make_tui():
    stub = types.SimpleNamespace(tools=[])
    t = Tui.__new__(Tui)  # 绕过 __init__ 的 build_agent
    for k, v in {
        "workdir": ".", "agent": stub, "term": _FakeTerm(), "busy": False,
        "ed": type("E", (), {"lines": ["hello"], "cy": 0, "cx": 5})(),
        "_frame_rows": 0, "_park_down": 0, "_last_rows": None, "_last_cur": None,
        "_seg": {"think": "", "text": ""}, "_seg_lock": __import__("threading").Lock(),
        "_inflight": {}, "_turn_t0": None, "_verb": 0, "_out_chars": 0,
        "_last_tin": 0, "_exit_pending": 0.0, "_pending_pick": None,
    }.items():
        setattr(t, k, v)
    return t


t = make_tui()
t._render_frame()
assert t.term.writes == 1, f"首帧应 1 次 write, 实际 {t.term.writes}"
n1 = len(t.term.buf.getvalue())

t._render_frame()  # 状态没变: 不许写
assert t.term.writes == 1, "内容与光标都没变却重绘了"

t.ed.cx = 3  # 只动光标: 必须重定位(帧内容同)
t._render_frame()
assert t.term.writes == 2, "光标移动被跳过, 终端光标会停在旧位"

t.ed.lines = ["hello", "world"]  # 内容变了: 重绘
t._render_frame()
assert t.term.writes == 3

for w in t.term.buf.getvalue().split("\x1b[?2026h")[1:]:
    assert w.count("\x1b[?2026l") == 1 and w.count("\x1b[?25l") == 1 and w.count("\x1b[?25h") == 1
print("ok: 单次 write / 未变跳过 / 移位重定位 / 同步更新成对")

# ---- 2026-11-16 刷屏回归: ambiguous 宽字符(——“”–)必须按全宽计 ----
# rich 按半宽算, 中文终端(JetBrains/CJK 字体)画全宽 → 帧行被终端二次折行 →
# 帧高失配 → 擦帧欠擦, 每次重绘漏顶部残帧行进滚动区(忙时每秒堆 2 行)。
from core.tui import cells
assert cells("——") == 4 and cells("“”") == 4 and cells("–·") == 4, "ambiguous 应全宽"
assert cells("─│") == 2, "box drawing 恒窄(边框靠它)"
assert cells("ab12") == 4 and cells("你好") == 4
# 帧行在 w-2 内折完, 按“ambiguous 全宽”语义量也不超终端宽 → 终端不再自行折行
_txt = ("两帧的框都罩着人（f192 是整个人，f158 是垂手的手臂——手持烟在体侧的位置）。"
        "像是“抽烟的人”检测器而非烟头检测器，命中窗口落在方案C 判定的 4.5–10s 内。跑负例测误报：")
for r in t._wrap_tail(_txt, 148, 6):
    assert cells(r) <= 148, f"折行后仍超宽: {cells(r)} {r[:30]}"
print("ok: ambiguous 全宽计入, 帧行终端内不二次折行")

# ---- 2026-11-27 粘贴狂闪回归: 编辑器超屏必须截尾, 帧不得高于终端 ----
# PyCharm/conhost 无标记粘贴整段原文进编辑器 → 帧高超屏 → 每键重绘必滚屏。
import re as _re
import shutil
h = shutil.get_terminal_size((100, 24)).lines
t.ed.lines = [f"log line {i}" for i in range(200)]
t.ed.cy, t.ed.cx = 199, 5
t._render_frame()
body = t.term.buf.getvalue().rsplit("\x1b[?2026h", 1)[-1]
n_rows = body.count("\n") - 1  # 帧体行数(每行一个 \n, 末尾多带一个)
assert n_rows <= h, f"帧体 {n_rows} 行超过终端 {h} 行, 重绘必滚屏狂闪"
assert "log line 199" in body, "光标行被截掉, 输入不可见"
m = _re.search(r"\x1b\[(\d+)A\x1b\[(\d+)G", body)
assert m, "缺光标定位序列"
assert int(m.group(1)) <= n_rows, "光标上移量超帧高, 定位错行"
# 光标移到很上面的旧行: 窗口跟光标走, 上略提示 + 光标行仍在帧内
t.ed.cy, t.ed.cx = 2, 3
t._render_frame()
body2 = t.term.buf.getvalue().rsplit("\x1b[?2026h", 1)[-1]
assert "上略" in body2 and "log line 2" in body2, "光标上移后窗口没跟上"
print("ok: 编辑器超屏截尾, 帧不高于终端, 光标可见且定位正确")

# ---- 2026-12-05 在途工具行残帧: 帧内嵌 \n 被终端真折行, 帧高记账失配 → 欠擦刷屏 ----
# execute 多行命令原样进在途行, 一个逻辑行渲染成 N 个视觉行, len(rows) 只记 1,
# 擦帧只擦记账行数, 每秒重绘漏一批残帧进滚动区(同段内容重复绘制的根因)。
import time as _time  # noqa: E402
t.busy = True
t._turn_t0 = _time.monotonic()
t._inflight = {"t1": ("execute", {"command": 'cd /x && uv run python -c "\nimport sys\nfrom pathlib import Path\nprint(1)\n"'})}
t._last_rows = None
t._render_frame()
body3 = t.term.buf.getvalue().rsplit("\x1b[?2026h", 1)[-1]
n3 = body3.count("\n")  # 帧体 = N-1 个分隔 \n + 末尾 1 个; 无内嵌换行时恰好 = len(rows)
assert t._frame_rows == n3, f"帧高记账 {t._frame_rows} 行 != 终端实际 {n3} 行, 擦帧必欠擦"
assert body3.count("import sys") == 1 and "\nimport" not in body3, "在途工具行内嵌了裸换行"
t.busy = False
print("ok: 在途工具行单行化, 帧高记账与终端实际行数一致")
# ---- 2026-11-24 残帧刷屏二犯: 帧宽必须问 stdin tty, 不许信 COLUMNS/stdout ----
# shutil.get_terminal_size 先信 COLUMNS 环境变量、stdout 非终端时退固定值;
# web 终端/套壳里两者都可能是错值 → 帧按错宽画 → 行被真终端二次折行 →
# 帧高失配 → 擦帧欠擦 → 忙时每秒把在途工具行漏进滚动区。
import os as _os  # noqa: E402
from core.tui import _term_width  # noqa: E402

_os.environ["COLUMNS"] = "123"  # 干许项: 老逻辑会拿它当真
_real_gts = _os.get_terminal_size
_os.get_terminal_size = lambda *a, **k: (_ for _ in ()).throw(OSError())  # ioctl 全拿不到
assert _term_width() == 100, f"两路 ioctl 不可用应退 100, 实际 {_term_width()}"
_os.get_terminal_size = lambda *a, **k: _os.terminal_size((88, 24))
assert _term_width() == 88, f"应问 tty 得 88, 实际 {_term_width()}"
del _os.environ["COLUMNS"]
print("ok: 帧宽与 COLUMNS 环境变量脱钩")

# 帧行永不顶满终端宽(立即换行型终端整宽行会被折成两行 → 帧高失配)
import re as _re  # noqa: E402
import time as _time  # noqa: E402

t2 = make_tui()
t2.busy = True
t2._turn_t0 = _time.monotonic()
t2._inflight["x"] = ("execute", {"command": "timeout 90 sshpass -p 'VM@sinovatio1' ssh root@pod '重启完成，pod 里验证工具层实际解析'"})
t2._render_frame()
w_now = _term_width()  # 测试进程 stdin 可能是真终端, 宽度以实测为准
body = t2.term.buf.getvalue()
vis_rows = [_re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", ln) for ln in body.split("\n")]
for vr in vis_rows:
    assert cells(vr) <= w_now - 1, f"帧行顶满/超宽(会折行→欠擦): {cells(vr)} {vr[:40]!r}"
assert "─" * w_now not in body, "边框行顶满终端宽, 立即换行型终端会被折成两行"
assert "─" * (w_now - 1) in body, "边框行没画出来?"
print("ok: 帧行全部 < 终端宽, 边框不顶满")
