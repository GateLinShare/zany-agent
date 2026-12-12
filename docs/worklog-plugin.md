# 工作留痕插件设计（worklog）

> 状态：设计稿，未实施。归属：**master + develop 都收**（用户定，2026-12-26）：
> 缝扩展与插件本体进 master，develop 靠 merge 拿；master 基座默认不启用
> （`ZANY_PLUGINS` 不配 worklog 就不加载），worklog 无三方依赖，不破坏纯基座。

## 1. 目标

- **自动**：上下文压缩发生时，把本次被压缩掉的原文丢给一次**独立 LLM 调用**，
  按**单独文件里的提示词**生成工作留痕，后台追加到留痕文件 —— 压缩主流程
  零等待、零感知。
- **主动**：像普通工具一样注册（`worklog`），模型或宿主可随时手动触发。
- 留痕给"事后回看 / 汇总工作日志"用，**不回注主上下文**。

## 2. 两条触发路径

| | 自动触发 | 主动触发 |
|---|---|---|
| 入口 | loop 的 compact 事件 → 插件监听 | 模型调 `worklog` 工具（或宿主后续直呼） |
| 输入 | archive 新增段（本次压缩归档的原消息） | 同左；可选全量模式 |
| 执行 | 后台线程里跑子代理（task 同款） | 同一个后台 worker，工具立即返回 ack |
| 对上下文影响 | 无 | 一条工具结果："已提交后台生成" |

## 3. 缝的选择（关键决策）

插件缝现状只收工具：`register(workdir) -> list[Tool]`，插件拿不到"压缩发生了"
这个信号。两个方案：

- **方案 A（采用）**：master 插件缝补"生命周期钩子" ——
  1. `Agent` 加 `listeners: list[Callable]`，`stream()` 里事件 yield 处顺带调用
     （约定 listener 只做入队，毫秒内返回）；
  2. `build_agent()` 构造完 agent 后，对已加载插件模块探测可选 `attach(agent)`
     并调用。
  合计 ~20 行，纯通用：任何插件从此都能订阅 agent 事件，不是为 worklog 开特例。
- **方案 B（备选，零 master 改动）**：插件起后台线程轮询 `~/.zany/sessions/`
  按 mtime 定位当前会话文件、比 archive 长度。不动 master，但会话定位靠扫描、
  多实例会重复处理、恢复/换会话对不齐 —— 野路子。

数据从哪来：插件在 `attach` 时拿到 agent 引用，触发后**直接读
`agent.archive`**（本方案 A 引入的原文档案，进程内零拷贝），不扩事件参数、
不动 loop 协议、不动会话格式。

## 4. 插件结构

```
core/plugins/worklog.py          # 单文件
core/plugins/worklog_prompt.md   # 注入提示词,独立文件
```

- `register(workdir) -> [Tool]`：启动后台 worker（daemon 线程），返回 `worklog`
  工具。工具描述写明"后台生成，返回留痕文件路径；需要内容自己 read_file"。
- `attach(agent)`：存 agent 引用 + 记基线 `processed = len(agent.archive)`。
- 提示词文件**每次触发现读**（改文件即生效，不依赖重启/reload），读出来的
  内容直接作为**小 agent 的 system prompt 注入** —— agent 不需要自己去读这个
  文件，零额外工具调用。`ZANY_WORKLOG_PROMPT` 可覆盖路径，默认用插件目录
  自带那份。

## 5. 运行模型（后台、不影响主压缩）

- 单 worker 线程 + `queue.Queue(maxsize=2)`；listener 只 `put_nowait`，满了
  丢弃并记日志。压缩路径增加的开销 = 一次入队（微秒级）—— 压缩代码不 import
  插件、不等待、不知道它存在。
- worker 流程：取任务 → 取 `agent.archive[processed:]`（本次新归档的原文，含
  二次压缩时归档的旧摘要）→ 一维化（复用 `core.summarize._flat` 口径：
  thinking 丢弃 / tool_result 保头尾）→ **后台线程里跑一个子代理**：与 task
  子代理同一构造路径（`core.loop.Agent`），提示词文件内容作 system，素材作
  首条 user 消息，`invoke` 完即弃（结论不回主对话）→ 推进 processed。插件
  不落盘、不知道路径、**不新写任何 agent 循环代码**。
- 复用而非新写的理由：task 子代理那套已经是现成的独立 agent —— 独立
  `ChatModel`（clone 共享 httpx client，防 `_current` 单槽互踩）、标准工具面
  （builtin + MCP，不给 task 防递归）、自带轮次/预算约束。worklog 没有任何
  需要偏离它的地方，另造 mini loop 纯属重复。
- 不接主对话的 shared_interrupt：留痕是独立后台任务，用户打断当前轮不应把
  正在写留痕的子代理一起杀掉。
- 失败隔离：LLM 超时/异常 → 记 `~/.zany/worklog/errors.log`，**不推进
  processed**（下次触发自动补上这段，自愈），绝不向主线程抛。
- 不进主循环：这次 `complete()` 不属于 agent 轮次 —— 不进 messages、不触发
  压缩判定、不记账、不打断当前模型响应。
- 子代理不触发：`attach` 只发生在主 agent 构造处，task 子代理不经此路径。

## 6. 输入构成

worker 现场从 agent 取，事件本身不带内容：

- `agent.archive[processed:]` —— 本次压缩新归档的原消息；
- 元信息：session id、时间戳、压缩前后 tokens（compact 事件自带 before/after）；
- 主动触发 args：`{}` 默认 = 处理未留痕增量；`{"mode": "full"}` = 整个 archive
  重蒸馏（先不实现，字段留着）。

## 7. 输出与状态

留痕写到哪、什么格式，全在提示词文件里（默认模板写：追加到
`~/.zany/worklog/YYYY-MM-DD.md`），插件不硬编码任何路径/模板 —— 改留痕行为
= 改提示词，不改代码。

- 游标 `_processed` 内存做工作值，落盘走会话文件顶层 `plugin_state` 键
  （`loop.Agent.plugin_state` 承载，save_session 原样写入）：留痕成功后同步进
  agent，attach 时优先捡回落盘游标，重启后精确续，不从头总结；没有才退回
  `len(archive)`。输入侧游标，与留痕文件位置无关。
- resume 后 tui 在接回 archive/plugin_state 后重跑 `attach_plugins` 重建基线
  （attach 幂等，监听去重）；要主动补算走工具 full 模式。
- 工具返回：成功 = "已提交后台生成"；worker 忙 = "排队中"；失败 = 失败说明
  （错误即文本）。不报留痕路径 —— 路径由提示词约定，worker 不感知。

## 8. 提示词文件（worklog_prompt.md = 后台子代理的 system prompt）

插件负责读文件并注入，agent 开工时提示词已在场，不用自己找。初稿：

> 以下是一段编码会话的原始记录，请生成工作留痕，供事后回看。
> 落盘：把留痕追加写入 `~/.zany/worklog/YYYY-MM-DD.md`（没有就创建；先读旧
> 内容再追加，别覆盖）。
> 素材区还附带：当前时间、会话 id、第几次压缩、压缩前后 tokens —— 是否写进
> 输出、写成什么样，由你决定。
> 内容要求：1. 做了什么（结论先行，分条，每条 ≤100 字）；2. 关键文件路径 /
> 命令，精确值原样保留；3. 遇到的问题与解决方式；4. 未完成 / 待办。
> 输出自带一节标题，直接可追加进留痕文件；只输出留痕正文，不加寒暄。

格式用户可自行改文件，插件不做任何格式硬约束。

## 9. 配置汇总

```bash
ZANY_PLUGINS=browser,peers,worklog   # 开关
ZANY_WORKLOG_PROMPT=                 # 提示词路径覆盖,默认插件自带
```

## 10. 明确不做

- 不回注上下文：留痕不进 messages，模型要内容自己 read_file。
- 不做多实例互斥：单机单人，队列天然单线程消费。
- 后台子代理与 task 子代理同一工具面（builtin + MCP，无 task），不做单独
  沙盒：跑在用户自己机器上、提示词自己维护，信任边界与主 agent 一致。
- 不做留痕的检索/查询工具：有真实需求再加。
- frozen 包不带 core/plugins：与其他插件一致，缺席即降级，不崩启动。

## 11. 实施清单与量级

| 侧 | 内容 | 量级 |
|---|---|---|
| master | plugins `__init__` 暴露已加载模块表；`build_agent` 调 `attach`；`Agent.listeners` + stream 事件处调用 | ~20 行 |
| master | `core/plugins/worklog.py` + `worklog_prompt.md`（agent 循环复用 `core.loop.Agent`，无新循环代码） | ~150 行 |
| master | `tests/test_worklog.py`：fake model 断言 prompt 组装、archive 增量切分、失败不推进 processed、队列满丢弃、listener 耗时≈0 | 1 个文件 |
| develop | merge 拿全部；`.env` 的 `ZANY_PLUGINS` 追加 worklog（现有 browser,peers,restart 不动） | 0 独有内容 |

分支归属：全部进 master（缝 + 插件本体 + 提示词 + 测试），develop merge 拿。
master 的 AGENTS.md「插件缝」行同步改口径：插件文件不再只在 develop，
worklog 是首个进 master 的插件，其余（browser/peers/restart）仍 develop 独有。
