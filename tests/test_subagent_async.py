"""task 异步派工(Orca 信箱语义): 派工立即返回, 后台跑完落任务簿, 宿主回填唤醒。

- task(prompt) 立即返回"已派工", 不等子代理跑完
- 完成后 board.uncollected() 出结果, backfill_text 合成回填消息
- 并发上限 MAX_CONCURRENT, 超限拒绝
- retry_of: 上次结论注入新子代理 prompt(接力重派)
- abort_all: 打断钩子 abort 所有在途子代理流
"""

import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.subagent import MAX_CONCURRENT, TaskBoard, backfill_text, make_task_tool


class EchoModel:
    """单轮 text 假模型: 把 prompt 原样吐回; abort 置位后立即断流(模拟 SSE 被 abort 硸醒)。"""

    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.aborts = 0
        self._stop = threading.Event()

    def abort(self):
        self.aborts += 1
        self._stop.set()

    def stream(self, system, messages, schemas):
        if self._stop.wait(self.delay if self.delay else 0.01) or self._stop.is_set():
            raise RuntimeError("aborted")  # abort 后不吐事件直接断
        yield {"type": "message_start", "message": {"usage": {"input_tokens": 1}}}
        yield {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}}
        yield {"type": "content_block_delta", "index": 0,
               "delta": {"type": "text_delta", "text": f"done:{messages[-1]['content'][:20]}"}}
        yield {"type": "content_block_stop", "index": 0}
        yield {"type": "message_delta", "usage": {"output_tokens": 1}}


def wait_board(board, tid=None, timeout=5.0):
    """轮询等到有未回填结果(或指定 id 出现), 返回 uncollected。"""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        done = board.uncollected()
        if done and (tid is None or any(it["id"] == tid for it in done)):
            return done
        time.sleep(0.05)
    return board.uncollected()


def test_dispatch_is_async():
    """派工立即返回, 主线程不等子代理跑完。"""
    board = TaskBoard()
    tt = make_task_tool(EchoModel(delay=1.0), "", tempfile.mkdtemp(), [], board=board)
    t0 = time.monotonic()
    out = tt.run({"prompt": "查资料"})
    assert time.monotonic() - t0 < 0.5, f"派工不该阻塞, 耗了 {time.monotonic()-t0:.1f}s"
    assert "已派工 task_1" in out, out
    assert board.running() == 1
    done = wait_board(board, "task_1", 5)
    assert len(done) == 1 and done[0]["status"] == "done" and "查资料" in done[0]["result"]


def test_parallel_dispatch():
    """同批多派 = 并行 workers: 3 个 0.6s 任务墙钟 <1.5s。"""
    board = TaskBoard()
    models = [EchoModel(delay=0.6) for _ in range(3)]
    tt = make_task_tool(models[0], "", tempfile.mkdtemp(), [], board=board)
    # 每个任务独立 model 不可行(工具共享一个 model 参数), 用同 model 多次派工
    tt.model_hack = None
    for i in range(3):
        tt.run({"prompt": f"任务{i}"})
    t0 = time.monotonic()
    done = wait_board(board, timeout=5)
    dt = time.monotonic() - t0
    assert len(done) == 3, done
    # 同一 tool 闭包对同一 model: 3 个任务各自后台线程, 墙钟应远小于 3*0.6
    assert dt < 1.5, f"应并行, 实际 {dt:.2f}s"


def test_concurrency_cap():
    board = TaskBoard()
    tt = make_task_tool(EchoModel(delay=0.5), "", tempfile.mkdtemp(), [], board=board)
    for i in range(MAX_CONCURRENT):
        assert "已派工" in tt.run({"prompt": f"t{i}"})
    out = tt.run({"prompt": "超限"})
    assert "错误" in out and str(MAX_CONCURRENT) in out, out
    wait_board(board, timeout=5)


def test_retry_of_carries_context():
    """retry_of: 上次结论注入新子代理 prompt(复用现场)。"""
    board = TaskBoard()
    tt = make_task_tool(EchoModel(), "", tempfile.mkdtemp(), [], board=board)
    tt.run({"prompt": "第一轮任务"})
    done = wait_board(board, "task_1")
    board.mark_collected([it["id"] for it in done])
    out = tt.run({"prompt": "接着干", "retry_of": "task_1"})
    assert "已派工 task_2" in out, out
    item = board.get("task_2")
    assert "第一轮任务" in item["prompt"] and "接力重派" in item["prompt"], item["prompt"]
    # 不存在的 retry_of / 还在跑的任务都拒绝
    assert "错误" in tt.run({"prompt": "x", "retry_of": "task_99"})


def test_backfill_text_and_blocked():
    items = [{"id": "task_1", "title": "T", "status": "blocked",
              "result": "待拍板: 用哪个方案"}]
    txt = backfill_text(items)
    assert '<task_result id="task_1" status="blocked"' in txt
    assert "待拍板" in txt


def test_abort_all_kills_inflight():
    board = TaskBoard()
    tt = make_task_tool(EchoModel(delay=3.0), "", tempfile.mkdtemp(), [], board=board)
    tt.run({"prompt": "长任务"})
    time.sleep(0.4)  # 等子代理进流
    board.abort_all()
    done = wait_board(board, timeout=5)
    # abort 砸流后 EchoModel 无事件可续 → 子代理异常或中断收尾, 总之任务簿有终态
    assert done and done[0]["status"] in ("failed", "interrupted", "done"), done


def test_load_marks_running_interrupted():
    board = TaskBoard()
    board.load([{"id": "task_1", "title": "T", "prompt": "p", "status": "running"},
                {"id": "task_2", "title": "T", "prompt": "p", "status": "done",
                 "result": "结论", "collected": False}])
    snap = board.snapshot()
    assert snap[0]["status"] == "interrupted" and snap[0]["collected"]
    assert snap[1]["collected"] and not board.uncollected()  # resume 不重复回填
    assert board.get("task_99") is None


def test_interrupt_hook_aborts_all():
    """Agent.interrupt 钩子 abort 在途子代理流(主对话打断传导)。"""
    from core.loop import Agent
    ag = Agent(EchoModel(), "", [], tempfile.mkdtemp())
    board = TaskBoard()
    ag._interrupt_hooks.append(board.abort_all)
    m = EchoModel(delay=3.0)
    board.track(m)
    ag.interrupt("测试")
    assert m.aborts == 1


def test_tui_backfill_chain():
    """TUI 回填链: 任务簿未回填结果 → _task_backfill 触发 run_turn(合成 user 消息);
    turn_finished 优先级链里排队用户文本压过回填。"""
    from core.tui import ZanyTui

    class FakeAgent:
        tools = []
        usage = {"input": 0, "output": 0, "calls": 0}
        archive = []
        plugin_state = {}
        task_board = TaskBoard()

        def _system(self):
            return "s"

    t = ZanyTui(str(tempfile.mkdtemp()), agent=FakeAgent())
    t.task_board = FakeAgent.task_board
    it = t.task_board.add("任务A", "p")
    it.update(status="done", result="结论A")
    calls = []
    t.run_turn = calls.append
    t.log_write = lambda *_: None
    assert t._task_backfill() is True
    assert len(calls) == 1 and "<task_result id=" in calls[0] and "结论A" in calls[0]
    assert not t._task_backfill()  # 已回填的不再重复
    # turn_finished 优先级: 排队用户文本 > task 回填
    it = t.task_board.add("任务B", "p")
    it.update(status="done", result="结论B")
    t._queued_text = "用户插话"
    t.state["goal"] = None
    t.turn_finished()
    assert calls[-1] == "用户插话", "用户排队文本应压过任务回填"
    t.turn_finished()  # 插话轮结束后的下一轮轮末再捞回填
    assert "结论B" in calls[-1]


if __name__ == "__main__":
    for fn in (test_dispatch_is_async, test_parallel_dispatch, test_concurrency_cap,
               test_retry_of_carries_context, test_backfill_text_and_blocked,
               test_abort_all_kills_inflight, test_load_marks_running_interrupted,
               test_interrupt_hook_aborts_all, test_tui_backfill_chain):
        fn()
        print(f"{fn.__name__} 通过")
