"""tui 漂移回归(真机截图 bug: 每敲一键输入框上浮一行): uv run --with pyte tests/test_tui_pty.py

真 pty + pyte 虚拟终端逐键喂字, 断言输入框顶边行号在打字全程不动。
另含 2026-11-24 残帧刷屏回归: COLUMNS 环境变量撒谎时忙时重绘不许漏帧行进滚动区。
"""
import fcntl
import json
import os
import pty
import select
import struct
import subprocess
import sys
import termios
import time

try:
    import pyte  # noqa: F401 — 真机 pty 回归依赖, 直跑按文档 uv run --with pyte
except ImportError:
    if "pytest" in sys.modules:
        import pytest
        pytest.skip("pyte 未装: uv run --with pyte tests/test_tui_pty.py", allow_module_level=True)
    raise

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DRIVER = r'''
import sys
sys.path.insert(0, "/data01/tsn/code/tsn_files/zany-agent")
from core import tui


class FakeAgent:
    tools = ["read_file"]
    def __init__(self):
        self.usage = {"input": 0, "output": 0, "calls": 0}
        self._last_prompt_tokens = None
    def _system(self): return "sys"
    def restore(self, u): self.usage.update(u)
    def interrupt(self, reason=""): pass
    def add_tools(self, tools): return []
    def stream(self, msgs):
        yield ("text", "drift check")
        yield ("usage", 100, 5)
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": "done"}]})


tui.build_agent = lambda *a, **k: FakeAgent()
tui.main()
'''

# 2026-11-24 残帧刷屏二犯: COLUMNS 撒谎/stdout 非终端时老逻辑按错宽画帧,
# 帧行被真终端二次折行 → 帧高失配 → 擦帧欠擦 → 忙时每秒漏在途工具行进滚动区。
# pty 真宽 100 列, 环境变量谎报 130: 帧宽必须问 stdin tty 才能活。
DRIVER_BUSY = r'''
import json, sys, time
sys.path.insert(0, "/data01/tsn/code/tsn_files/zany-agent")
from core import tui

CMD = "timeout 90 sshpass -p 'VM@sinovatio1' ssh root@10.0.0.9 '重启完成，pod 里验证工具层实际解析: kubectl get pods'"


class FakeAgent:
    tools = ["execute"]
    def __init__(self):
        self.usage = {"input": 0, "output": 0, "calls": 0}
    def _system(self): return "sys"
    def restore(self, u): pass
    def interrupt(self, reason=""): pass
    def add_tools(self, tools): return []
    def stream(self, msgs):
        yield ("tool_start", "t1", "execute", {"command": CMD})
        time.sleep(2.6)  # ≥3 次秒跳重绘, 欠擦必漏行
        yield ("tool_result", "t1", "execute", json.dumps({"command": CMD}), "ok")
        yield ("text", "done")
        yield ("usage", 100, 5)
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": "done"}]})


tui.build_agent = lambda *a, **k: FakeAgent()
tui.main()
'''


def run_pty(driver, env_extra=None):
    cols, rows = 100, 30
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    env = dict(os.environ, **(env_extra or {}))
    proc = subprocess.Popen([sys.executable, "-c", driver], stdin=slave, stdout=slave,
                            stderr=slave, cwd=REPO, close_fds=True, env=env)
    os.close(slave)
    screen = pyte.HistoryScreen(cols, rows, history=200)
    stream = pyte.ByteStream(screen)

    def pump(dur=0.3):
        end = time.time() + dur
        while time.time() < end:
            r, _, _ = select.select([master], [], [], 0.05)
            if not r:
                continue
            try:
                data = os.read(master, 65536)
            except OSError:
                return False
            if not data:
                return False
            stream.feed(data)
        return True

    return proc, master, screen, pump


def drift_scenario():
    proc, master, screen, pump = run_pty(DRIVER)

    def top_row():
        for i, line in enumerate(screen.display):
            if line.strip() and set(line.strip()) == {"─"}:
                return i  # 输入框顶边线(转正后无侧边框, 纯 ─ 整行)
        return None

    def input_text():
        for line in screen.display:
            if line.startswith("> "):
                return line[2:].strip()
        return ""

    try:
        assert pump(1.2), "子进程提前退出"
        base = top_row()
        assert base is not None, "没画出输入框"

        # 逐键打字: 框顶行必须钉死(核心断言, 修复前每键上浮 1 行)
        for ch in "nihao":
            os.write(master, ch.encode())
            assert pump(0.3), f"输入 {ch} 后进程退出"
            row = top_row()
            assert row == base, f"输入 {ch} 后框顶从 {base} 漂到 {row}(上浮 bug 复现)"
        assert input_text() == "nihao", f"输入回显不对: {input_text()!r}"

        # 软换行变 2 行 → 框向下长高(顶边锤死); 退格并回 → 顶边仍在基线
        os.write(master, b"\\")
        assert pump(0.3)
        os.write(master, b"\r")
        assert pump(0.3)
        os.write(master, "好".encode())
        assert pump(0.3)
        assert top_row() == base, f"两行编辑器框顶应钉在 {base}, 实际 {top_row()}"
        os.write(master, b"\x7f\x7f")  # 退格删字 + 并回上一行
        assert pump(0.3)
        assert top_row() == base and input_text() == "nihao"

        # 跑一轮对话再打字: 轮次烙定后框也不能漂
        os.write(master, b"\x15hi\r")  # ctrl+u 清残留, 提交
        assert pump(1.0)
        deadline = time.time() + 10
        while time.time() < deadline:
            pump(0.3)
            if "tool call" in "".join(screen.display) or "done" in "".join(screen.display):
                break
        os.write(master, b"z")
        assert pump(0.3)
        after_turn = top_row()
        os.write(master, b"z")
        assert pump(0.3)
        assert top_row() == after_turn, "轮次后打字仍漂移"

        os.write(master, b"\x15exit\r")
        time.sleep(0.5)
        pump(0.5)
        rc = proc.wait(timeout=10)
        assert rc == 0, f"exit 退出码 {rc}"
        print("ok: 框顶行全程钉死")
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)


def _leaked(screen):
    """pyte 版本间 history.top 可能是 dict 或 deque, 取前几行文本做报错样本"""
    top = screen.history.top
    rows = list(top.values()) if hasattr(top, "values") else list(top)
    return [str(v).rstrip()[:60] for v in rows[:4]]


def busy_leak_scenario():
    """忙时(在途 execute + 秒跳重绘)不得有任何帧行滚出屏幕顶部。
    COLUMNS=130 谎报 > pty 真宽 100: 帧宽信了它, 帧行就被 100 列真终端折行。"""
    proc, master, screen, pump = run_pty(DRIVER_BUSY, {"COLUMNS": "130"})
    try:
        assert pump(1.2), "子进程提前退出"
        os.write(master, b"\x15hi\r")
        assert pump(1.0)
        assert pump(3.2), "忙时窗口内进程退出"  # 覆盖 2.6s 的在途工具期
        assert not screen.history.top, \
            f"忙时重绘漏帧行进滚动区({len(screen.history.top)} 行): {_leaked(screen)}"
        deadline = time.time() + 8
        while time.time() < deadline:
            pump(0.3)
            if "done" in "".join(screen.display):
                break
        assert not screen.history.top, \
            f"整轮结束后滚动区仍有残帧({len(screen.history.top)} 行): {_leaked(screen)}"
        print("ok: COLUMNS 谎报下忙时重绘零残帧")
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)


if __name__ == "__main__":
    drift_scenario()
    busy_leak_scenario()
