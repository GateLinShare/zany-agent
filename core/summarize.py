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

import json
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

# .env 可配(agent.py 先于 core 导入加载): 触发点 = 窗口上限 × 比例。
# 两层水位(claude-code 分层语义): shed 水位(0.7)先清老工具输出(免费),
# 压缩水位(0.8)才动用摘要 LLM —— shed 兼着, 摘要压缩就能推迟到高位触发。
_RATIO = float(os.environ.get("COMPACT_TRIGGER_RATIO", 0.8))
SHED_RATIO = float(os.environ.get("SHED_TRIGGER_RATIO", 0.7))
TRIGGER_TOKENS = int(int(os.environ.get("ANTHROPIC_CONTEXT_TOKENS", 200000)) * _RATIO)
SHED_TRIGGER_TOKENS = int(int(os.environ.get("ANTHROPIC_CONTEXT_TOKENS", 200000)) * SHED_RATIO)


def trigger_for(window: int) -> int:
    """按真实上下文窗口换算触发点(与 env 配置同式)。窗口从超限报错里学
    (loop._overflow_window → agent._ctx_window): 默认按 200k 窗口配的触发点
    对小窗口的网关永远追不上安全输入上限, 学到后收紧。"""
    return int(window * _RATIO)


def shed_trigger_for(window: int) -> int:
    """shed 水位, 与 trigger_for 同式(学到真实窗口后同步收紧)。"""
    return int(window * SHED_RATIO)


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
    transcript_path: str | None = None,
    overhead_tokens: int = 0,
) -> tuple[bool, int, int, int, list[dict]]:
    """超阈值时改写 messages(原地)为 [user(摘要)] + 尾部 keep 条。

    prompt_tokens: 上一次响应的真实 prompt token 数(含 cache 桶);
    None 时用 est_tokens 粗估。
    transcript_path: 本会话文件路径, 摘要末尾带指路行(claude-code 语义:
    摘要必然丢细节, 告诉模型完整原文归档在哪, 可自行翻档); None 不带。
    返回 (是否压缩, 判定用 token, 压缩前 est, 压缩后 est, stale)。
    stale = 被摘要替换掉的原消息(未压缩时空表) —— 调用方拿去归档
    (loop.archive → 会话文件 archive 键), 压缩不丢原文(pi 语义)。
    防抖对比必须同口径(est vs est); 判定值可以是真实 prompt_tokens。
    """
    est_before = est_tokens(messages) + overhead_tokens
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
    # 摘要调用自身也要塞进同一窗口(强压时 stale 可能已逼近窗口): 超 60k est
    # 就把中间工具输出正文丢弃只留占位行 —— 摘要靠文本块就够还原脉络。
    # 下限 30k: 测试/小窗口配置把 trigger 设得很小时不至于把摘要饿死。
    conv = stale if prev_idx is None else stale[prev_idx + 1:]
    body = _transcript(conv)
    if len(body) // 3 > min(max(trigger_tokens, 30_000), 60_000):
        body = _transcript(conv, slim=True)
    if prev_idx is None:  # 首次压缩: 全量提炼
        prompt = SUMMARY_PROMPT + body
    else:  # 迭代更新: 旧摘要 PRESERVE, 其后的新对话 ADD/UPDATE 进去
        prompt = (UPDATE_SUMMARY_PROMPT
                  + "<previous>\n" + _msg_text(stale[prev_idx]) + "\n</previous>\n\n"
                  + "<conversation>\n" + body + "\n</conversation>")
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
    # transcript 指路(claude-code compaction 的 "full transcript at <path>" 语义):
    # 摘要必然丢细节, 指明原文归档位置, 模型要精确值可自行 read_file 翻档
    note = (f"\n\n(被压缩替换的完整对话原文归档在本会话文件 {transcript_path} "
            "的 archive 键, 需要精确细节可用 read_file 查看)") if transcript_path else ""
    messages[:] = [{"role": "user", "content": f"{SUMMARY_TAG}\n\n{summary}{note}"}] + messages[cut:]
    return True, tokens, est_before, est_tokens(messages) + overhead_tokens, stale


def drop_intermediate_tool_outputs(
        messages: list[dict], archive: list[dict], keep_recent: int = 1) -> int:
    """把末尾 keep_recent 条之外的老工具输出(非最后一条消息)换占位符。三处共用:

    ① shed 层(claude-code microcompact 语义, keep_recent=3 个工具回合=6) ——
    超 shed 水位时免费瘦身, 摘要压缩因此能推迟到更高水位;
    ② 常规压缩的保尾区 —— maybe_summarize 只把前段换成摘要, 尾部 keep 条里的
    老 tool_result 原样躺着会一直占窗口;
    ③ 溢出强压 —— 单轮暴涨(巨型 tool_result 回填)正好落在保留区, 只压前段
    压不掉它, 重试仍会超限。
    占位符留头 200 字作线索, 原文深拷贝进 archive(压缩不丢原文); 已是占位符的
    不重复处理(shed 每轮都可能跑, 防重复归档空转); 返回改写条数。"""
    end = max(len(messages) - max(keep_recent, 1), 0)
    n = 0
    for m in messages[:end]:
        c = m.get("content")
        if not (isinstance(c, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in c)):
            continue
        stale_blocks = [b for b in c if isinstance(b, dict) and b.get("type") == "tool_result"
                        and "已因上下文压缩丢弃" not in str(b.get("content", ""))]
        if not stale_blocks:  # 全是占位符: 不归档不改写
            continue
        archive.append(json.loads(json.dumps(m)))  # 先留底再原地改写
        for b in stale_blocks:
            body = b.get("content", "")
            body = _flat(body) if isinstance(body, list) else str(body)
            b["content"] = (f"{body[:200]}\n…(原工具输出共 {len(body)} 字, "
                            "已因上下文压缩丢弃; 需要结果请重跑该工具)")
        n += 1
    return n


def _transcript(msgs: list[dict], slim: bool = False) -> str:
    def _one(m: dict) -> str:
        c = m["content"]
        if isinstance(c, str):  # slim 下纯文本消息同样截断(超长 user 文本也撑爆 transcript)
            return _cut(c) if slim else c
        return _flat(c, slim)
    return "\n".join(f"[{m['role']}] {_one(m)}" for m in msgs)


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


def _flat(blocks: list, slim: bool = False) -> str:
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
            text = b.get("text", "")
            # slim 下文本块与 tool_result 同等待遇(截断保头尾): 撑爆 transcript 的
            # 除海量工具结果外就是超长 text, 不截则 slim 形同虚设
            parts.append(_cut(text) if slim else text)
        elif t == "tool_use":
            parts.append(f"(调用工具 {b.get('name')})")
        elif t == "tool_result":
            c = b.get("content", "")
            body = _flat(c) if isinstance(c, list) else str(c)
            if slim:  # 摘要调用自身超预算时的兜底: 正文丢弃只留占位
                parts.append(f"(工具结果, {len(body)} 字, 正文已丢弃)")
            else:
                parts.append(f"(工具结果) {_cut(body)}")
    return "\n".join(parts)


def _cut(s: str, head: int = 400, tail: int = 300) -> str:
    """超长文本保头 400 + 保尾 300(与工具输出截断'保头+保尾'同哲学)。"""
    if len(s) <= head + tail + 40:
        return s
    return f"{s[:head]}\n…(省略 {len(s) - head - tail} 字)…\n{s[-tail:]}"
