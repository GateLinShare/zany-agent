"""est 口径测试: 中文/ASCII 混合汇率 + overhead 传递(真实账单贴合度)。"""
import json
import os
import sys

sys_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
import sys
sys.path.insert(0, sys_path)

from core.messages import est_text_tokens, est_tokens


def test_est_text_tokens_rates():
    assert est_text_tokens('') == 0
    assert est_text_tokens('abcd') == 1          # 4 ASCII → 1 tok
    assert est_text_tokens('四个汉字') == 4        # 中文 1 字 ≈ 1 tok
    assert est_text_tokens('ab中cd') == 2 + 0     # 1 han + 4 ascii → 1 + 1
    s = '{"event": "step", "status": "done"}'    # 40 ASCII 字符 → 10 tok
    assert est_text_tokens(s) == len(s) // 4


def test_est_tokens_message_shapes():
    msgs = [
        {"role": "user", "content": "你好"},                       # 中文直接按字
        {"role": "assistant", "content": [{"type": "text", "text": "abcdefgh"}]},
        {"role": "user", "content": [{"type": "image"}]},          # image 固定 1500
        {"role": "user", "content": "plain string"},
    ]
    n = est_tokens(msgs)
    expect = (est_text_tokens('{"role": "user", "content": "你好"}')
              + est_text_tokens('{"type": "text", "text": "abcdefgh"}')
              + 1500
              + est_text_tokens('{"role": "user", "content": "plain string"}'))
    assert n == expect, (n, expect)


def test_overhead_alignment():
    """真实会话压缩后的 57 条消息 est + 实测 overhead ≈ 网关真实账单 24923。
    旧口径(字符/3, 不含 overhead) 只有 ~54K 级别的假象; 新口径应落在真实值
    ±25% 内。"""
    sess = '/config/.zany/sessions/hermes-space-upgrade-6475b9f3/20261221_095531.json'
    if not os.path.exists(sess):
        print('skip: 会话文件不在本机')
        return
    from core.agent import STYLE_PROMPT
    from core.skills import skill_section
    from core.tools import builtin_tools
    from core.subagent import make_task_tool
    from core.model import ChatModel
    from core.plugins import load_plugins

    wd = json.load(open(sess)).get('workdir')
    d = json.load(open(sess))
    msgs = d['messages']
    last_in = d['usage']['last_in']

    system = STYLE_PROMPT + skill_section(wd) + (
        f"\n\n# 项目记忆(AGENTS.md)\n{open(wd + '/AGENTS.md').read()}" if os.path.exists(wd + '/AGENTS.md') else ''
    ) + (f"\n\n# 个人记忆(USER.md)\n{open(os.path.expanduser('~/.zany/USER.md')).read()}"
         if os.path.exists(os.path.expanduser('~/.zany/USER.md')) else '')
    tools = builtin_tools(wd) + load_plugins(wd) + [make_task_tool(ChatModel('glm5.3'), STYLE_PROMPT, wd, [])]
    overhead = (est_text_tokens(system)
                + est_text_tokens(json.dumps([t.schema() for t in tools], ensure_ascii=False)))
    est = est_tokens(msgs) + overhead
    ratio = est / last_in
    print(f'est(新口径)={est} 真实账单={last_in} 比值={ratio:.2f}')
    assert 0.75 <= ratio <= 1.25, f'est 偏离真实账单过多: {est} vs {last_in}'
