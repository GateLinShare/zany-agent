"""task 子代理:异步派工(Orca orchestration 的最小移植)。

派活语义从"同步等结论"升级为"任务簿 + 信箱回填":
- task(prompt) 立即返回已派工, 后台线程跑子代理 —— 主对话不阻塞,
  同批可派多个(并行 workers), 派完可继续别的活或直接收尾。
- 子代理完成 → 结论记进 TaskBoard → 宿主在回合间隙把结论合成一条 user
  消息回填(不在 tool_result 里伪造, tool_use 配对零改动), 唤醒主对话。
  事件驱动: 派完就收工, 回填到了才醒(Orco coordinator 唤醒语义)。
- retry_of: 接力重派 —— 上次结论注入新子代理 prompt, 复用现场不从零跑;
  失败重试与"用户拍板后续跑"共用这一个入口。
- 需要用户拍板的活: 子代理在结论里写明待决事项(信箱回填标 blocked),
  主对话转述给用户, 答复后 retry_of 接力。
- 打断: shared_interrupt 传导 + Agent.interrupt 钩子 abort 所有在途流。

工具与主代理同一套(builtin + MCP), 唯独不给 task —— 子代理不再派子代理, 防递归。
"""

import contextlib
import threading

from .loop import Agent
from .messages import text_of
from .model import ChatModel
from .tools import Tool, builtin_tools

MAX_CONCURRENT = 4  # 同时在途子代理上限; ponytail: 不做排队, 满了让模型等回填再派


class TaskBoard:
    """任务簿: 派工记录 + 回填队列, 线程安全(子代理线程只写, 宿主读)。

    宿主(tui/headless)与 task 工具闭包共享同一引用; 会话落盘走 snapshot/load。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._items: list[dict] = []
        self._seq = 0
        self._active: set = set()  # 在途子代理的 model, interrupt 钩子逐个 abort

    # -- 派工/回填 --
    def add(self, title: str, prompt: str) -> dict:
        with self._lock:
            self._seq += 1
            item = {"id": f"task_{self._seq}", "title": title, "prompt": prompt,
                    "status": "running", "result": None, "collected": False}
            self._items.append(item)
            return item

    def finish(self, tid: str, status: str, result: str) -> None:
        with self._lock:
            for it in self._items:
                if it["id"] == tid:
                    it["status"], it["result"] = status, result
                    return

    def running(self) -> int:
        with self._lock:
            return sum(1 for it in self._items if it["status"] == "running")

    def uncollected(self) -> list[dict]:
        """已完成且尚未回填给主对话的任务(宿主取走后 mark_collected)。"""
        with self._lock:
            return [dict(it) for it in self._items
                    if it["status"] != "running" and not it["collected"]]

    def mark_collected(self, ids: list[str]) -> None:
        with self._lock:
            for it in self._items:
                if it["id"] in ids:
                    it["collected"] = True

    def get(self, tid: str) -> dict | None:
        with self._lock:
            for it in self._items:
                if it["id"] == tid:
                    return dict(it)
            return None

    # -- 打断 --
    def track(self, sub_model) -> None:
        self._active.add(sub_model)

    def untrack(self, sub_model) -> None:
        self._active.discard(sub_model)

    def abort_all(self) -> None:
        """abort 所有在途子代理的流(SSE 长流阻塞中的也能立即断)。"""
        for m in list(self._active):
            with contextlib.suppress(Exception):
                m.abort()

    # -- 会话持久化 --
    def snapshot(self) -> list[dict]:
        with self._lock:
            return [dict(it) for it in self._items]

    def load(self, items: list[dict]) -> None:
        """resume 灌回: 后台线程已随上个进程消失, running 的一律标 interrupted;
        已完成任务标 collected(结论已在历史消息里, 不重复回填)。"""
        with self._lock:
            self._items = []
            self._seq = 0
            for it in items:
                it = dict(it)
                if it.get("status") == "running":
                    it["status"] = "interrupted"
                    it["result"] = "会话恢复时任务中断, 可用 task(retry_of) 重派"
                    it["collected"] = True  # 不回填, 主对话要看就去任务簿
                else:
                    it["collected"] = True
                self._items.append(it)
                n = int(it["id"].split("_")[-1]) if str(it.get("id", "")).startswith("task_") else 0
                self._seq = max(self._seq, n)


def backfill_text(items: list[dict]) -> str:
    """已完成任务合成一条 user 回填消息(信箱邮件形态, hermes/cron 注入同款)。"""
    parts = [
        f'<task_result id="{it["id"]}" status="{it["status"]}" title="{it["title"]}">\n'
        f"{it['result']}\n</task_result>"
        for it in items
    ]
    return (
        "以下后台子代理任务已有结果(宿主信箱回填, 不是你调用的工具): "
        "结果不理想也照常处理, 不要重新派同样的任务。\n"
        "status=blocked 表示子代理在等用户拍板 —— 把待决问题转述给用户, "
        "用户答复后用 task(retry_of=该id) 接力重派。\n\n"
        + "\n\n".join(parts)
    )


def make_task_tool(model, system_base: str, workdir: str, mcp_tools: list,
                   shared_interrupt: dict | None = None,
                   board: TaskBoard | None = None) -> Tool:
    board = board or TaskBoard()

    def run(args: dict) -> str:
        if board.running() >= MAX_CONCURRENT:
            return f"错误: 后台子代理已满({MAX_CONCURRENT} 个在途), 等已有任务回填后再派新任务"
        prompt = (args.get("prompt") or "").strip()
        if not prompt:
            return "错误: prompt 必填"
        retry_of = args.get("retry_of")
        if retry_of:
            old = board.get(retry_of)
            if old is None or old["status"] == "running":
                return f"错误: retry_of={retry_of} 不存在或仍在运行"
            prompt = (f"[接力重派 {retry_of}: 下面是上次尝试的结论/现场, 接着做, 避免重复已完成的工作]\n"
                      f"{old['result']}\n\n[原始任务]\n{prompt}")
        title = (args.get("title") or prompt.splitlines()[0])[:40]
        item = board.add(title, prompt)
        # 每个任务一份独立 ChatModel(共享 httpx client): ChatModel._current 是单槽,
        # 共享实例时并行子代理互相覆盖 —— 主对话 abort() 关错流。测试假模型原样直通。
        sub_model = (ChatModel(model.model, model.max_tokens, client=model.client)
                     if isinstance(model, ChatModel) else model)
        board.track(sub_model)

        def worker():
            try:
                # 子代理与主代理共享打断标志: 主对话 interrupt 时子代理检查点同步生效,
                # 不会在后台把子任务整个跑完烧 token。
                inner = Agent(sub_model, system_base, builtin_tools(workdir) + list(mcp_tools),
                              workdir, shared_interrupt=shared_interrupt, owns_interrupt=False)
                msgs = [{"role": "user", "content": prompt}]
                inner.invoke(msgs)
                out = text_of(msgs[-1]) or "(子代理无文本输出)"
                board.finish(item["id"], "interrupted" if inner.was_interrupted else "done", out)
            except Exception as e:
                board.finish(item["id"], "failed", f"task 子代理失败: {e}")
            finally:
                board.untrack(sub_model)

        threading.Thread(target=worker, daemon=True, name=item["id"]).start()
        return (f"已派工 {item['id']}: {title} —— 后台运行中, 完成后宿主自动回填结果; "
                f"期间继续其他工作或直接收尾, 不要轮询等待")

    return Tool(
        name="task",
        description=(
            "派 general-purpose 子代理后台跑子任务(检索、批量评测等), 立即返回不阻塞: "
            "派完可继续其他工作或收尾, 完成后结果自动回填成新消息; 同批多派几个即并行。"
            "需要用户拍板的活, 让子代理在结论里写明'待拍板: X'(回填标 blocked), "
            "收到回填后转述给用户, 用户答复后用 retry_of 接力重派; "
            "retry_of 也用于失败重试(注入上次结论, 复用现场)。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "子任务完整描述"},
                "title": {"type": "string", "description": "任务短标题(可选, 默认取 prompt 首行)"},
                "retry_of": {"type": "string", "description": "接力重派的旧任务 id(如 task_1), 注入上次结论续跑"},
            },
            "required": ["prompt"],
        },
        run=run,
        kill=board.abort_all,  # 打断废弃钩子: loop 打断路径 abort 在途子代理流
    )
