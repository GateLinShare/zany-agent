"""shed 层 + 压缩触发点测试。

水位语义(summarize 默认): shed = 窗口×0.7, 压缩 = 窗口×0.8。
shed 层 = 免费清老工具输出(保最近 3 个工具回合=6 条), 压缩 = 摘要 LLM 改写。
FakeModel 只会吐文本(不产生工具调用) → 无循环风险, messages 改写可直接断言。
"""
import sys
import unittest

from core.loop import Agent
from core.summarize import SUMMARY_TAG


class FakeModel:
    def stream(self, messages, system="", tools=None, on_delta=None):
        yield {"type": "text", "text": "ok", "usage": {"input": 10, "output": 5, "calls": 1, "last_in": 10}}

    def complete(self, system, prompt, **kw):
        return "摘要内容"


def _agent(window, session_path=None):
    a = Agent(FakeModel(), "sys", [], workdir="/tmp")
    a.session_path = session_path
    a._ctx_window = window
    return a


def _pair(i, out):
    """一对 [assistant tool_use][user tool_result], 结果体 = out。"""
    return [{"role": "assistant", "content": [{"type": "tool_use", "id": f"t{i}", "name": "read_file", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": out}]}]


def _results(messages):
    return [(idx, m) for idx, m in enumerate(messages)
            if isinstance(m.get("content"), list)
            and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in m["content"])]


def _is_stub(m):
    b = m["content"][0]
    return "已因上下文压缩丢弃" in str(b.get("content", ""))


class TestShed(unittest.TestCase):
    def test_shed_clears_old_keeps_three_turns(self):
        """超 shed 水位: 清最近 3 回合之前的老输出; 免瘦身后不触发摘要压缩。"""
        msgs = [{"role": "user", "content": "go"}]
        for i in range(8):
            msgs.extend(_pair(i, ("B" * 70000) if i < 5 else "small"))
        a = _agent(30000)  # shed=21000, 压缩=24000; 5 个大输出 est ≈ 116k
        events = a._compact_step(msgs)
        self.assertEqual([e[0] for e in events], ["shed"])
        rs = _results(msgs)
        self.assertEqual(len(rs), 8)
        # 最新 3 回合(pair 5,6,7)原文不动
        for idx, _ in rs[-3:]:
            self.assertEqual(msgs[idx]["content"][0]["content"], "small")
        # pair 0..4 已换占位符, 原文进 archive
        self.assertTrue(all(_is_stub(m) for _, m in rs[:5]))
        self.assertEqual(len(a.archive), 5)
        self.assertEqual(events[0][1], 5)
        self.assertLess(events[0][2], 21000)  # shed 后 est 大幅回落

    def test_shed_noop_below_trigger(self):
        """低于 shed 水位: 什么都不做。"""
        msgs = [{"role": "user", "content": "hi"}]
        a = _agent(200)
        self.assertEqual(a._compact_step(msgs), [])
        self.assertEqual(a.archive, [])

    def test_shed_silent_when_nothing_to_clear(self):
        """超 shed 水位但没有可清的工具输出: shed 静默, 纯文本暴涨直达压缩。"""
        msgs = [{"role": "user", "content": "E" * 2000}] * 30  # 无工具输出, est ~20k
        a = _agent(200)  # 全水位都很低
        kinds = [e[0] for e in a._compact_step(msgs)]
        self.assertNotIn("shed", kinds)
        self.assertEqual(kinds, ["compact"])

    def test_shed_no_rearchive_stubs(self):
        """已是占位符的老输出不重复归档/改写(shed 每轮都可能跑)。"""
        msgs = [{"role": "user", "content": "go"}]
        for i in range(8):
            msgs.extend(_pair(i, "B" * 70000))
        a = _agent(30000)
        a._compact_step(msgs)
        self.assertEqual(len(a.archive), 5)
        a._compact_step(msgs)  # 再跑一轮: 无新可清
        self.assertEqual(len(a.archive), 5)
        self.assertEqual([e[0] for e in a._compact_step(msgs)], [])


class TestCompactWithShed(unittest.TestCase):
    def _history_with_fresh_spike(self):
        """老输出普通, 暴涨落在最新一条(不可 shed) —— 压缩必须靠 est 兜住。
        12 对普通 + 1 对暴涨 = 27 条 > keep(20), 保证压缩切点存在。"""
        msgs = [{"role": "user", "content": "go"}]
        for i in range(12):
            msgs.extend(_pair(i, "small"))
        msgs.extend(_pair(99, "C" * 80000))
        return msgs

    def test_est_catches_single_turn_spike(self):
        """真实 tokens 低 + est 高: shed 后 est 仍超压缩水位 → 触发摘要压缩。"""
        a = _agent(200)
        a._last_prompt_tokens = 10
        msgs = self._history_with_fresh_spike()
        kinds = [e[0] for e in a._compact_step(msgs)]
        self.assertIn("compact", kinds)  # est(≈26k) 撑起判定, 不白吃超限报错
        self.assertIn("shed", kinds)     # 老 small 结果顺带清掉
        self.assertTrue(msgs[0]["content"].startswith(SUMMARY_TAG))

    def test_tail_keeps_three_turns_after_compaction(self):
        """压缩改写后保尾区瘦身同样保最近 3 回合。"""
        a = _agent(200)
        a._last_prompt_tokens = 10
        msgs = self._history_with_fresh_spike()
        a._compact_step(msgs)
        rs = _results(msgs)
        self.assertTrue(rs)  # 保尾区还有工具结果
        kept = [m for _, m in rs if not _is_stub(m)]
        stubs = [m for _, m in rs if _is_stub(m)]
        self.assertEqual(len(kept), 3)   # 保尾区尾端恰好最近 3 个工具回合(u10,u11,u99)
        self.assertTrue(len(stubs) >= 1)
        self.assertEqual(kept[-1]["content"][0]["content"], "C" * 80000)  # 最新现场没动

    def test_summary_points_to_transcript(self):
        a = _agent(200, session_path="/tmp/s.json")
        a._last_prompt_tokens = 10
        msgs = self._history_with_fresh_spike()
        a._compact_step(msgs)
        self.assertIn("archive 键", msgs[0]["content"])
        self.assertIn("/tmp/s.json", msgs[0]["content"])

    def test_no_path_no_note(self):
        a = _agent(200)
        a._last_prompt_tokens = 10
        msgs = self._history_with_fresh_spike()
        a._compact_step(msgs)
        self.assertNotIn("archive 键", msgs[0]["content"])

    def test_no_duplicate_archive_entries(self):
        """shed 与压缩瘦身先后处理同一批消息, 原文只能归档一次。"""
        a = _agent(200)
        a._last_prompt_tokens = 10
        msgs = self._history_with_fresh_spike()
        a._compact_step(msgs)
        keys = [str(m) for m in a.archive]
        self.assertEqual(len(keys), len(set(keys)))

    def test_below_trigger_no_compaction(self):
        a = _agent(200)
        self.assertEqual(a._compact_step([{"role": "user", "content": "hi"}]), [])


if __name__ == "__main__":
    unittest.main()
