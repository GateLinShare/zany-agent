"""打断即时性: interrupt() 必须立即废弃在途工具, 不等它跑完。

用假模型喂一条 assistant tool_use, 工具睡 5s, 0.5s 时打断:
- 轮次必须在 ~0.1s 级别结束(不等工具)
- tool_result 记"未完成", 消息序列保持配对可回放
- 同批剩余工具请求不再执行
- execute 的进程组被真正杀死
"""

import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.loop import Agent
from core.subagent import TaskBoard, make_task_tool
from core.tools import Tool, builtin_tools


def Ev(type, **kw):  # SSE 事件: 纯 dict(model 层裸 httpx 后, 协议事件就是 dict)
    return {"type": type, **kw}


class FakeModel:
    """按剧本吐事件的假模型。"""

    def __init__(self, turns):
        self.turns = list(turns)

    def abort(self):
        pass

    def stream(self, system, messages, schemas):
        yield from self.turns.pop(0)


def tool_turn(*calls):
    """一条 assistant 消息含若干 tool_use 块的 SSE 事件剧本。"""
    evs = [Ev("message_start",
              message={"usage": {"input_tokens": 10, "cache_read_input_tokens": 0,
                                 "cache_creation_input_tokens": 0}})]
    for i, call in enumerate(calls):
        tid, name = call[0], call[1]
        evs.append(Ev("content_block_start", index=i,
                      content_block={"type": "tool_use", "id": tid, "name": name}))
        if len(call) > 2:  # (id, name, input_json) 形式: 补参数增量
            evs.append(Ev("content_block_delta", index=i,
                          delta={"type": "input_json_delta", "partial_json": call[2]}))
        evs.append(Ev("content_block_stop", index=i))
    evs.append(Ev("message_delta", usage={"output_tokens": 5}))
    return evs


def slow_tool(runs: list) -> Tool:
    def run(a):
        runs.append(1)
        time.sleep(5)
        return "done"

    return Tool("slow", "睡 5 秒", {"type": "object", "properties": {}}, run)


def run_and_interrupt(agent, delay=0.5):
    msgs = [{"role": "user", "content": "hi"}]
    events = []
    th = threading.Thread(target=lambda: events.extend(agent.stream(msgs)))
    th.start()
    time.sleep(delay)
    t0 = time.monotonic()
    agent.interrupt("测试打断")
    th.join(5)
    return events, msgs, time.monotonic() - t0


def test_interrupt_abandons_inflight_tool():
    runs = []
    agent = Agent(FakeModel([tool_turn(("t1", "slow"))]), "", [slow_tool(runs)],
                  tempfile.mkdtemp())
    events, msgs, elapsed = run_and_interrupt(agent)
    assert not any(e[0] == "turn_limit" for e in events)
    assert elapsed < 2, f"打断等了 {elapsed:.1f}s, 没有立即废弃在途工具"
    assert [e[0] for e in events][-1] == "interrupted"
    assert agent.was_interrupted
    tr = msgs[-1]["content"][0]
    assert tr["type"] == "tool_result" and tr["tool_use_id"] == "t1"
    assert "未完成" in tr["content"]


def test_interrupt_discards_all_calls():
    """并行派发语义: 同批 tool_use 同时启动, 打断时全部在途调用一起废弃。
    (串行时代是"剩余未启动的不再执行"; 并行后已同时启动, 改验全废弃+配对)"""
    runs = []
    agent = Agent(FakeModel([tool_turn(("t1", "slow"), ("t2", "slow"))]), "",
                  [slow_tool(runs)], tempfile.mkdtemp())
    events, msgs, elapsed = run_and_interrupt(agent)
    assert elapsed < 2
    assert len(runs) == 2, "同批工具并行全部启动"
    ids = [c["tool_use_id"] for c in msgs[-1]["content"]]
    assert ids == ["t1", "t2"], "废弃请求也要补 tool_result 保持配对"
    assert all("未完成" in c["content"] for c in msgs[-1]["content"]), "全部在途调用废弃"


def test_execute_killed_on_interrupt():
    if sys.platform == "win32":  # ponytail: pgrep 是 Linux 命令, Windows 上无法验证进程组被杀
        print("skip (pgrep 仅 Linux)")
        return
    tmp = tempfile.mkdtemp()
    agent = Agent(FakeModel([tool_turn(("t1", "execute",
                                        '{"command": "sleep 300", "timeout": 1200}'))]),
                  "", builtin_tools(tmp), tmp)
    msgs = [{"role": "user", "content": "hi"}]
    events = []
    th = threading.Thread(target=lambda: events.extend(agent.stream(msgs)))
    th.start()
    time.sleep(0.8)
    assert subprocess.run(["pgrep", "-f", "sleep 300"], capture_output=True).returncode == 0, \
        "前置失败: sleep 300 没跑起来, 测试无效"
    t0 = time.monotonic()
    agent.interrupt("测试打断")
    th.join(5)
    elapsed = time.monotonic() - t0
    assert not th.is_alive()
    assert elapsed < 2, f"打断等了 {elapsed:.1f}s, execute 没被杀"
    assert [e[0] for e in events][-1] == "interrupted"
    time.sleep(0.3)  # 给 worker 线程收尸留点时间
    r = subprocess.run(["pgrep", "-f", "sleep 300"], capture_output=True, text=True)
    assert r.returncode != 0, f"execute 进程组未被杀死: {r.stdout!r}"


def test_interrupt_reaches_subagent():
    """task 子代理与主代理共享打断标志: 主对话 interrupt 后子代理轮首检查点立即生效,
    不会把子任务整个跑完(子代理 owns_interrupt=False, 不清共享标志)。"""
    from core.subagent import make_task_tool
    shared: dict = {}
    board = TaskBoard()
    tt = make_task_tool(FakeModel([]), "", tempfile.mkdtemp(), [], shared_interrupt=shared, board=board)
    shared["reason"] = "主对话已打断"
    out = tt.run({"prompt": "hi"})
    assert "已派工" in out, f"异步派工应立即返回, 实际: {out!r}"
    t0 = time.monotonic()
    while time.monotonic() - t0 < 5 and board.uncollected() == []:
        time.sleep(0.05)
    done = board.uncollected()
    assert done and done[0]["status"] == "interrupted", done
    assert done[0]["result"] == "hi", done[0]["result"]


def test_normal_turn_unaffected():
    turn = [Ev("message_start",
               message={"usage": {"input_tokens": 10, "cache_read_input_tokens": 0,
                                  "cache_creation_input_tokens": 0}}),
            Ev("content_block_start", index=0, content_block={"type": "text"}),
            Ev("content_block_delta", index=0, delta={"type": "text_delta", "text": "ok"}),
            Ev("content_block_stop", index=0),
            Ev("message_delta", usage={"output_tokens": 2})]
    agent = Agent(FakeModel([turn]), "", [], tempfile.mkdtemp())
    msgs = [{"role": "user", "content": "hi"}]
    events = list(agent.stream(msgs))
    assert ("text", "ok") in events
    assert msgs[-1]["content"][0]["text"] == "ok"
    assert not agent.was_interrupted


# ---- 真 httpx + 假 SSE 服务器: abort 必须能砸醒阻塞中的 recv ----
# 关键坑: 另一线程阻塞在 socket recv 时, response.close()/client.close()
# 都唤不醒(fd 引用还在), 只有对底层 socket shutdown 才能立即断。

import httpx
import os
import socket as _socket

from core.model import ChatModel


class _StalledServer:
    """假 SSE 服务器: ttfb 模式收了请求拖着不给响应头; mid 模式发完一帧后装死。"""

    def __init__(self, mode):
        self.mode = mode
        self.srv = _socket.socket()
        self.srv.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(2)
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.srv.getsockname()[1]}"

    def _accept(self):
        while True:
            c, _ = self.srv.accept()
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, conn):
        conn.recv(4096)
        if self.mode == "mid":
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
            conn.sendall(b'data: {"type":"message_start","message":{"usage":{}}}\n\n')
            conn.sendall(b'data: {"type":"content_block_start","index":0,'
                         b'"content_block":{"type":"text"}}\n\n')
            conn.sendall('data: {"type":"content_block_delta","index":0,'
                         '"delta":{"type":"text_delta","text":"部分"}}\n\n'.encode())
        time.sleep(60)  # 装死: shutdown 必须砸醒阻塞中的 recv
        conn.close()


def _stall_case(mode):
    os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")
    srv = _StalledServer(mode)
    client = httpx.Client(base_url=srv.url,
                          timeout=httpx.Timeout(600.0, connect=10.0))
    model = ChatModel("test-model", client=client)
    agent = Agent(model, "", [], tempfile.mkdtemp())
    msgs = [{"role": "user", "content": "hi"}]
    events = []
    th = threading.Thread(target=lambda: events.extend(agent.stream(msgs)))
    th.start()
    time.sleep(1.5)  # 等消费线程卡进 TTFB 或流中
    t0 = time.monotonic()
    agent.interrupt("测试打断")
    th.join(5)
    elapsed = time.monotonic() - t0
    assert not th.is_alive(), f"[{mode}] 打断后 run 线程仍阻塞"
    assert elapsed < 3, f"[{mode}] 打断等了 {elapsed:.1f}s, shutdown 没砸醒"
    assert events and events[-1][0] == "interrupted", f"[{mode}] 未落打断收尾: {events[-1:]}"
    assert agent.was_interrupted
    return events, msgs


def test_abort_wakes_stalled_midstream():
    """流中装死(收不到 SSE 事件, 流中检查点永远不触发): abort 必须立即断流,
    已收到的 partial text 保留, 消息序列合法可回放。"""
    events, msgs = _stall_case("mid")
    assert ("text", "部分") in events
    assert msgs[-1]["role"] == "assistant"
    assert msgs[-1]["content"][0]["text"] == "部分"


def test_abort_wakes_ttfb_stall():
    """等响应头阶段装死(GLM 长上下文首包 40s+ 的场景): 响应对象还没建出来,
    旧实现 abort 是空操作 —— 必须从连接池摸 socket 砸醒。"""
    _stall_case("ttfb")


if __name__ == "__main__":
    for fn in (test_interrupt_abandons_inflight_tool, test_interrupt_discards_all_calls,
               test_execute_killed_on_interrupt, test_interrupt_reaches_subagent,
               test_normal_turn_unaffected,
               test_abort_wakes_stalled_midstream, test_abort_wakes_ttfb_stall):
        fn()
        print(f"{fn.__name__} ok")
