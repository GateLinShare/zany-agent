"""worklog 插件自检: python3 tests/test_worklog.py

覆盖: attach 挂监听+游标基线 / listener 只入队不干活 / 增量游标推进 /
失败不推进游标 / 队列满丢弃 / 提示词现读注入 / full 模式 / 后台线程真跑通。
"""

import os
import queue
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import core.plugins.worklog as W


class FakeAgent:
    def __init__(self, archive=None):
        self.archive = list(archive or [])
        self.listeners = []
        self.tools = {}
        self.workdir = "/tmp"
        self.plugin_state = {}  # loop.Agent.plugin_state 同款槽位
        self.model = object()  # 非 ChatModel, _run_subagent 在测试里被 monkeypatch


def _msg(role, text):
    return {"role": role, "content": text}


def _reset(tmp):
    global _TMP
    _TMP = str(tmp)  # 当前隔离目录(direct-run 由 main 的 _reset 设置; pytest 由 fixture)
    W._agent = None
    W._processed = 0
    W._compactions = 0
    W._q = queue.Queue(maxsize=W.MAX_QUEUE)
    W._worklog_dir = lambda: Path(tmp) / "worklog"


_TMP = ""

try:
    import pytest
except ImportError:  # 直跑(python3 tests/test_worklog.py)无 pytest
    pytest = None

if pytest is not None:
    @pytest.fixture(autouse=True)
    def _isolate(tmp_path):
        """pytest 跑法下逐用例隔离(直跑由 main() 手工做同样的事)"""
        os.environ["ZANY_WORKLOG_PROMPT"] = str(tmp_path / "p.md")
        (tmp_path / "p.md").write_text("PROMPT-XYZ", encoding="utf-8")
        _reset(tmp_path)
        yield
        os.environ.pop("ZANY_WORKLOG_PROMPT", None)


def _capture_into(captured):
    W._run_subagent = lambda a, s, u: captured.update(system=s, user=u)


def test_attach_and_event():
    agent = FakeAgent(archive=[_msg("user", "旧")])
    W.attach(agent)
    assert agent.listeners == [W._on_event]
    assert W._processed == 1, "attach 基线 = 当前 archive 长度, 历史视为已留痕"

    def _must_not_run(*a):
        raise AssertionError("listener 不该干活")
    W._run_subagent = _must_not_run
    W._on_event(("usage", 1, 2))  # 非 compact 事件忽略
    assert W._q.empty()
    W._on_event(("compact", 100, 30))
    assert W._q.qsize() == 1 and W._compactions == 1


def test_attach_idempotent_resume_rebaseline():
    """tui resume 在 build_agent 后才接回 archive, 重跑 attach 重建基线; 监听不重复挂。"""
    agent = FakeAgent()
    W.attach(agent)
    agent.archive = [_msg("user", "历史1"), _msg("user", "历史2")]  # 模拟 tui resume 接回
    W.attach(agent)  # tui 的 attach_plugins 重跑
    assert agent.listeners == [W._on_event], "重 attach 不重复挂监听"
    assert W._processed == 2, "基线 = 接回后的 archive 长度, 历史不重复留痕"
    captured = {}
    _capture_into(captured)
    W._on_event(("compact", 1000, 100))
    assert W._run_job(W._q.get_nowait())
    assert captured == {}, "接回的历史不进增量"


def test_cursor_persisted_in_plugin_state():
    """游标随 plugin_state 落盘/捡回: 重启后 attach 捡回上次游标, 不从头总结。"""
    agent = FakeAgent()
    W.attach(agent)
    agent.archive.extend([_msg("user", "a"), _msg("user", "b")])
    captured = {}
    _capture_into(captured)
    W._on_event(("compact", 500, 50))
    assert W._run_job(W._q.get_nowait())
    assert agent.plugin_state["worklog"]["processed"] == 2, "成功后游标同步进 agent"

    # 模拟重启: 新模块态 + 会话文件捡回 plugin_state/archive
    agent2 = FakeAgent(archive=[_msg("user", "a"), _msg("user", "b"), _msg("user", "c")])
    agent2.plugin_state = {"worklog": {"processed": 2}}
    W.attach(agent2)
    assert W._processed == 2, "基线捡回落盘游标, 前两条不重蒸"
    captured = {}
    _capture_into(captured)
    agent2.archive.append(_msg("user", "d"))
    W._on_event(("compact", 100, 10))
    assert W._run_job(W._q.get_nowait())
    assert "c" in captured["user"] and "d" in captured["user"], "增量只含游标之后的新归档"
    assert "a" not in captured["user"] and "b" not in captured["user"]

    agent3 = FakeAgent(archive=[_msg("user", "x")])
    agent3.plugin_state = {"worklog": {"processed": 99}}  # 异常保护: 游标超长时夹住
    W.attach(agent3)
    assert W._processed == 1, "saved 游标 > archive 长度时夹到 len(archive)"


def test_delta_job_advances_cursor():
    agent = FakeAgent(archive=[_msg("user", "旧"), _msg("user", "新1"), _msg("user", "新2")])
    W.attach(agent)
    W._processed = 1  # 模拟旧消息已留痕
    captured = {}
    _capture_into(captured)

    W._on_event(("compact", 100, 30))
    assert W._run_job(W._q.get_nowait())
    assert "新1" in captured["user"] and "新2" in captured["user"]
    assert "旧" not in captured["user"], "增量只含未留痕段"
    assert "第 1 次上下文压缩" in captured["user"] and "100 → 30" in captured["user"]
    assert W._processed == 3


def test_failure_keeps_cursor():
    agent = FakeAgent()
    W.attach(agent)
    agent.archive.extend([_msg("user", "a"), _msg("user", "b")])  # 压缩后新归档(未留痕)

    def boom(a, s, u):
        raise RuntimeError("模型炸了")
    W._run_subagent = boom
    try:
        W._run_job({"mode": "delta"})
        raise AssertionError("应向上抛(由 worker 捕获落日志)")
    except RuntimeError:
        pass
    assert W._processed == 0, "失败不推进游标, 下次触发自动补"


def test_queue_full_drop():
    W._q = queue.Queue(maxsize=1)
    W._on_event(("compact", 1, 1))
    W._on_event(("compact", 2, 2))  # 满, 丢弃并落日志
    assert W._q.qsize() == 1
    log = W._worklog_dir() / "errors.log"
    assert log.exists() and "队列满" in log.read_text(encoding="utf-8")
    log.unlink()


def test_prompt_injection():
    agent = FakeAgent()
    W.attach(agent)
    agent.archive.append(_msg("user", "内容"))
    captured = {}
    _capture_into(captured)
    W._run_job({"mode": "delta"})
    assert captured["system"] == "PROMPT-XYZ", "提示词文件内容注入为 system prompt"


def test_full_mode():
    agent = FakeAgent(archive=[_msg("user", "全部1"), _msg("user", "全部2")])
    W.attach(agent)
    W._processed = 2  # 全部已留痕
    captured = {}
    _capture_into(captured)
    assert W._run_job({"mode": "full"})
    assert "全部1" in captured["user"] and "全部2" in captured["user"]
    assert "全量重蒸馏" in captured["user"]


def test_background_thread():
    """register 起的 worker 真跑通: 工具提交 → 后台执行 → 游标推进。"""
    agent = FakeAgent()
    W.attach(agent)
    agent.archive.append(_msg("user", "后台素材"))
    done = threading.Event()
    W._run_subagent = lambda a, s, u: done.set()
    tool = W.register(_TMP)[0]
    assert tool.name == "worklog"
    ack = tool.run({})
    assert "已提交后台生成" in ack
    assert done.wait(5), "后台 worker 应消费任务并调子代理"
    assert W._processed == 1


def main():
    with tempfile.TemporaryDirectory() as d:
        import os
        os.environ["ZANY_WORKLOG_PROMPT"] = str(Path(d) / "p.md")
        (Path(d) / "p.md").write_text("PROMPT-XYZ", encoding="utf-8")
        try:
            _reset(d)
            test_attach_and_event()
            _reset(d)
            test_attach_idempotent_resume_rebaseline()
            _reset(d)
            test_cursor_persisted_in_plugin_state()
            _reset(d)
            test_delta_job_advances_cursor()
            _reset(d)
            test_failure_keeps_cursor()
            _reset(d)
            test_queue_full_drop()
            _reset(d)
            test_prompt_injection()
            _reset(d)
            test_full_mode()
            _reset(d)
            test_background_thread()
        finally:
            os.environ.pop("ZANY_WORKLOG_PROMPT", None)
    print("ok")


if __name__ == "__main__":
    main()
