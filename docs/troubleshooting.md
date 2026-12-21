# 故障处理记录

修复过的故障与经验教训，只记过程，不进 AGENTS.md（那里只放当前行为约定）。

## 2025-XX 工具行之间冒空行（TUI）

**现象**：多个工具调用之间出现空白行，同一条 assistant 消息里的并行工具之间没有，跨消息的工具之间有。

**根因**：两层叠加（`tui.py`）——

1. 模型每条 assistant 消息都先吐 thinking，即使 `SHOW_THINKING=0` 不显示，`think_buf` 里也有内容
2. 工具回填的段定稿条件是 `if think_buf.strip() or text_buf.strip()` → thinking 缓冲非空，每次工具行前都触发 `log_render`；而 `log_render` 无条件先写 `Text()`（块间空行），此时 `_turn_renderable` 返回的是空块 `Text("")`

净效果 = 空行 + 空块。

**修复**：定稿条件改为「有可见内容才定稿」——`(think_buf.strip() and SHOW_THINKING) or text_buf.strip()`，段定稿与轮末定稿两处统一。

**教训**：缓冲区有内容 ≠ 屏上有内容，渲染层判断可见性要带上显示开关（SHOW_THINKING）一起判断。异常路径（出错现场定稿）故意不改，报错前多一行空行无伤。

## 2026-11 输入变首字母 / 回车被隔空吞（TUI ChatPrompt）

**现象**：快速打字（触发输入框拉长时更易出现）后回车提交失灵——第一下回车像被吞，再按才提交；表现为"打了一行出去的只有首字母"之类的观感。

**排查**：先用 Pilot 写复现脚本模拟 slow/fast/grow/after-grow 四场景，app 层不丢字符（含跨折行长文本、批量连打）→ 排除 Textual/终端丢字；根因收敛到 `ChatPrompt` 的 paste-burst 回车抑制窗口。

**根因**：`ChatPrompt`（参照 dcode `PasteBurstTextArea` 搬的最小子集）连击判定（字符间隔 ≤0.03s）后，enter 在 0.12s 抑制窗内判为换行不提交。但存在状态残留缺口：一次被抑制的 enter 只记时间戳不消费，非连击输入时也不清——窗口开着时用户再打一行字、慢悠悠回车，这次 enter 被上一次的"幽灵窗口"隔空吞掉。dcode 原版在非连击输入时会清掉该抑制状态，搬子集时漏了这条。

**修复**（`tui.py` `ChatPrompt`）：非连击输入时清除被抑制的 enter 状态；抑制后把计时锚点续到当前时刻（连续粘贴空行不误提交）；`clear()` 时同步重置连击状态。参数不变（0.03s 连击判定 / 0.12s 抑制窗 / 窗口 0.08s）。

**教训**:参照实现搬"最小子集"时,状态机的清理路径(负分支)和触发路径同样重要--只搬判定不搬清理,状态会跨回合泄漏。测试用确定性时间戳直接驱动内部状态(`tests/test_prompt.py`),比真实 sleep 稳。

## 2026-11 Windows 上 anthropic 导入 5-6s(启动慢)

**现象**:Windows 侧 `zany` 启动慢;`uv run python -c "import anthropic"` 暖缓存也要 5.7-6.4s(py3.12 临时 venv 更慢:冷 26s / 暖 8s)。

**排查**:`-X importtime` 拆解 -- self 时间全部极小(最大 0.1s),但 3175 个模块均摊 ~1.3ms/模块;对照组 stdlib `email` 同样 ~1.2ms/模块,C盘(uv python)与 D盘(venv)无差,排除 .pyc 未编译(`__pycache__` 存在且更新)、排除 Python 版本(3.12 反而更慢)、排除 anthropic 解析本身。

**根因**:整机文件打开开销被安全软件过滤驱动放大(`fltmc filters` 实证):`Estdlock`(亿赛通)+ `UniProtect` + `SinovatioSpy`(中孚)三道钩子叠在每次 open/stat 上,Windows Defender 反而是关的。anthropic SDK 导入面大(3175 个自动生成的 types 模块)只是把这个成本显性化:3175 × 1.5ms ≈ 5s。企业管控机器,驱动层无解,也不能也不该绕。

**缓解**(`core/model.py` + `agent.py`,工作区改动):`make_client()` 内做 anthropic 惰性导入,`ChatModel.client` 属性懒建,`import agent` 从 6s+ 降到 0.4s -- 启动不再付这笔税,成本拖到首条消息。`make_client` 签名去掉了 anthropic 返回注解(`from __future__ import annotations`),缺密钥 fail-fast 前移到 `ChatModel.__init__`。

**教训**:子进程量导入耗时先看 returncode(`python -c "import anthropic"` 从 python 子进程里 spawn 会因 venv trampoline 解析到裸解释器而 ModuleNotFoundError,0.14s 全是假象);慢导入先按每模块均摊成本分层(stdlib vs site-packages vs 跨盘),一眼分清"模块多"还是"每个文件都慢"。


## Windows PyCharm 终端 ctrl+c 不打断、弹 Terminate batch job (Y/N)?（2026-11-06）

**现象**: PyCharm 终端(合成 conpty)里 TUI 按 ctrl+c, 不是打断当前轮, 而是整个应用退出, 且 cmd 层弹 `Terminate batch job (Y/N)?`; Linux / 真 Windows 控制台正常。

**根因两层**:
1. PyCharm 终端把 ctrl+c 合成 CTRL_C_EVENT(SIGINT) 而非控制台按键事件。真控制台里 Textual 的 `enable_application_mode()` 把输入模式设成纯 ENABLE_VIRTUAL_TERMINAL_INPUT(清掉 ENABLE_PROCESSED_INPUT), ctrl+c 以 \x03 按键进 XTermParser → 走 TUI 的 ctrl+c 绑定(打断状态机); PyCharm 绕过按键层, python 直接收 KeyboardInterrupt → `tui.py main()` 的 except 分支整退。Linux 终端 raw 模式(ISIG off)同样是按键路径, 所以正常。
2. 全局 `zany` 命令是 .cmd 批处理 shim: 批处理运行期间任何 ctrl+c 都被 cmd.exe 截获, 先弹 Terminate batch job (Y/N)?, 应用层打断语义被搅乱。Linux 的 bash shim 是 exec(进程替换), 无中间层。

**修复**(两层独立, 都要): ① `tui.py main()` TUI 分支装 SIGINT 处理器 → `app.call_later(app.action_interrupt)` 转投同一个打断状态机(call_later→post_message 跨线程安全); ② 全局命令换成真 exe: pyproject 加 [build-system] hatchling + [project.scripts] `zany = "tui:main"`, uv sync 生成 .venv\Scripts\zany.exe(uv trampoline 内嵌 venv python 绝对路径, 拷去任意 PATH 目录可跑), deploy.cmd [3/3] 改为 copy exe + del 旧 .cmd。

**教训**: 排查 Windows 交互问题先分清 "按键事件" 与 "console 控制事件" 两条路(conpty 合成终端会改写 ctrl+c 的走向); Windows 上给交互式 CLI 做启动 shim 永远别用 .cmd 批处理, 用 console-script exe。

**补记(同日)**: PyCharm 实测同一次 ctrl+c 会**双投递**(按键事件 + CTRL_C_EVENT 都到), 一击被算两击(提示行重复/吃掉退出窗口)——上面"两路互斥"的判断不对。修法: action_interrupt 顶部 100ms 同击去重, 两条路都汇到它, 去重一处即可。

## 2026-11-09 tui2 忙时主循环冻结, 回复要按一下 ctrl+c 才显示（tui2）

**现象**: PowerShell 里 tui2 发消息后 spinner 冻在 0s, 模型实际已回复(worker 线程正常跑完, 会话也落盘了), 输出全排在队列里; 按一下 ctrl+c 才全部刷出来。无头模式(-p)同机正常, 模型端点(httpx 流式/curl)也正常 —— 问题锁在交互主循环。

**根因**: 主循环忙时唯一的长阻塞点是 `Term.read_key` 的 Windows 实现。原逻辑 `kbhit() 为 true → getwch()`, 但 `msvcrt.getwch()` 遇到 FOCUS/MOUSE 等非按键输入记录时会把记录吞掉后在 ReadConsoleInput 上**无限阻塞**等待真按键(WriteConsoleInput 注入 FOCUS/MOUSE 记录实测复现: getwch 永不返回)。kbhit 对非键记录的语义随 UCRT 版本/终端而变, 误报 true 时主循环就冻结在 getwch 里 —— spinner 不再重绘、队列不排水, 直到用户按任意真键(ctrl+c)才解锁, 排队输出一次性刷出。

**修复**(`tui2.py`, 两层): ① `_win_setup` 输入模式在原基础上再清 ENABLE_WINDOW_INPUT/ENABLE_MOUSE_INPUT(0x8/0x10), 从源头不生成非键记录; ② 新增 `_win_key_ready()`: PeekConsoleInputW 只认头部 KEY_EVENT(bKeyDown), 非键记录顺手 ReadConsoleInput 丢弃, 读键循环用它替代 `msvcrt.kbhit()` —— getwch 只在确认有真键时才调, 两种 kbhit 语义下都不会再阻塞。

**教训**: msvcrt.kbhit/getwch 这对搭档对"缓冲里有记录"和"有可读按键"不是一回事, 合成终端(conpty/PyCharm)还会额外注入 FOCUS 等记录; Windows 手写读键要么走 Peek 自验, 要么把 mouse/window 输入模式关干净, 不能只信 kbhit。另: 在共享控制台里注入按键做实验不可靠(有别的读取者抢记录, 会凭空多出/丢字符), 键路径验证以真实终端为准。

## 2026-11-09 /resume 弹层后全键冻结(方向键/回车/ctrl+c 都没反应)（tui.py）

**现象**: PyCharm 终端里 /resume 弹出会话选择列表后, 上下方向键、回车、打字、ctrl+c 全部无响应, 进程还活着; 主界面(未进弹层前)输入正常; 老版 Textual TUI(legacy/tui_textual.py)同终端没问题。

**定位**: 用 ConPTY 驱动 harness(tmp/pty_drive.py: CreatePseudoConsole 起真 TUI 子进程 + WriteFile 喂键 + 抓输出)在标准 ConPTY 下复现了完整症状 → 确认不是 PyCharm 特有, 是 ConPTY 系终端共性。再开 `ZANY_TUI_TRACE=tmp\tui_trace.txt` 落盘探针(read_key 每步写文件), 抓到死循环实锤: 21 万行 `raw='\x00'`, 即同一个字节永远卡在缓冲里。

**根因**: ConPTY 下方向键以两段 getwch 到达: 第一段 `'\x00'` 前缀(老 console 是 `\xe0`), 第二段键码 `'K'` 在 **getwch 的内部缓存**里(同一条 KEY_EVENT 拆的, 不再读 console buffer)。原代码读到前缀走"凑齐再解": `len(p)<2 → return None` 留到下圈补; 但下圈 `_pend` 非空就**跳过 getwch**, 第二段永远没人取 → 主循环每圈 read_key 返回 None, 后续所有键(含 ctrl+c)全卡在 console buffer 里没人读 → 全键冻结。老版 Textual 没事正因为它用 ReadConsoleInputW 直读完整 KEY_EVENT 结构, 一条记录就是一个完整按键, 没有两段拼凑。

**修复**(`tui.py` `_read_key_win` 扩展键分支): 前缀后**当场补取**第二段 `self._pend = p + msvcrt.getwch()` —— 第二段在 getwch 内部缓存命中, 不读新记录不阻塞。"分两段的东西不能留到下圈"是这类缓存拼凑的通用坑: 下圈的入口条件(pend 非空不读)和上一圈的出口条件(不完整先还回去)互相顶死。

**教训**: ① GUI 终端(PyCharm/ConPTY)读键问题必须可复现再修 —— ConPTY harness 让"猜终端行为"变成"跑一遍看探针", 修前修后都能机器验证; ② msvcrt.getwch 对功能键是"前缀+键码"两段调用, 第二段藏在内部缓存, PeekConsoleInput 看不到它, 任何"等下一圈"的凑齐逻辑都会死锁; ③ 落盘探针(ZANY_TUI_TRACE, env 门控零开销)是穿透 GUI 终端迷雾的标准手段, 比 print 到 stderr 可靠(合成终端的 stderr 也可能被吞)。

## 2026-11-18 scloud web 终端跑 zany TUI 重绘残影（调研后拍板不修）

**现象**: frozen zany 部署进 scloud k8s pod(web 终端 xterm.js + 中文字体)后, 打字/重绘时输入区上方残留横杠 —— 输入框上下边框线(`─`*w)的旧帧没擦干净, 越积越多。功能正常, 纯观感问题。

**根因**: 底部活动区整帧重绘靠"逻辑行数记账"(`_frame_rows`), 赌"一行字符串 = 终端一行"。边框行 `'─' * w` 恰满列宽, 但 `─`(U+2500, East Asian Ambiguous)的渲染宽度取决于终端字体 fallback: 本地/MobaXterm 渲染半宽(cells 按 1 对), scloud 中文字体渲染全宽 → 边框行实占 2w → 终端硬折行 → 物理行数 > 记账 → 擦帧欠擦 → 残影累积。busy 时 spinner/打字每秒触发重绘, 残影堆得最快。

**claude-code 参照**(逆向 chunk-bzr73sfg.js 等): 它一个口径 `Bun.stringWidth(text, {ambiguousIsNarrow: false})` 通吃两端, 外加 `\p{Emoji}/\p{Cn}` 码点强制按 2。能一刀切的关键不在宽度准, 而在渲染架构: ink 输出前**自己 wrap/裁剪每行到列宽以内**, 擦除按实际写出的物理行记账 —— 宽度误差只损失观感(折行点提前/行尾留白), 永不产生账外行, 帧不破。zany 的活动区是"拼接逻辑行 + 行数记账", 折行交给终端, 宽度必须与终端渲染分毫不差, 而两边终端口径相反且探测不到(字体 fallback 不反映在任何环境变量)。

**决策**(用户拍板, 2026-11-18): **不修**。scloud 场景能用, 残影不影响功能。若将来要修, 两条路: ① `.env` 开关(如 ZANY_AMBIGUOUS_WIDE=1)切 A 区口径含 box drawing + 边框画 w//2 个 ─, 一份二进制通吃两类终端, 10 行内改完; ② 学 claude 重构活动区渲染(自折行 + 物理行记账), 根治但大动。宽度口径的原则两边一致: 宁可高估(高估只费几格), 低估必破帧。

**规避**: scloud 终端字体切成纯英文等宽字体(Consolas/JetBrains Mono), ambiguous 字符回落半宽渲染, 残影消失 —— 反向验证了根因。

**附带发现(同日, 与 zany 无关)**: scloud web 终端下中文标点双写(一个变两个), 汉字/英文标点正常。实测 bash 提示符下同样双写 —— 是终端前端(xterm.js)对输入法直通键(中文标点不经 composition 缓冲)的 keydown+composition 双投递, 任何程序都会中。zany 读键是纯字节流解析, 收到即显示, 不背锅。规避: 中文标点改英文模式打, 或不在这终端打进文标点。

## 2026-11-30 execute 超时后挂死 540s 到用户 ctrl+c（超时收尸本身无界）

**现象**: agent 跑重启服务脚本(内部 Get-CimInstance 查进程)，`execute timeout=180` 超时后工具不返回，spinner 挂到 540s 用户按 ctrl+c；工具结果显示"用户按了 ctrl+c"而非超时，误导排查方向。脚本实际在僵死后继续跑完（服务已重启成功）。

**根因**: 超时路径 `taskkill /T /F` 杀掉 cmd 树成功，但 powershell 卡在不可警告的内核调用(WMI 停滞，同晚 R6016 线程创建失败佐证资源紧张)成了 taskkill 收不掉的僵屍，仍拄着 exec 管道；收尾的第二次 `p.communicate()` **无超时**，永久阻塞。同理成立的面还有：脚本自身拉起的常驻进程拄管道、`cmd start /b` 全量继承句柄等——进程死了≠管道关了。

**修复**: 收尾也限 5s(`communicate(timeout=5)`)，收不回就放弃并在超时文本标注"(输出管道未收回: 可能有常驻子进程仍持有管道)"，让模型下一步自查服务状态而不是无限等。复现/回归: `tests/test_exec_pipe_holder.py`(cmd `start /b` 孙进程拄管道 25s，旧代码陪葬 25s，新代码 ~8s 返回)。

**排查手记**: 管道拄住面验证过两则——① PowerShell `Start-Process` 不带 `-RedirectStandardOutput` 走 ShellExecuteEx，不继承句柄，不是泄漏源；② cmd 的 `start /b` 全量继承，是标准复现手段。另：Windows PID 会复用，"进程存在"不等于"还是当初那个进程"，确认身份要校验启动时间/命令行。

## 2026-12-21 execute 多行命令在 Windows 静默只执行首行（假阴性）

**现象**: 模型发多行 `python -c "...\n..."`，工具回 `(无输出)`、exit 0；把空结果读成"没匹配到"，grep 也因此假阴性。

**根因**: Windows 下 `shell=True` 落到 `cmd.exe /c`，cmd 对含换行的命令串只解析执行第一行，其余行**静默丢弃**（不报错、exit 0）。Linux 走 `/bin/sh -c` 多行合法，不受影响。`grep/head/ls` 报"不是内部或外部命令"是同一根因的另一面：包装器是 cmd 不是 bash。

**修复**: `run()` 入口 Windows 下检测 `\n`/`\r` 直接拒绝执行，回提示让模型单行化（`&&` 连接、python -c 用分号）或先落脚本文件再单行执行。回归: `tests/test_exec_tree.py::test_windows_rejects_multiline`。
