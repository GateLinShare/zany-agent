"""消息格式:直接用 Anthropic 协议的原生格式,不引入抽象层。

    {"role": "user" | "assistant", "content": str | [block, ...]}

block: {"type": "text"|"thinking"|"tool_use"|"tool_result", ...}
会话落盘、恢复、回放用的都是这一种格式 —— 对比 Penguin 的 OmniMessage 思路:
"流出去的 / 存下来的 / 模型看到的"是同一种东西,免去协议转换层。
"""

import base64
import json
import re
from pathlib import Path

_IMG_REF = re.compile(r"\[图片:\s*(.+?)\s*\]")

# 图片扩展名 -> media_type(read_file 图片分支与用户消息贴图共用)
MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}


def user(text: str) -> dict:
    return {"role": "user", "content": user_content(text)}


def user_content(text: str) -> str | list:
    """把文本里的 [图片: 路径] 占位符换成 image 块(Anthropic 原生格式);
    无图时原样返回字符串。读不到的文件降级成提示文本, 不炸提交。"""
    if not _IMG_REF.search(text):
        return text
    blocks, pos = [], 0
    for m in _IMG_REF.finditer(text):
        if text[pos:m.start()].strip():
            blocks.append({"type": "text", "text": text[pos:m.start()].strip()})
        path = m.group(1)
        try:
            data = Path(path).read_bytes()
            blocks.append({"type": "image", "source": {
                # ponytail: 按扩展名定 media_type(飞书 jpg 照片标 png 会被 API 拒)
                "type": "base64", "media_type": MEDIA_TYPES.get(Path(path).suffix.lower(), "image/png"),
                "data": base64.b64encode(data).decode()}})
        except OSError:
            blocks.append({"type": "text", "text": f"(图片读取失败: {path})"})
        pos = m.end()
    if text[pos:].strip():
        blocks.append({"type": "text", "text": text[pos:].strip()})
    return blocks


def text_of(message: dict) -> str:
    """消息的正文(text 块拼接);纯字符串 content 原样返回。"""
    c = message.get("content", "")
    if isinstance(c, str):
        return c
    return "".join(b.get("text", "") for b in c if isinstance(b, dict) and b.get("type") == "text")


def result_text(out) -> str:
    """tool_result 结果的 UI 显示文本: str 原样; block 数组拼 text 块(image 块跳过,
    由 _read 附带的说明 text 承担显示)。loop 的 yield 事件与会话回放都走这里。"""
    return text_of({"content": out})


def tool_uses(message: dict) -> list[dict]:
    """assistant 消息里的 tool_use 块。"""
    c = message.get("content", [])
    if not isinstance(c, list):
        return []
    return [b for b in c if isinstance(b, dict) and b.get("type") == "tool_use"]


def est_text_tokens(s: str) -> int:
    """裸文本 token 粗估: 非 ASCII(中文/全角) 1 字 ≈1 tok, ASCII 4 字符 ≈1 tok。
    比"总字符/3"准——/3 对中文低估 3 倍(1 汉字就是 1 token), 对 JSON 又略高估。"""
    if not s:
        return 0
    non_ascii = sum(1 for c in s if ord(c) > 127)
    return non_ascii + (len(s) - non_ascii) // 4


def est_tokens(messages: list[dict]) -> int:
    """粗估消息 token 数。不含 system prompt / tools schema 固定开销——
    那块由 Agent._overhead_tokens() 按 est_text_tokens 另量, 判定与显示
    统一相加, 否则数字比真实账单低一截, 离水位看着有余量实际没有。
    image 块不计 base64(会虚高几个数量级), 每图按 ~1500 token 估。"""
    total = 0
    for m in messages:
        c = m.get("content")
        if not isinstance(c, list):
            total += est_text_tokens(json.dumps(m, ensure_ascii=False))
            continue
        for b in c:
            if isinstance(b, dict) and b.get("type") == "image":
                total += 1500
            else:
                total += est_text_tokens(json.dumps(b, ensure_ascii=False))
    return total
