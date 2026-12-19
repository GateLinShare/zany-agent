"""摘要追加文件清单: tool_use 提取 read/modified + 跨压缩接续(pi 语义)。

- 首次压缩: stale 内 read_file/write_file/edit_file → 摘要尾部 _FILE_SECTION 节
- 迭代更新: 上次摘要的清单解析合并(read 排除 modified)
- 摘要模型只写正文, 文件节由机器追加, 精确路径零流失
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.summarize import SUMMARY_TAG, _extract_file_ops, _parse_files, maybe_summarize


class FakeModel:
    def __init__(self):
        self.prompts = []

    def complete(self, system, prompt):
        self.prompts.append(prompt)
        return "## Goal\n测试"


def test_slim_transcript_when_huge():
    """stale 本身逼近窗口时(海量累积/超长 text), 摘要调用输入整体截断瘦身
    (工具结果只留占位行), 保证摘要调用自身也塞得进同一窗口。"""
    long_body = "E" * 100000
    text, _, model = _compact([
        {"role": "user", "content": "go " + long_body},
        {"role": "assistant", "content": [_tool_use("execute", "run.sh", 9)]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t9", "content": long_body}]},
        {"role": "user", "content": "继续"},
    ])
    prompt = model.prompts[0]
    assert "(工具结果, " in prompt and "正文已丢弃" in prompt
    assert "…(省略" in prompt and len(prompt) < 5000  # 超长 text 与结果正文都断了


def test_drop_intermediate_tool_outputs():
    """保尾区/强压共用的工具输出瘦身: 中间工具输出换占位符(留头 200),
    原文深拷贝进 archive, 最后一条消息(模型未消费的最新现场)不动。"""
    from core.summarize import drop_intermediate_tool_outputs
    big = "B" * 5000
    msgs = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [_tool_use("read_file", "a.py", 1)]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": big}]},
        {"role": "assistant", "content": [_tool_use("execute", "run.sh", 2)]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "最新结果"}]},
    ]
    archive = []
    assert drop_intermediate_tool_outputs(msgs, archive) == 1
    tr1 = msgs[2]["content"][0]["content"]
    assert "已因上下文压缩丢弃" in tr1 and big not in tr1 and len(tr1) < 400
    assert msgs[4]["content"][0]["content"] == "最新结果"  # 最后一条不动
    assert archive[0]["content"][0]["content"] == big      # 原文归档
    assert archive[0] is not msgs[2]                        # 深拷贝, 改写不串


def _tool_use(name, path, i):
    return {"type": "tool_use", "id": f"t{i}", "name": name, "input": {"path": path}}


def _compact(msgs, model=None):
    model = model or FakeModel()
    ok, _, _, _, stale = maybe_summarize(model, msgs, prompt_tokens=10**9, trigger_tokens=1, keep=1)
    assert ok
    return msgs[0]["content"], stale, model


def test_extract_and_format():
    read, mod = _extract_file_ops([
        {"role": "assistant", "content": [_tool_use("read_file", "a.py", 1)]},
        {"role": "assistant", "content": [_tool_use("write_file", "b.py", 2),
                                          _tool_use("read_file", "b.py", 3)]},
    ])
    assert read == {"a.py"} and mod == {"b.py"}  # read 排除被改的
    assert _parse_files("## Goal\n无标记节") == (set(), set())


def test_fresh_append():
    text, stale, _ = _compact([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [_tool_use("read_file", "a.py", 1)]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]},
        {"role": "assistant", "content": [_tool_use("edit_file", "b.py", 2)]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "y"}]},
        {"role": "user", "content": "继续"},
    ])
    assert text.startswith(SUMMARY_TAG)
    # stale 交出: 被摘要替换的原消息原样交出(归档原料), messages 只剩摘要+保留区
    assert [m["content"] for m in stale][:1] == ["go"]
    assert len(stale) == 5
    sec = text[text.rfind("## Read/Modified Files"):]
    assert "Read:\n- a.py" in sec and "Modified:\n- b.py" in sec


def test_update_carry():
    prev = (f"{SUMMARY_TAG}\n\n## Goal\n旧\n\n"
            "## Read/Modified Files (system attached)\nRead:\n- a.py\nModified:\n- b.py\n")
    text, stale, _ = _compact([
        {"role": "user", "content": prev},
        {"role": "assistant", "content": [_tool_use("edit_file", "c.py", 4)]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t4", "content": "z"}]},
        {"role": "user", "content": "继续"},
    ])
    sec = text[text.rfind("## Read/Modified Files"):]
    assert "Read:\n- a.py\n" in sec
    mod_part = sec.split("Modified:")[1]
    assert "- b.py" in mod_part and "- c.py" in mod_part
    assert "- b.py" not in sec.split("Modified:")[0]  # read 节不含已改文件


def test_no_files():
    text, _, _ = _compact([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
        {"role": "user", "content": "继续"},
    ])
    assert "## Read/Modified Files" not in text


def test_result_truncation_keeps_tail():
    """B2: tool_result 超长时保头+保尾 —— 报错原文(头)与结论(尾)都穿过摘要。"""
    long_body = "E1头部的报错原文" + "x" * 2000 + "尾部结论T"
    text, _, model = _compact([
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [_tool_use("execute", "run.sh", 9)]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t9", "content": long_body}]},
        {"role": "user", "content": "继续"},
    ])
    prompt = model.prompts[0]
    assert "E1头部的报错原文" in prompt and "尾部结论T" in prompt  # 头尾都在
    assert "…(省略" in prompt and len(prompt) < len(long_body)  # 中段被省


def _long_turn(start: str, n_pairs: int) -> list[dict]:
    """单个长回合: user 发话 + n 对 (assistant tool_use, user tool_result)。"""
    msgs = [{"role": "user", "content": start}]
    for i in range(n_pairs):
        msgs.append({"role": "assistant", "content": [_tool_use("execute", f"s{i}.sh", i)]})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"out{i}"}]})
    return msgs


def test_split_turn_adds_progress_section():
    """B3: 切点落在回合中间(保留区首条是 assistant)→ 本回合前段单独小摘要拼入。"""
    text, _, model = _compact([
        {"role": "user", "content": "早"},
        {"role": "assistant", "content": [_tool_use("execute", "s0.sh", 0)]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t0", "content": "ok"}]},
        *_long_turn("把 5 个文件改完", 12),
        {"role": "assistant", "content": "收到, 继续"},
    ])
    assert len(model.prompts) == 2                       # 主摘要 + 回合前段各一次
    assert "把 5 个文件改完" in model.prompts[1]           # 前段喂的是本回合原文
    assert "当前回合进度" in text                        # 拼接节在最终摘要里


def test_split_turn_skipped():
    # 切点正好在回合起点(保留区首条是 user 文本) → 不分裂
    text, _, model = _compact(_long_turn("干活", 12) + [{"role": "user", "content": "继续"}])
    assert len(model.prompts) == 1 and "当前回合进度" not in text
    # 整个 stale 就是一个回合(回合起点在索引 0) → 跳过, 主摘要已覆盖
    text, _, model = _compact(_long_turn("干活", 12) + [{"role": "assistant", "content": "好"}])
    assert len(model.prompts) == 1 and "当前回合进度" not in text


if __name__ == "__main__":
    test_extract_and_format()
    test_fresh_append()
    test_update_carry()
    test_no_files()
    test_result_truncation_keeps_tail()
    test_slim_transcript_when_huge()
    test_drop_intermediate_tool_outputs()
    test_split_turn_adds_progress_section()
    test_split_turn_skipped()
    print("ok")
