"""上下文压缩(改写式):token 超阈值就把较早历史换成一条摘要。

选改写式而非 deepagents 默认的"非破坏式"(原文 offload + 私有状态)的原因:
本项目的持久化是 sessions/*.json 直接覆盖写, 没有 checkpointer —— 改写式压缩的
结果天然落在 messages 里, 落盘/恢复零依赖。全量原文仍留在历史 session 文件里。

触发判定学 hermes(context_engine.py 生命周期):
- postflight: 对话完(每轮响应后)用 API 返回的真实 prompt_tokens 校验 —— 准;
- preflight 兜底: 拿不到真实值(None/会话恢复首轮)回落 字符数/3 粗估,
  字符数天然高估, 往"提前压缩"的方向错, 保守方向正确。
不引 tokenizer, 阈值本身就是粗粒度的。

摘要 prompt 结构学 pi(compaction.ts 的 checkpoint 格式), 迭代更新学 hermes:
有上次摘要时不全量重写, 而是 PRESERVE+ADD+UPDATE 合并 —— 防二次压缩时
旧摘要细节流失(改写式的固有风险, 靠迭代更新对冲)。

摘要消息的结构约定(压缩产物, _prev_summary_idx 靠它识别):
    {"role": "user", "content": f"{SUMMARY_TAG}\\n\\n{summary}"}
"""

import os

from .messages import est_tokens

# 摘要消息前缀(常量化的原因: 落盘识别/迭代更新都依赖这个约定, 不容两处漂移)
SUMMARY_TAG = "(以下是此前对话的摘要)"

# 固定章节模板: 精确值(路径/命令/报错原文)是后续会话最依赖的东西,
# 泛泛的"讨论了X"没用, pi/hermes 的摘要 prompt 都明确要求保留精确值。
_SUMMARY_SECTIONS = """摘要结构固定为以下章节(无内容的省略, 不要额外开场白):
## Goal
## Constraints & Preferences
## Progress
(Done / In Progress / Blocked 三小节, 已完成条目附关键结果)
## Key Decisions
## Next Steps
## Critical Context
(文件路径、命令、报错原文、commit 号等精确值)
要求: 保留精确的文件路径/命令/报错信息; 用对话的主要语言书写; 直接输出摘要正文。
"""

SUMMARY_PROMPT = (
    "把以下对话历史压缩成一份摘要, 保留: 用户的目标与约束、已完成的关键操作"
    "与结论、未完成事项、文件路径。\n\n" + _SUMMARY_SECTIONS + "\n\n"
)

UPDATE_SUMMARY_PROMPT = (
    "你在更新一份既有的上下文摘要: <previous> 是上一次的摘要, <conversation> "
    "是其之后发生的新对话。合并成一份完整的新摘要 —— previous 中仍然成立的信息"
    "原样保留, 新进展合入对应章节, 已完成或被推翻的条目相应改写。\n\n"
    + _SUMMARY_SECTIONS + "\n\n"
)

# split-turn(pi compaction 同名语义): 切点落在回合中间时, 对"本回合切点前段"
# 单独小摘要拼在主摘要后 —— 保住"这轮干到哪一步"的现场感, 防止长任务回合被
# 条数切分腰斩后模型丢失当前进度。只概括上文明确出现的内容, 不推测切分点之后。
_TURN_PREFIX_PROMPT = """以下消息是一次任务回合的前半段(切分点之后的消息另行保存, 无需重构)。写一份简短的工作现场记录:
## 本轮请求
(用户这轮要求做什么)
## 已完成
- (切分点之前完成的关键操作与结果, 保留文件路径/命令/报错原文等精确值)
## 续做须知
- (接续完成本回合必须知道的上下文)
直接输出记录正文。
"""

# .env 可配(agent.py 先于 core 导入加载): 触发点 = 窗口上限 × 比例, 未配置 0.6
TRIGGER_TOKENS = int(int(os.environ.get("ANTHROPIC_CONTEXT_TOKENS", 200000))
                     * float(os.environ.get("COMPACT_TRIGGER_RATIO", 0.6)))


# 摘要末尾机械追加的文件清单(pi compaction 的 read/modified-files 语义):
# 不让摘要模型写 —— 精确路径是续做最依赖的东西, 机器提取零流失; 解析靠
# _FILE_SECTION 标记跨压缩接续(取 rfind, 恒命中机器追加的最后一份)。
_FILE_SECTION = "## Read/Modified Files (system attached)"
_FILE_TOOLS = {"read_file": "read", "write_file": "mod", "edit_file": "mod"}


def _extract_file_ops(msgs: list[dict]) -> tuple[set[str], set[str]]:
    """stale 里的 tool_use → (read, modified); 只认三个内置文件工具
    (execute 的重定向/MCP 工具不追踪)。read 排除被改过的文件(pi 语义)。"""
    read, mod = set(), set()
    for m in msgs:
        c = m.get("content")
        if not isinstance(c, list):
            continue
        for b in c:
            if not (isinstance(b, dict) and b.get("type") == "tool_use"):
                continue
            path = (b.get("input") or {}).get("path")
            if not isinstance(path, str) or not path:
                continue
            kind = _FILE_TOOLS.get(b.get("name"))
            if kind == "read":
                read.add(path)
            elif kind == "mod":
                mod.add(path)
    return read - mod, mod


def _parse_files(text: str) -> tuple[set[str], set[str]]:
    """从上次摘要解析 Read/Modified 清单(跨压缩接续); 没有标记节则返回空。"""
    i = text.rfind(_FILE_SECTION)
    if i < 0:
        return set(), set()
    read, mod, bucket = set(), set(), None
    for line in text[i:].splitlines()[1:]:
        s = line.strip()
        if s.startswith("Read:"):
            bucket = read
        elif s.startswith("Modified:"):
            bucket = mod
        elif s.startswith("## "):
            bucket = None
        elif s.startswith("- ") and bucket is not None:
            bucket.add(s[2:])
    return read, mod


def _format_files(read: list[str], mod: list[str]) -> str:
    if not read and not mod:
        return ""
    lines = [_FILE_SECTION]
    for label, paths in (("Read:", read), ("Modified:", mod)):
        if paths:
            lines.append(label)
            lines.extend(f"- {p}" for p in paths)
    return "\n\n" + "\n".join(lines)


def maybe_summarize(
    model,
    messages: list[dict],
    prompt_tokens: int | None = None,
    trigger_tokens: int = TRIGGER_TOKENS,
    keep: int = 20,
) -> tuple[bool, int, int, int, list[dict]]:
    """超阈值时改写 messages(原地)为 [user(摘要)] + 尾部 keep 条。

    prompt_tokens: 上一次响应的真实 prompt token 数(含 cache 桶);
    None 时用 est_tokens 粗估。
    返回 (是否压缩, 判定用 token, 压缩前 est, 压缩后 est, stale)。
    stale = 被摘要替换掉的原消息(未压缩时空表) —— 调用方拿去归档
    (loop.archive → 会话文件 archive 键), 压缩不丢原文(pi 语义)。
    防抖对比必须同口径(est vs est); 判定值可以是真实 prompt_tokens。
    """
    est_before = est_tokens(messages)
    tokens = prompt_tokens if prompt_tokens is not None else est_before
    if tokens <= trigger_tokens:
        return False, tokens, est_before, est_before, []
    cut = max(0, len(messages) - keep)
    # 切分点不能落在工具调用对中间: 开头若是 tool_result 就往后挪, 防孤儿结果
    while cut < len(messages):
        c = messages[cut].get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            cut += 1
            continue
        break
    if cut == 0:
        return False, tokens, est_before, est_before, []
    stale = messages[:cut]
    prev_idx = _prev_summary_idx(stale)
    if prev_idx is None:  # 首次压缩: 全量提炼
        prompt = SUMMARY_PROMPT + _transcript(stale)
    else:  # 迭代更新: 旧摘要 PRESERVE, 其后的新对话 ADD/UPDATE 进去
        prompt = (UPDATE_SUMMARY_PROMPT
                  + "<previous>\n" + _msg_text(stale[prev_idx]) + "\n</previous>\n\n"
                  + "<conversation>\n" + _transcript(stale[prev_idx + 1:]) + "\n</conversation>")
    summary = model.complete("", prompt)
    # split-turn: 切点不在回合起点时, 本回合切点前段单独小摘要拼入。
    # ts<=0(整个 stale 就是一个回合)跳过 —— 主摘要已覆盖, 重复摘要纯烧钱。
    if not _is_turn_start(messages[cut]):
        ts = next((i for i in range(cut - 1, -1, -1) if _is_turn_start(messages[i])), -1)
        if ts > 0:
            try:
                prefix = model.complete("", _TURN_PREFIX_PROMPT + _transcript(messages[ts:cut]))
                summary += "\n\n---\n\n**当前回合进度(切分于回合中间):**\n\n" + prefix
            except Exception:
                pass  # ponytail: 前缀段是增强, 失败不连累主摘要(主摘要已覆盖该段内容)
    # 文件清单: stale 内新提取 + 上次摘要携带的合并(read 排除 modified)
    prev_read, prev_mod = _parse_files(_msg_text(stale[prev_idx])) if prev_idx is not None else (set(), set())
    read, mod = _extract_file_ops(stale)
    mod |= prev_mod
    summary += _format_files(sorted((read | prev_read) - mod), sorted(mod))
    messages[:] = [{"role": "user", "content": f"{SUMMARY_TAG}\n\n{summary}"}] + messages[cut:]
    return True, tokens, est_before, est_tokens(messages), stale


def _transcript(msgs: list[dict]) -> str:
    return "\n".join(
        f"[{m['role']}] {m['content'] if isinstance(m['content'], str) else _flat(m['content'])}"
        for m in msgs
    )


def _msg_text(m: dict) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c
    return _flat(c) if isinstance(c, list) else ""


def _is_turn_start(m: dict) -> bool:
    """回合起点: 真实用户输入/goal 投影(user 文本), 而非工具结果回填(user+tool_result 列表)。"""
    if m.get("role") != "user":
        return False
    c = m.get("content")
    if not isinstance(c, list):
        return True
    return not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c)


def _prev_summary_idx(stale: list[dict]) -> int | None:
    """stale 里上次压缩留下的摘要消息(取最新一条); 没有则 None → 走全量提炼。"""
    for i in range(len(stale) - 1, -1, -1):
        m = stale[i]
        if m.get("role") == "user" and _msg_text(m).startswith(SUMMARY_TAG):
            return i
    return None


def _flat(blocks: list) -> str:
    """压缩用的一维化: thinking 块丢弃, tool_use 只留名字, tool_result 保头尾截断。
    截断保头+保尾而不是只保头: 摘要 prompt 要求保留报错原文/精确值, 错误常在
    结果头部、结论/新输出在尾部, 单头截断正好把精确值砍掉(pi 同款矛盾, 这里调和)。"""
    parts = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "image":
            parts.append("(图片)")
        elif t == "text":
            parts.append(b.get("text", ""))
        elif t == "tool_use":
            parts.append(f"(调用工具 {b.get('name')})")
        elif t == "tool_result":
            c = b.get("content", "")
            body = _flat(c) if isinstance(c, list) else str(c)
            parts.append(f"(工具结果) {_cut(body)}")
    return "\n".join(parts)


def _cut(s: str, head: int = 400, tail: int = 300) -> str:
    """超长文本保头 400 + 保尾 300(与工具输出截断'保头+保尾'同哲学)。"""
    if len(s) <= head + tail + 40:
        return s
    return f"{s[:head]}\n…(省略 {len(s) - head - tail} 字)…\n{s[-tail:]}"
