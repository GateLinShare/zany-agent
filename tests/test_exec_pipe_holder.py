"""execute 超时收尾回归: 输出管道被常驻孙进程(cmd start /b 拉起)捏住时,
超时后应在 ~timeout+5s 返回并带 stuck 标记, 而不是陪葬挂到孙进程退出。

背景: 2026-11-30 重启脚本超时后第二次无界 communicate() 被持管道进程拖住 540s,
直到用户按 ctrl+c。旧代码跑本测试会卡 ~25s 才返回。
跑法: python tests/test_exec_pipe_holder.py (或 pytest, 非 Windows 自动跳过)
"""
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.tools import _Ledger, _execute_tool  # noqa: E402


def _run():
    tool = _execute_tool(ROOT, _Ledger())
    t0 = time.time()
    out = tool.run({
        "command": f'start /b "" {sys.executable} -c "import time; time.sleep(25)" & echo started',
        "timeout": 3,
    })
    dur = time.time() - t0
    assert "命令超时(>3s)" in out, out
    assert "输出管道未收回" in out, out
    assert dur < 15, f"第二次 communicate 又变无界了? 挂了 {dur:.1f}s"
    print(f"OK: {dur:.1f}s 返回, 带 stuck 标记")


@pytest.mark.skipif(os.name != "nt", reason='cmd start /b 仅 Windows 有意义')
def test_pipe_holder_windows():
    _run()


if __name__ == "__main__":
    if os.name != "nt":
        print("skip: cmd start /b 仅 Windows 有意义")
    else:
        _run()
