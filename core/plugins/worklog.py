"""工作留痕插件: 压缩发生时后台跑子代理, 把被压缩原文按外部提示词写成留痕。

设计: docs/worklog-plugin.md。两路触发, 同一个后台 worker:
- 自动: attach(agent) 挂 compact 事件监听 → 入队
- 主动: 模型调 worklog 工具 → 入队

worker 取 archive 增量 → 一维化 → 子代理(task 同款构造, 提示词文件作 system)
invoke 落盘。写哪/写什么全在提示词里, 插件不落盘也不知道路径。失败不推进游标
(下次触发自动补), 绝不向主流程抛。

游标 _processed 存内存做工作值, 落盘走会话文件顶层 plugin_state 键(由
loop.Agent.plugin_state 承载, save_session 原样写入): attach 时优先捡回,
失败不推进游标(下次触发自动补), 绝不向主流程抛。
模块全局态 + register 起 daemon worker; ZANY_PLUGINS_RELOAD 重建模块时旧线程
是孤儿(阻塞在旧队列上), daemon 随进程死, 不回收。
"""

import os
import queue
import threading
import time
from pathlib import Path

from core.frozen import data_dir
from core.loop import Agent
from core.model import ChatModel
from core.summarize import _flat
from core.tools import Tool

MAX_QUEUE = 2  # 压缩风暴时最多堆 2 个, 再来丢弃

_q: queue.Queue = queue.Queue(maxsize=MAX_QUEUE)
_agent = None      # attach 注入的主 agent
_processed = 0     # 已留痕的 archive 长度(输入侧游标)
_compactions = 0   # 自动触发计数(素材里报"第几次压缩")


def _worklog_dir() -> Path:
    return data_dir() / "worklog"


def _log_error(text: str) -> None:
    try:
        d = _worklog_dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "errors.log", "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except Exception:
        pass  # ponytail: 错误日志本身写不进去只能吞, 主流程不能被留痕拖死


def _read_prompt() -> str:
    path = os.environ.get("ZANY_WORKLOG_PROMPT") \
        or str(Path(__file__).with_name("worklog_prompt.md"))
    return Path(path).read_text(encoding="utf-8")  # 触发时现读: 改文件即生效


def _dump(msgs: list) -> str:
    """archive 消息段 → 纯文本流水(blocks 拍平复用压缩同款口径)。"""
    out = []
    for i, m in enumerate(msgs):
        c = m.get("content")
        text = c if isinstance(c, str) else _flat(c or [])
        out.append(f"[{i}] {m.get('role')}:\n{text}")
    return "\n\n".join(out)


def attach(agent) -> None:
    """build_agent 后调用: 注入主 agent 引用, 游标以当前 archive 为基线。

    基线优先取会话文件捡回的 plugin_state["worklog"]["processed"](上次留痕
    游标, 跨重启精确续), 没有才退回 len(archive)。幂等: tui 在 resume/无头 -p
    接回 archive 后会重跑 attach_plugins 重建基线, 监听去重防重复挂(重复挂=
    每次压缩留痕两份)。
    """
    global _agent, _processed
    _agent = agent
    arch = getattr(agent, "archive", []) or []
    saved = (getattr(agent, "plugin_state", None) or {}).get("worklog", {})
    _processed = min(int(saved.get("processed", len(arch))), len(arch))
    if _on_event not in agent.listeners:
        agent.listeners.append(_on_event)


def _on_event(ev) -> None:
    """listener 约定: 只入队, 微秒级返回。ponytail: 计数无锁, GIL 下最坏标错次数。"""
    if not (isinstance(ev, tuple) and ev and ev[0] == "compact"):
        return
    global _compactions
    _compactions += 1
    job = {"mode": "delta", "n": _compactions, "tokens": (ev[1], ev[2])}
    try:
        _q.put_nowait(job)
    except queue.Full:
        _log_error("队列满, 丢弃一次自动留痕任务")


def _run_subagent(agent, system: str, user: str) -> None:
    """task 子代理同款构造(core/subagent.py): 独立 ChatModel 共享连接池。

    工具面 = 主 agent 工具集去掉 task(防递归); 不接主对话打断标志 —— 留痕是
    独立后台任务, 用户打断当前轮不该把它一起杀掉。结论即弃, 不回主对话。
    """
    m = agent.model
    sub_model = (ChatModel(m.model, m.max_tokens, client=m.client)
                 if isinstance(m, ChatModel) else m)
    tools = [t for t in agent.tools.values() if t.name != "task"]
    inner = Agent(sub_model, system, tools, agent.workdir)
    inner.invoke([{"role": "user", "content": user}])


def _run_job(job: dict) -> bool:
    """同步执行一次留痕(测试直接调; worker 线程里异常被捕获落 errors.log)。

    True = 成功(游标推进到本次快照); 没有新内容也返回 True(无事可做)。
    """
    global _processed
    agent = _agent
    if agent is None:
        return False
    arch = list(getattr(agent, "archive", []) or [])
    delta = arch if job.get("mode") == "full" else arch[_processed:]
    if not delta:
        return True
    lines = [f"当前时间: {time.strftime('%Y-%m-%d %H:%M:%S')}"]
    if job.get("mode") == "full":
        lines.append("触发: 手动全量重蒸馏(整个会话档案)")
    elif job.get("n"):
        lines.append(f"触发: 第 {job['n']} 次上下文压缩")
        if job.get("tokens"):
            b, a = job["tokens"]
            lines.append(f"压缩前后 tokens: {b} → {a}")
    else:
        lines.append("触发: 手动")
    lines.append("以下是本段会话的原始记录(按时间顺序):\n")
    lines.append(_dump(delta))
    _run_subagent(agent, _read_prompt(), "\n".join(lines))
    _processed = len(arch)  # 只有成功才推进: 失败下次触发自动补这段
    ps = getattr(agent, "plugin_state", None)
    if isinstance(ps, dict):  # 同步进 agent, 下次 save_session 落盘, 重启精确续
        ps.setdefault("worklog", {})["processed"] = _processed
    return True


def _worker() -> None:
    while True:
        job = _q.get()
        try:
            _run_job(job)
        except Exception as e:
            _log_error(f"{type(e).__name__}: {e}")


def register(workdir: str) -> list[Tool]:
    threading.Thread(target=_worker, daemon=True, name="zany-worklog").start()

    def run(args: dict) -> str:
        job = {"mode": (args or {}).get("mode", "delta")}
        try:
            _q.put_nowait(job)
            return "已提交后台生成: 工作留痕由后台子代理按注入的提示词写盘, 稍后可 read_file 查看"
        except queue.Full:
            return "后台队列忙, 本次任务已丢弃, 稍后再试"

    return [Tool(
        name="worklog",
        description="工作留痕: 把会话原始记录(archive)交给后台子代理, 按注入的提示词"
                    "生成留痕并写盘。后台异步执行, 只返回提交结果; mode=full 对整个"
                    "会话档案重蒸馏, 默认处理未留痕的增量。",
        input_schema={
            "type": "object",
            "properties": {"mode": {"type": "string", "enum": ["delta", "full"],
                                    "description": "delta=未留痕增量(默认); full=全量"}},
        },
        run=run,
    )]
