#!/usr/bin/env python3
"""zany 交互 TUI(claude 式重构版) —— 原 Textual 全屏版在 legacy/tui_textual.py。

架构 = claude code/Ink 同款(它能在 Windows 跑的原因就这一条):
- 烙定区(baked): 定稿内容逐块 print 进终端原生滚动回带, 永不重绘 —— rich 渲染
  (markdown/工具行/用户消息条), 零光标操作, 任何终端都稳。
- 活动区(live): 屏幕底部一帧 = 流式预览尾 + spinner 行 + 输入框 + 工具条,
  每次变化整帧原地重绘(光标上移 N 行 + 清到底重写), 只用 CUU/ED/CHA 三种 ANSI。
- 单写者: 主循环独占全部终端输出; agent.stream 跑在 worker 线程只改共享状态,
  终端里永远不会有两股输出打架。

无头模式(-p)语义不变。

Usage:
    uv run core/tui.py                # 交互 TUI
    uv run core/tui.py -p "问题"      # 无头单次
    uv run core/tui.py -r [会话id]    # 恢复会话(不带 id = 最近一个)
"""

import json
import os
import queue
import re
import shutil
import sys
import threading
import time
from pathlib import Path

from rich.console import Console, Group
from rich.markdown import Markdown
from rich.text import Text

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 直接跑本文件时补仓库根, core 包可见
from core.agent import build_agent, text_of
from core.plugins import attach_plugins
from core.messages import user_content, est_tokens, result_text
from core.mcp_loader import config_stamp
from core.sessions import (
    list_sessions,
    load_session_data,
    new_session_file,
    project_dir,
    save_session,
)
from core.cron_jobs import start_scheduler
from core.goal import (
    GOAL_MAX_TURNS,
    attach_goal,
    continuation_prompt,
    detach_goal,
)
from core.subagent import backfill_text, TaskBoard

# ---- 渲染约定(与 tui.py 同源: hermes 盒子/折叠/token 三件套 + claude 配色) ----
REASONING_LINES = 3
RESUME_REPLAY = 20  # resume 回放尾部消息条数(上下文全量带回, 界面只重印尾部)
LIVE_REASONING_LINES = 3

from rich.style import Style
from rich.themes import DEFAULT as _RICH_DEFAULT_THEME

for _lvl in ("h1", "h2", "h3", "h4"):
    _RICH_DEFAULT_THEME.styles[f"markdown.{_lvl}"] = Style.parse("bold #e8e8e8")
# 正文亮一档(用户反馈 #d4d4d4 偏暗): markdown 段落/列表默认色走主题, 纯文本分支显式同色
_RICH_DEFAULT_THEME.styles["markdown.paragraph"] = Style.parse("#e8e8e8")
_RICH_DEFAULT_THEME.styles["markdown.item"] = Style.parse("#e8e8e8")


def fmt_tokens(n: int) -> str:
    n = int(n)
    if abs(n) < 1000:
        return str(n)
    for threshold, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if abs(n) >= threshold:
            v = abs(n) / threshold
            text = f"{v:.2f}" if v < 10 else f"{v:.1f}" if v < 100 else f"{v:.0f}"
            if "." in text:
                text = text.rstrip("0").rstrip(".")
            return f"{text}{suffix}"
    return f"{n:,}"


def ctx_bar(tin: int) -> str:
    ctx_max = int(os.environ.get("ANTHROPIC_CONTEXT_TOKENS", "200000"))
    pct = min(100, round(tin / ctx_max * 100)) if tin else 0
    style = "red" if pct >= 95 else "dark_orange" if pct > 80 else "yellow" if pct >= 50 else "green"
    filled = round(pct / 100 * 10)
    return f"[{style}]{'█' * filled}{'░' * (10 - filled)}[/] {fmt_tokens(tin)}/{fmt_tokens(ctx_max)} · {pct}%"


TOOL_VERB = {
    "ls": ("📂", "ls"), "read_file": ("📖", "read"), "write_file": ("✍️", "write"),
    "edit_file": ("🔧", "edit"), "execute": ("💻", "exec"), "task": ("⛓", "task"),
}

CMD_CLIP = 60
EXIT_WINDOW = 2.0  # ctrl+c 双击退出计时窗(秒)
PASTE_WINDOW = 0.02  # 无标记粘贴启发式: Enter 后此窗内还有输入在途 = 粘贴流(人手连击做不到 20ms)


def _clip(s: str, n: int = CMD_CLIP) -> str:
    if cells(s) <= n:
        return s
    while s and cells(s + "…") > n:
        s = s[:-1]
    return s + "…"


def _row_text(s: str) -> str:
    """进活动区帧 rows[] 的裸文本: 去控制字符、空白(含换行)压成单行。
    不变量: 帧的每一项必须恰占一个终端视觉行 —— 内嵌 \n 会被终端真折成多行,
    len(rows) 记账就低, 擦帧欠擦, 顶部残帧逐次漏进滚动区(2026-12-05 在途工具行
    刷屏根因; ambiguous 宽度/宽度来源/粘贴封顶是同病的其他病灶, 病根相同)。"""
    return " ".join("".join(c for c in s if ord(c) >= 32).split())


def _tool_detail(name: str, args: dict) -> str:
    """工具参数摘要: execute/task 取全文, 其余取路径(长则保尾)。一律单行化。"""
    if name == "execute":
        return _row_text(str(args.get("command", "")))
    if name == "task":
        return _row_text(str(args.get("prompt", "")))
    p = _row_text(str(args.get("path", "")))
    return ("..." + p[-32:]) if len(p) > 35 else p


def tool_line(name: str, args: dict, dur: float, output: str) -> str:
    from rich.markup import escape

    emoji, verb = TOOL_VERB.get(name, ("⚡", name))
    detail = _clip(escape(_tool_detail(name, args)))
    err = output.startswith("错误:")
    detail = f"[red]{escape(detail)}[/red]" if err else escape(detail)
    fail = "[red]× 失败[/red]" if err else ""  # × 而非 ✗: 同 ❯/✻, dingbat 区无字形
    durs = f"  [dim]{dur:.1f}s[/dim]" if dur else ""
    return f"[dim]┊[/] {emoji} {verb:<9} {detail}{durs}{fail}"


def _fold_thinking(think: str) -> str:
    lines = think.strip().splitlines()
    if len(lines) > REASONING_LINES:
        return "\n".join(lines[:REASONING_LINES]) + f"\n… 还有 {len(lines) - REASONING_LINES} 行 thinking"
    return think.strip()


SHOW_THINKING = os.environ.get("SHOW_THINKING", "0").lower() in ("1", "true", "yes", "on")

_MD_STRUCT = re.compile(r"^\s*(?:[#>|`]|```|[-*+ ]|\d+[.)])")


def _turn_renderable(think: str, body: str, fold: bool = False, md: bool = True):
    parts = []
    if think.strip() and SHOW_THINKING:
        collapsed = fold or bool(body.strip())
        n = max(1, len(think) // 3)
        parts.append(Text("⌐ ▼ Thinking", style="dark_khaki")
                     + Text(f" ~{n} tokens", style="dim dark_khaki"))
        content = _fold_thinking(think) if collapsed else think.strip()
        lines = content.splitlines()
        parts.append(Text(
            "\n".join(f"  ⌐ {lines[0]}" if i == 0 else f"    {l}"
                      for i, l in enumerate(lines)),
            style="dark_khaki italic"))
    if body.strip():
        lines = body.strip().splitlines()
        first, rest = lines[0], "\n".join(lines[1:])
        head = not (think.strip() and SHOW_THINKING)
        if _MD_STRUCT.match(first):
            if head:
                parts.append(Text("●", style="#e8e8e8"))
            parts.append(Markdown(body.strip()) if md else Text(body.strip(), style="#e8e8e8"))
        else:
            dot = Text("● ", style="#e8e8e8") if head else Text("")
            parts.append(dot + Text(first, style="#e8e8e8"))
            if rest:
                parts.append(Markdown(rest) if md else Text(rest, style="#e8e8e8"))
    return Group(*parts) if parts else Text("")


# ---- 终端底层: 原始读键 + 活动区 ANSI(手写, 不引库) ----
# POSIX: termios 关 ECHO/ICANON/ISIG(ctrl+c 进字节流, 语义自己做);
# Windows: msvcrt.getwch + SetConsoleMode 清 ENABLE_PROCESSED_INPUT + 开 stdout VT。
# VT 开不出来(老 conhost)→ 退行式(烙定区照常, 活动区关)。
ESC = "\x1b"
_SPINNER_VERBS = ("Deliberating", "Pondering", "Scheming", "Simmering",
                  "Noodling", "Herding", "Conjuring", "Brewing", "Vibing")
_SPIN_CHAR = "◆"  # 静态: 用户不要帧动画闪烁(存活感由秒数跳动兜底)

C_BORDER = "\x1b[90m"
C_PROMPT = "\x1b[95m"
C_DIM = "\x1b[90m"
C_TEXT = "\x1b[37m"
C_SPIN = "\x1b[93m"
C_WARN = "\x1b[33m"
C_RESET = "\x1b[0m"

# 落盘探针(ZANY_TUI_TRACE=路径 才开): 读键层每步写文件, 穿透 GUI 终端看冻结现场
_TRACE = os.environ.get("ZANY_TUI_TRACE")
_trace_f = None


def trace(msg: str) -> None:
    global _trace_f
    if not _TRACE:
        return
    if _trace_f is None:
        _trace_f = open(_TRACE, "a", encoding="utf-8", buffering=1)
    _trace_f.write(f"{time.monotonic():.3f} {msg}\n")

# 流通道(stdin 字节)的 VT 序列→键名, 长序在前(防 \x1b[ 提前命中吃掉完整序列)
_VT_SEQS = (("\x1b[200~", "PASTE_ON"), ("\x1b[201~", "PASTE_OFF"),
            ("\x1bOA", "UP"), ("\x1bOB", "DOWN"), ("\x1bOC", "RIGHT"), ("\x1bOD", "LEFT"),
            ("\x1bOH", "HOME"), ("\x1bOF", "END"),
            ("\x1b[A", "UP"), ("\x1b[B", "DOWN"), ("\x1b[C", "RIGHT"), ("\x1b[D", "LEFT"),
            ("\x1b[H", "HOME"), ("\x1b[F", "END"), ("\x1b[3~", "DEL"))
_CTRL_KEYS = {"\x01": "HOME", "\x05": "END", "\x0b": "KILL_END",
              "\x15": "KILL_BEG", "\x17": "KILL_WORD", "\x1a": "UNDO",
              "\x16": "PASTE_CLIP"}

# Windows 控制台输入记录: msvcrt.kbhit 对 FOCUS/MOUSE 记录不可靠, getwch 吞掉
# 非键记录后在 ReadConsoleInput 上无限阻塞(实测) —— 读键必须自己 Peek 过滤。
if sys.platform == "win32":
    import ctypes as _ct

    class _COORD(_ct.Structure):
        _fields_ = [("X", _ct.c_short), ("Y", _ct.c_short)]

    class _KEY_EVENT(_ct.Structure):
        _fields_ = [("bKeyDown", _ct.c_int), ("wRepeatCount", _ct.c_ushort),
                    ("wVirtualKeyCode", _ct.c_ushort), ("wVirtualScanCode", _ct.c_ushort),
                    ("UnicodeChar", _ct.c_wchar), ("dwControlKeyState", _ct.c_uint)]

    class _MOUSE_EVENT(_ct.Structure):
        _fields_ = [("dwMousePosition", _COORD), ("dwButtonState", _ct.c_uint),
                    ("dwControlKeyState", _ct.c_uint), ("dwEventFlags", _ct.c_uint)]

    class _FOCUS_EVENT(_ct.Structure):
        _fields_ = [("bSetFocus", _ct.c_int)]

    class _SMALL_RECT(_ct.Structure):
        _fields_ = [("Left", _ct.c_short), ("Top", _ct.c_short),
                    ("Right", _ct.c_short), ("Bottom", _ct.c_short)]

    class _CSBI(_ct.Structure):
        _fields_ = [("dwSize", _COORD), ("dwCursorPosition", _COORD),
                    ("wAttributes", _ct.c_ushort), ("srWindow", _SMALL_RECT),
                    ("dwMaximumWindowSize", _COORD)]

    class _EVENT_U(_ct.Union):
        _fields_ = [("KeyEvent", _KEY_EVENT), ("MouseEvent", _MOUSE_EVENT),
                    ("FocusEvent", _FOCUS_EVENT)]

    class _WIN_INPUT_RECORD(_ct.Structure):
        _fields_ = [("EventType", _ct.c_ushort), ("Event", _EVENT_U)]

    def _win_key_ready() -> bool | None:
        """输入缓冲里有没有可读的 key-down; 顺路把 FOCUS/MOUSE/SIZE 等非键记录丢掉。
        返回三态: True 有键 / False 无键(Peek 正常) / None 通道坏(句柄非 console,
        PyCharm New Terminal 实测: isatty 真 console 形态但键不进 buffer, 唯一退路是 stdin 流)。"""
        k32 = _ct.windll.kernel32
        h = k32.GetStdHandle(-10)
        rec = _WIN_INPUT_RECORD()
        n = _ct.c_uint32()
        while True:
            ok = k32.PeekConsoleInputW(h, _ct.byref(rec), 1, _ct.byref(n))
            if not ok:
                return None  # Peek 失败: 句柄非 console, 此通道永远收不到键
            if not n.value:
                return False  # buffer 空
            if rec.EventType == 0x1 and rec.Event.KeyEvent.bKeyDown:
                return True
            if not k32.ReadConsoleInputW(h, _ct.byref(rec), 1, _ct.byref(n)):
                return None
else:
    def _win_key_ready() -> bool:
        return False


def _win_console_cols() -> int:
    """CONOUT$ 实测列数; 拿不到返 0。stdout 被重定向成管道(PyCharm/ConPTY)时
    shutil/rich 从 stdout 拿不到宽, 用它垫 COLUMNS(终端宽度的唯一可靠来源)。"""
    if sys.platform != "win32":
        return 0
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    h = k32.CreateFileW("CONOUT$", 0xC0000000, 0x3, None, 3, 0, None)
    if not h:
        return 0
    csbi = _CSBI()
    ok = k32.GetConsoleScreenBufferInfo(h, ctypes.byref(csbi))
    k32.CloseHandle(h)
    return (csbi.srWindow.Right - csbi.srWindow.Left + 1) if ok else 0


_cols = _win_console_cols()
if _cols:
    os.environ["COLUMNS"] = str(_cols)


def cells(s: str) -> int:
    """显示宽。rich.cell_len 把 East Asian Ambiguous(— “ ” – ·)按半宽算, 中文终端
    (JetBrains/CJK 字体)按全宽画 → 帧行真实宽被低估 → 终端自行折行 → 帧高失配,
    擦帧欠擦, 每次重绘漏顶部残帧进滚动区(2026-11-16 忙时刷屏根因)。
    这里 A 区一律按 2 计: 低估破帧, 高估只费几格。例外: box drawing(U+2500-257F)
    各家终端恒窄(帧边框靠它, 必须按半宽), 其余 A 区仅影响超宽文本截断点, 无害。
    ZANY_AMBIGUOUS_WIDE=1(web 终端+中文字体, scloud xterm.js 实测破例): box drawing
    也被渲染成全角 → 对齐 claude-code 口径(ambiguousIsNarrow:false), A 区含 box
    drawing 全按 2; 边框行相应画 w//2 个 ─ 保持满宽。"""
    import unicodedata
    ambig_wide = os.environ.get("ZANY_AMBIGUOUS_WIDE", "") == "1"
    n = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        e = unicodedata.east_asian_width(ch)
        wide = e in ("W", "F") or (e == "A" and (ambig_wide or not 0x2500 <= ord(ch) <= 0x257F))
        n += 2 if wide else 1
    return n


def _term_width() -> int:
    """终端宽度: 问 stdin 这个 tty(与 setup() 的 VT 判定同源)。不走
    shutil.get_terminal_size —— 它先信 COLUMNS 环境变量、stdout 非终端时退
    固定值, 帧按错宽画 → 帧行被真终端二次折行 → 帧高失配 → 擦帧欠擦,
    忙时残帧每秒刷屏(2026-11-16 ambiguous 之后的二犯, 模拟器复现定位)。"""
    for f in (sys.stdin, getattr(sys, "__stdout__", None)):
        try:
            return os.get_terminal_size(f.fileno()).columns
        except Exception:
            continue
    return 100


def _split_width(s: str, width: int) -> list[str]:
    """按显示宽贪心折行(CJK 双宽), 空串返 [""]。输入区把逻辑行折成视觉行用。"""
    if s == "":
        return [""]
    rows: list[str] = []
    while cells(s) > width and width > 0:
        cut = width
        while cut > 1 and cells(s[:cut]) > width:
            cut -= 1
        rows.append(s[:cut])
        s = s[cut:]
    rows.append(s)
    return rows


class Term:
    """终端读写/原始模式/读键。键 = 单字符或控制名(UP/BS/CTRL_C/…)。"""

    def __init__(self, out=sys.stdout, inp=sys.stdin):
        self.out = out
        self.inp = inp
        self.vt = False
        self._raw_saved = None
        self._pend = b""
        self._is_win = sys.platform == "win32"
        self._in_broken = False   # console 输入通道坏(Peek 失败): 切 stdin 流读
        self._stream_q = None     # 流通道的 pump 队列(lazy 建)
        self._eof = False         # 流通道读到 EOF

    # ---- 生命周期 ----
    def setup(self) -> None:
        if not self.inp.isatty():
            return
        if self._is_win:
            self.vt = self._win_setup()
        else:
            self.vt = self._posix_setup()
        if self.vt:
            self.write(f"{ESC}[?2004h{ESC}[2 q")  # bracketed paste + 稳定方块光标(不闪)

    def teardown(self) -> None:
        if self.vt:
            self.write(f"{ESC}[?2004l{ESC}[?25h{ESC}[0 q")
        if self._raw_saved is not None:
            import termios
            try:
                termios.tcsetattr(self.inp.fileno(), termios.TCSADRAIN, self._raw_saved)
            except Exception:
                pass

    def _posix_setup(self) -> bool:
        import termios, tty
        fd = self.inp.fileno()
        self._raw_saved = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        attrs = termios.tcgetattr(fd)
        attrs[3] &= ~termios.ISIG  # cbreak 留着 ISIG, 显式关掉: ctrl+c 自己读
        # setcbreak 不动输入标志: ICRNL 会把 Enter 的 \r 翻成 \n, 必须关(实测踩过)
        attrs[0] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR)
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        return True

    def _win_setup(self) -> bool:
        """stdin 关 PROCESSED/LINE/ECHO(ctrl+c 走字节流); stdout 开 VT。
        console 存在性用 CONOUT$ 判, 不看 stdout 句柄 —— PyCharm/ConPTY 把 stdout
        重定向成管道(实测 GetFileType=3), 旧判定直接把完整 TUI 打成退行式,
        /resume 后方向键/回车/粘贴全无反应(2026-11-09 冻结根因)。"""
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.CreateFileW.restype = ctypes.c_void_p
            h = k32.CreateFileW("CONOUT$", 0xC0000000, 0x3, None, 3, 0, None)
            if not h:
                return False  # 真·无 console(IDE Run 窗口等)才退行式
            mode = ctypes.c_uint32()
            if k32.GetConsoleMode(h, ctypes.byref(mode)):
                k32.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            k32.CloseHandle(h)
            hin = k32.GetStdHandle(-10)
            m2 = ctypes.c_uint32()
            if k32.GetConsoleMode(hin, ctypes.byref(m2)):
                # 关 processed/line/echo + window/mouse: FOCUS/MOUSE 记录混进输入缓冲会让
                # getwch 吞掉后阻塞在 ReadConsoleInput(实测踩过), 从源头不生成
                k32.SetConsoleMode(hin, m2.value & ~0x0001 & ~0x0002 & ~0x0004 & ~0x0008 & ~0x0010)
            return True
        except Exception:
            return False

    # ---- 写 ----
    def write(self, s: str) -> None:
        self.out.write(s)
        self.out.flush()

    # ---- 读键 ----
    def read_key(self, timeout: float | None) -> str | None:
        if self._is_win:
            if not self._in_broken:
                k = self._read_key_win(timeout)
                if not self._in_broken:
                    trace(f"read_key -> {k!r}")
                    return k
                self._pend = b""  # console 通道坏, 残键丢弃, 转流通道
                trace("switch to stream channel")
            k = self._read_key_stream(timeout)
            trace(f"read_key(stream) -> {k!r}")
            return k
        import select
        while True:
            if self._pend:
                k = self._parse_posix()
                if k is not None:
                    return k
            r, _, _ = select.select([self.inp], [], [], timeout)
            if not r:
                # 只有孤立 ESC 时, 超时判定为单按 ESC
                if self._pend == b"\x1b":
                    self._pend = b""
                    return "ESC"
                return None
            data = os.read(self.inp.fileno(), 4096)
            if not data:
                return "CTRL_D"
            self._pend += data

    def more_input(self, window: float = PASTE_WINDOW) -> bool:
        """窗口内还有输入在途? 无标记粘贴启发式的判据(ink 同款):
        PyCharm 终端/ConPTY/conhost 不透传 bracketed paste(?2004h 白开), 粘贴
        只是高速字符流, 每行尾一个 \r; 人手不可能在 20ms 内接键 → Enter 后
        窗口内有键 = 粘贴流的一部分。_pend 有存货也算(整块已收进缓冲)。"""
        if self._pend:
            return True
        if self._is_win:
            if self._in_broken:
                item = self._stream_get(window)
                if item:
                    self._pend += item
                    return True
                return False
            end = time.monotonic() + window
            while time.monotonic() < end:
                if _win_key_ready() is True:
                    return True
                time.sleep(0.004)
            return False
        import select
        try:
            r, _, _ = select.select([self.inp], [], [], window)
            return bool(r)
        except (OSError, ValueError):  # 假终端/无 fileno: 按"无后续"处理
            return False

    def paste_clipboard(self) -> str:
        """Win 剪贴板文本。conhost 关 PROCESSED_INPUT 后 Ctrl+V 不再触发系统粘贴,
        键层把它读成 PASTE_CLIP, 由这里取文本回填(非 win 恒空)。"""
        if not self._is_win:
            return ""
        import ctypes
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        # 64 位下 HANDLE 是 8 字节, windll 默认 restype 是 32 位 int, 不设类型会截断句柄炸进程
        u32.OpenClipboard.argtypes = [ctypes.c_void_p]
        u32.GetClipboardData.argtypes = [ctypes.c_uint]
        u32.GetClipboardData.restype = ctypes.c_void_p
        k32.GlobalLock.argtypes = [ctypes.c_void_p]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        if not u32.IsClipboardFormatAvailable(13):  # CF_UNICODETEXT, 查格式无需打开
            return ""
        if not u32.OpenClipboard(None):
            return ""
        try:
            h = u32.GetClipboardData(13)
            if not h:
                return ""
            p = k32.GlobalLock(h)
            if not p:
                return ""
            try:
                return ctypes.c_wchar_p(p).value or ""
            finally:
                k32.GlobalUnlock(h)
        finally:
            u32.CloseClipboard()

    def _parse_posix(self) -> str | None:
        """_pend → 一个完整键; 不完整返回 None(等更多字节), 垃圾序列丢弃。"""
        p = self._pend
        if not p:
            return None
        b = p[0]
        if b == 0x1B:
            if len(p) < 2:
                import select
                r, _, _ = select.select([self.inp], [], [], 0.03)
                return None if r else ("ESC" if not r else None)  # 有后续字节: 等拼齐
            for pat, key in ((b"\x1b[A", "UP"), (b"\x1b[B", "DOWN"),
                             (b"\x1b[C", "RIGHT"), (b"\x1b[D", "LEFT"),
                             (b"\x1b[H", "HOME"), (b"\x1b[F", "END"),
                             (b"\x1bOH", "HOME"), (b"\x1bOF", "END"),
                             (b"\x1b[3~", "DEL"),
                             (b"\x1b[200~", "PASTE_ON"), (b"\x1b[201~", "PASTE_OFF")):
                if p.startswith(pat):
                    self._pend = p[len(pat):]
                    return key
            self._pend = b""  # 不认识的序列整体丢弃, 防卡死
            return None
        self._pend = p[1:]
        if b == 0x03:
            return "CTRL_C"
        if b == 0x04:
            return "CTRL_D"
        if b in (0x0D,):
            return "\r"
        if b in (0x7F, 0x08):
            return "BS"
        if b == 0x01:
            return "HOME"
        if b == 0x05:
            return "END"
        if b == 0x0B:
            return "KILL_END"
        if b == 0x15:
            return "KILL_BEG"
        if b == 0x17:
            return "KILL_WORD"
        if b == 0x1A:
            return "UNDO"
        if b == 0x0A:
            return "\n"
        if b == 0x09:
            return "\t"
        # utf-8 多字节
        if b < 0x80:
            return chr(b)
        n = 2 if b < 0xE0 else 3 if b < 0xF0 else 4
        if len(p) < n:
            self._pend = p  # 凑齐再解
            return None
        try:
            return p[:n].decode("utf-8")
        finally:
            self._pend = p[n:]

    def _read_key_win(self, timeout: float | None) -> str | None:
        """msvcrt 读键 → 与 _parse_posix 同一套符号名(CTRL_C/BS/UP/…)。
        _pend 复用为 str 缓冲(单进程只会走一条平台路径); 粘贴序列是整段注入,
        一次收齐缓冲里已有的字符再逐键出。等键用 _win_key_ready()(PeekConsoleInput
        只认 key-down): msvcrt.kbhit 对非键记录会误报, getwch 空吞非键记录后
        无限阻塞 → 主循环冻结(实测踩过)。"""
        import msvcrt
        if timeout is not None:
            end = time.monotonic() + timeout
            while not self._pend:
                k = _win_key_ready()
                if k is not False:
                    trace(f"peek={k!r}")
                if k is None:
                    self._in_broken = True  # 此通道永远收不到键, read_key 会切流
                    return None
                if k:
                    break
                if time.monotonic() >= end:
                    return None
                time.sleep(0.02)
        if not self._pend:
            self._pend = msvcrt.getwch()
            while _win_key_ready() is True:  # 粘贴/快速连打: 突发内字符一次收进缓冲
                self._pend += msvcrt.getwch()
        trace(f"raw={self._pend!r}")
        p = self._pend
        c = p[0]
        if c in ("\x00", "\xe0"):  # 扩展键: 两段 getwch(ConPTY 是 \x00 前缀, 老 console 是 \xe0)
            if len(p) < 2:
                # 第二段在同一条 KEY_EVENT 里, 卡在 getwch 内部缓存 —— 必须
                # 当场补取(不阻塞); 若留给下圈, 下圈 _pend 非空跳过 getwch → 死锁
                self._pend = p + msvcrt.getwch()
                p = self._pend
            self._pend = p[2:]
            return {"H": "UP", "P": "DOWN", "K": "LEFT", "M": "RIGHT",
                    "G": "HOME", "O": "END", "S": "DEL"}.get(p[1], "")
        if c == "\x1b":
            # bracketed paste 标记(Windows Terminal/ConPTY 认 ?2004h); ponytail:
            # 标记分片到达超 50ms 宽限就弃, 退化为逐行粘贴
            deadline = time.monotonic() + 0.05
            while len(p) < 6 and "\x1b[200~\x1b[201~".find(p) >= 0:  # 还是标记前缀: 等
                if _win_key_ready():
                    self._pend += msvcrt.getwch()
                    p = self._pend
                elif time.monotonic() >= deadline:
                    break
                else:
                    time.sleep(0.005)
            if p.startswith("\x1b[200~"):
                self._pend = p[6:]
                return "PASTE_ON"
            if p.startswith("\x1b[201~"):
                self._pend = p[6:]
                return "PASTE_OFF"
            if p == "\x1b":
                self._pend = ""
                return "ESC"  # 孤按 ESC(picker 取消键), 不再静默丢弃
            # ponytail: 不解析 VT 序列(\x1b[A 等) —— ConPTY/PyCharm 方向键走 \x00
            # 两段扩展键(实测), VT 形态是当初错误归因; 不认识的序列连余量整体丢弃
            self._pend = ""
            return ""
        self._pend = p[1:]
        if c == "\x03":
            return "CTRL_C"
        if c == "\x04":
            return "CTRL_D"
        if c in ("\x08", "\x7f"):
            return "BS"
        # ctrl 系编辑键与 POSIX _parse_posix 同表(ctrl+z 撤销/ctrl+a/e/k/u/w)
        return _CTRL_KEYS.get(c, c)

    # ---- 流通道: console 输入坏时的退路 ----
    def _stream_pump(self) -> None:
        """后台线程阻塞读 stdin 字节 → 队列。Windows select 不支持管道, 想无阻塞
        读流只能这样(PyCharm New Terminal: console buffer 收不到键, 键从 stdin 进)。"""
        import queue as _q
        import threading as _th
        self._stream_q = _q.Queue()

        def work() -> None:
            while True:
                try:
                    b = os.read(0, 4096)
                except OSError:
                    b = b""
                self._stream_q.put(b)
                if not b:
                    time.sleep(0.05)  # EOF: 别忙转

        _th.Thread(target=work, daemon=True).start()

    def _stream_get(self, timeout: float) -> bytes | None:
        if self._stream_q is None:
            return None
        try:
            return self._stream_q.get(timeout=timeout)
        except Exception:
            return None

    def _stream_key(self) -> str | None:
        """_pend(bytes) → 一个键; 不完整返回 None(等下一批)。与 msvcrt 路径同一套键名。"""
        p = self._pend
        for seq, key in _VT_SEQS:
            sb = seq.encode("ascii")
            if p.startswith(sb):
                self._pend = p[len(sb):]
                return key
        if len(p) <= 6 and any(sb.startswith(p) for sb in
                               (s.encode("ascii") for s, _ in _VT_SEQS)):
            return None  # 序列不完整: 凑齐再解
        b = p[0]
        self._pend = p = p[1:]
        if b == 0x03:
            return "CTRL_C"
        if b == 0x04:
            return "CTRL_D"
        if b == 0x0d:
            return "\r"
        if b == 0x0a:
            return "\n"
        if b in (0x7f, 0x08):
            return "BS"
        if b < 0x80:
            return _CTRL_KEYS.get(chr(b), chr(b))
        n = 2 if b < 0xE0 else 3 if b < 0xF0 else 4
        if len(p) < n - 1:  # p 是首字节之后的字节; 多字节被读边界切开: 凑齐再解
            self._pend = bytes([b]) + p
            return None
        try:
            return (bytes([b]) + p[:n - 1]).decode("utf-8")
        except UnicodeDecodeError:
            return ""  # 坏字节丢
        finally:
            self._pend = p[n - 1:]

    def _read_key_stream(self, timeout: float | None) -> str | None:
        if self._stream_q is None:
            self._stream_pump()
        wait = 0.2 if timeout is None else max(timeout, 0.02)
        while True:
            if self._pend:
                k = self._stream_key()
                if k is not None:
                    return k
                if not self._pend and self._eof:
                    return "CTRL_D"
                # 不完整序列/utf-8 被切开: 继续收下一批
            item = self._stream_get(wait)
            if item is None:
                if self._pend == b"\x1b":
                    self._pend = b""
                    return "ESC"  # 孤按 ESC 超时判定(POSIX 同款)
                if self._pend:
                    self._pend = b""  # 不完整序列超时丢弃, 防残尾变字符
                return None
            if not item:
                self._eof = True
                if not self._pend:
                    return "CTRL_D"
                continue
            self._pend += item


# ---- 输入编辑器(多行, claude 最小键位集) ----
class Editor:
    """lines[] 多行缓冲 + cy/cx 光标。UP/DOWN/CTRL_C/CTRL_D 由 TUI 层截获。"""

    # 粘贴折叠阈值(claude code 同款): 换行 >2 或单段 >800 字符 → 存映射,
    # 输入框只留 [Pasted text #N +X lines] 占位符, 提交时 expand() 还原
    PASTE_MAX_NEWLINES = 2
    PASTE_MAX_CHARS = 800

    def __init__(self):
        self.lines = [""]
        self.cy = 0
        self.cx = 0
        self.pasting = False
        self.pastes: dict[int, str] = {}  # 占位符 id → 粘贴原文
        self._paste_id = 0
        self._paste_buf = ""
        self._undo: list[tuple[list[str], int, int]] = []
        self._last_kind = ""  # 连续同类编辑(连打/连删)合并为一个撤销批次

    def _snap(self, kind: str = "") -> None:
        # kind 空 = 必起新批(粘贴/换行/删除词等单发动作)
        if kind and kind == self._last_kind:
            return
        self._last_kind = kind
        self._undo.append((list(self.lines), self.cy, self.cx))
        if len(self._undo) > 100:
            self._undo.pop(0)

    def text(self) -> str:
        return "\n".join(self.lines)

    def clear(self) -> None:
        self.lines = [""]
        self.cy = self.cx = 0
        self._undo.clear()
        self._last_kind = ""

    def set_text(self, s: str) -> None:
        self.clear()
        self.insert(s)

    def insert(self, s: str) -> None:
        if not s:
            return
        s = s.replace("\r\n", "\n").replace("\r", "\n")  # 粘帖含 \r 的行尾归一
        parts = s.split("\n")
        for i, part in enumerate(parts):
            line = self.lines[self.cy]
            self.lines[self.cy] = line[:self.cx] + part + line[self.cx:]
            self.cx += len(part)
            if i < len(parts) - 1:  # 中间换行: 落新行
                self.lines.insert(self.cy + 1, "")
                self.cy += 1
                self.cx = 0

    def insert_paste(self, s: str) -> None:
        """粘贴入口: 小粘贴原样插入, 大粘贴折叠成占位符(内容存 self.pastes)。"""
        s = s.replace("\r\n", "\n").replace("\r", "\n")
        n = s.count("\n")
        if n > self.PASTE_MAX_NEWLINES or len(s) > self.PASTE_MAX_CHARS:
            self._paste_id += 1
            self.pastes[self._paste_id] = s
            # ponytail: 占位符被手工删/改后映射条目成孤儿, 几 KB 不清
            label = (f"[Pasted text #{self._paste_id} +{n} lines]" if n
                     else f"[Pasted text #{self._paste_id}]")
            self.insert(label)
        else:
            self.insert(s)

    def expand(self, text: str) -> str:
        """提交前展开: 占位符替换回粘贴原文(函数替换防内容里反斜杠被吃)。"""
        for pid, content in self.pastes.items():
            text = re.sub(
                rf"\[Pasted text #{pid}(?: \+\d+ lines)?\]",
                lambda m, c=content: c, text)
        return text

    def handle(self, key: str) -> None:
        if key == "PASTE_ON":
            self.pasting = True
            self._snap()
            return
        if key == "PASTE_OFF":
            self.pasting = False
            buf, self._paste_buf = self._paste_buf, ""
            if buf:
                self.insert_paste(buf)
            return
        if self.pasting:
            if len(key) == 1 or (key and key[0] not in "\x1b"):
                self._paste_buf += key  # 先攒, PASTE_OFF 时统一定夺折叠/展开
            return
        if key == "\r":
            line = self.lines[self.cy]
            if line.endswith("\\"):  # claude 同款: 行尾反斜杠 = 软换行
                self._snap()
                self.lines[self.cy] = line[:-1]
                self.lines.insert(self.cy + 1, "")
                self.cy += 1
                self.cx = 0
            else:
                self._snap()
                self.insert("\n")
            return
        if key == "BS":
            self._snap("bs")
            line = self.lines[self.cy]
            if self.cx > 0:
                self.lines[self.cy] = line[:self.cx - 1] + line[self.cx:]
                self.cx -= 1
            elif self.cy > 0:
                self.cx = len(self.lines[self.cy - 1])
                self.lines[self.cy - 1] += line
                self.lines.pop(self.cy)
                self.cy -= 1
            return
        if key == "DEL":
            self._snap("del")
            line = self.lines[self.cy]
            if self.cx < len(line):
                self.lines[self.cy] = line[:self.cx] + line[self.cx + 1:]
            elif self.cy < len(self.lines) - 1:
                self.lines[self.cy] += self.lines.pop(self.cy + 1)
            return
        if key == "LEFT":
            if self.cx > 0:
                self.cx -= 1
            elif self.cy > 0:
                self.cy -= 1
                self.cx = len(self.lines[self.cy])
            return
        if key == "RIGHT":
            if self.cx < len(self.lines[self.cy]):
                self.cx += 1
            elif self.cy < len(self.lines) - 1:
                self.cy += 1
                self.cx = 0
            return
        if key == "HOME":
            self.cx = 0
            return
        if key == "END":
            self.cx = len(self.lines[self.cy])
            return
        if key == "KILL_END":
            self._snap()
            self.lines[self.cy] = self.lines[self.cy][:self.cx]
            return
        if key == "KILL_BEG":
            self._snap()
            self.lines[self.cy] = self.lines[self.cy][self.cx:]
            self.cx = 0
            return
        if key == "KILL_WORD":
            self._snap()
            line = self.lines[self.cy]
            head = line[:self.cx].rstrip()
            keep = head.rpartition(" ")[0]
            tail = line[self.cx:]
            joiner = " " if keep and tail else ""
            self.lines[self.cy] = keep + joiner + tail
            self.cx = len(keep) + len(joiner)
            return
        if key == "UNDO":
            if self._undo:
                self.lines, self.cy, self.cx = self._undo.pop()
                self._last_kind = ""
            return
        if len(key) == 1 and key.isprintable():
            self._snap("ins")
            self.insert(key)


# ---- claude 式 TUI ----
class ZanyTui:
    def __init__(self, workdir: str, resume_id: str | None = None, agent=None,
                 term: Term | None = None, console: Console | None = None):
        self.workdir = workdir
        self.agent = agent or build_agent(workdir, with_mcp=False)  # MCP 后台补, 界面秒起
        # 后台子代理任务簿(core/subagent.py): 与 task 工具闭包共享同一引用,
        # 回合间隙把完成结果回填成 user 消息唤醒主对话(Orca 信箱语义)
        self.task_board = getattr(self.agent, "task_board", None)
        self.state = {"messages": [], "marks": [], "goal": None, "title": None}
        self._sess_lock = threading.Lock()  # 轮末落盘 / 标题线程回写互斥, 防旧快照覆盖新消息
        self._turn_ok = False
        self.mcp_stamp = config_stamp()
        self.sess_path = None
        self.resume_id = resume_id
        self.term = term or Term()
        self.console = console or Console(width=_term_width())
        self.busy = False
        self._exit_pending = 0.0
        self._interrupt_pending = False
        self._last_cc = 0.0  # conpty ctrl+c 双投递去重(原 tui 同款坑)
        self._queued_text: str | None = None
        self.wakeup: "queue.Queue[str]" = queue.Queue()  # cron 唤醒
        self._bg: "queue.Queue" = queue.Queue()          # 后台线程 → 主循环
        self.ed = Editor()
        self.hist: list[str] = []
        self.hist_idx = -1
        self.hist_draft = ""
        self._frame_rows = 0
        self._park_down = 0  # 光标定位进输入框后, 回到帧底空行需下移的行数(擦帧凭它归位)
        self._last_rows: list[str] | None = None  # 上帧内容: 忙时 10Hz 醒, 没变就不重写
        self._last_cur: tuple[int, int] | None = None  # 光标逻辑位同帧一起跳过: 帧同位不同也要重定位
        self._dirty = True
        self._turn_t0 = None
        self._verb = 0
        self._last_tin = 0
        self._out_chars = 0  # 流式输出字符数(worker 写, spinner 估算 token 用)
        self._pending_pick: list | None = None  # /resume 编号选择态
        self._pick_idx = 0  # picker 高亮行(legacy 弹层同交互: ↑↓ 选, 回车恢复, esc 取消)
        # 活动段共享状态(worker 写 / 主循环读)
        self._seg = {"think": "", "text": ""}
        self._inflight: dict[str, tuple] = {}  # 在途工具 id -> (name, args), 活动区实时显示
        self._seg_lock = threading.Lock()
        self._q: "queue.Queue[tuple]" = queue.Queue()
        self._th: threading.Thread | None = None
        self._np: str | None = None   # 无标记粘贴收集缓冲(None=非收集态)
        self._np_t = 0.0              # 收集态最后收键时刻(超时放回用)

    # ---- 启动/收摊 ----
    def start(self) -> None:
        self.term.setup()
        from rich.panel import Panel
        from rich.box import ROUNDED

        tip = Text.assemble(
            ("◆ Welcome to zany\n", "bold khaki1"),
            (f"工作目录: {self.workdir} · tools: {', '.join(self.agent.tools)}\n", "khaki1"),
            ("/new 新对话 · /resume 恢复 · /goal 持续目标\n", "khaki1"),
            ("ctrl+c 打断/退出 · ctrl+z 撤销输入 · exit 退出", "khaki1"),
        )
        self.console.print(Panel(tip, box=ROUNDED, border_style="khaki1", padding=(0, 1)))
        self.console.print()
        if self.resume_id is not None:
            if self.resume_id:
                path = project_dir(self.workdir) / f"{self.resume_id}.json"
                if not path.exists():
                    self.console.print(f"[red]会话 {self.resume_id} 不存在(仅列本工作目录的会话)[/red]")
                    path = None
            else:
                picks = list_sessions(self.workdir)
                path = picks[0][0] if picks else None
                if not picks:
                    self.console.print("[dim]~/.zany/sessions/ 下没有历史会话[/dim]")
            if path and path.exists():
                self.do_resume(path)
        threading.Thread(target=self._mcp_worker, daemon=True).start()
        start_scheduler(lambda name, prompt: self.wakeup.put(prompt))

    def stop(self) -> None:
        self._erase_frame()  # 退出不留活动区残帧
        self.term.teardown()
        if self.state["messages"] and self.sess_path is not None:
            print(f"(继续对话: zany -r {self.sess_path.stem})", file=sys.stderr)

    def _mcp_worker(self) -> None:
        from core.mcp_loader import failed_servers, load_mcp_tools
        for _ in range(6):
            try:
                tools = load_mcp_tools()
            except Exception:
                tools = []
            if tools:
                added = self.agent.add_tools(tools)
                if added:
                    self._bg.put(("line", f"[dim](MCP 工具就绪: {', '.join(added)})[/dim]"))
            if not failed_servers():
                return
            time.sleep(60)

    # ---- 烙定区打印(仅主循环调用; 打印前擦掉活动区) ----
    def _erase_seq(self) -> str:
        """擦活动区的 ANSI 序列(只拼不写)。_render_frame 会把它和帧体并进
        同一次 write —— 拆开写经 SSH 会落进不同 TCP 段, 终端画出"擦空→重写"
        中间态(远端终端逐键闪烁的根因; 本地终端无延迟合并渲染看不出来)。"""
        if self.term.vt and self._frame_rows:
            # 光标可能停在上帧定位的输入行内: 先下移回帧底(用记录值, 不依赖当前 ed 状态),
            # 再上移帧高擦除。直接 ESC[{R}A 会从输入行起算 → 每次重绘净上浮一行(啃掉烙定区)。
            return f"{ESC}[{self._park_down}B\r{ESC}[{self._frame_rows}A{ESC}[J"
        return ""

    def _erase_frame(self) -> None:
        seq = self._erase_seq()
        if seq:
            self.term.write(seq)
        self._frame_rows = 0
        self._park_down = 0
        self._last_rows = None
        self._last_cur = None

    def log_write(self, text: str) -> None:
        self._erase_frame()
        self.console.print(text)

    def log_render(self, renderable) -> None:
        self._erase_frame()
        self.console.print(Text())  # 块间空行
        self.console.print(renderable)

    def chat_line(self, who: str, text: str) -> None:
        self._erase_frame()
        if who == "user":
            self.console.print(Text())
            self.console.print(Text(text, style="#e8e8e8 on grey27"))
        else:
            self.console.print(Text(text, justify="left", style="#e8e8e8"))

    # ---- 活动区整帧重绘 ----
    def _wrap_tail(self, s: str, width: int, max_rows: int) -> list[str]:
        """尾部 max_rows 视觉行(超宽折行, CJK 按双宽); 源太长只取尾部防 O(n²)。"""
        s = "".join(c for c in s if ord(c) >= 32 or c == "\t")  # 模型输出别往终端塞控制序列
        s = s[-(max_rows * width * 2 + 100):]
        rows: list[str] = []
        for line in s.splitlines() or [""]:
            line = line.expandtabs(4)
            while cells(line) > width and width > 0:
                cut = width
                while cut > 1 and cells(line[:cut]) > width:
                    cut -= 1
                rows.append(line[:cut])
                line = line[cut:]
            rows.append(line)
        return rows[-max_rows:]

    def _render_frame(self) -> None:
        w = _term_width()
        rows: list[str] = []
        with self._seg_lock:
            think, text = self._seg["think"], self._seg["text"]
        if self.busy:
            src = text if text.strip() else (think if SHOW_THINKING else "")
            if src.strip():
                style = C_TEXT if text.strip() else C_DIM
                rows += [f"{style}{r}{C_RESET}" for r in self._wrap_tail(src, w - 2, 6)]
        if self.busy and self._turn_t0 is not None:
            fr = _SPIN_CHAR
            verb = _SPINNER_VERBS[self._verb]
            secs = int(time.monotonic() - self._turn_t0)
            toks = fmt_tokens(max(1, self._out_chars // 3))
            with self._seg_lock:  # 在途工具快照: claude 语义, 工具开始即显示
                inflight = list(self._inflight.values())
            for name, args in inflight:  # 每在途工具一行, 参数吃到行宽(claude 同款)
                emoji, verb = TOOL_VERB.get(name, ("⚡", name))
                rows.append(f"{C_DIM}┊ {fr} {emoji} {verb} {_clip(_tool_detail(name, args), max(20, w - 22))}{C_RESET}")
            rows.append(f"{C_SPIN}{fr}{C_RESET} {C_DIM}{verb}… (ctrl+c 打断 · ~{toks} tok · {secs}s){C_RESET}")
        # 会话选择列表(legacy 弹层替身): 高亮行品红, 其余默认亮色
        if self._pending_pick is not None:
            for i, (_f, ts, snippet, n) in enumerate(self._pending_pick):
                one = _row_text(snippet)  # 摘要可能含换行/控制符, 帧按行计数会被撑爆
                cur = i == self._pick_idx
                mark = f"{C_PROMPT}>{C_RESET} " if cur else "  "
                style = C_PROMPT if cur else C_TEXT
                rows.append(f"{mark}{style}{i + 1}. {ts}  ({n} 条)  {one}{C_RESET}")
            rows.append(f"{C_DIM}↑↓ 选择 · 回车恢复 · esc 取消{C_RESET}")
        # 输入区: 上下两条线无侧边(claude 同款), 逻辑行按宽折成视觉行
        # ambiguous-wide 终端下 ─ 渲染 2 格, 画 w//2 个保持满宽
        # 末列不顶满: 整宽行在立即换行型终端会被折成两行, 帧高失配又欠擦
        border = "─" * ((w // 2 if os.environ.get("ZANY_AMBIGUOUS_WIDE", "") == "1" else w) - 1)
        chunks_per_line = [_split_width(l, w - 2) for l in self.ed.lines]
        cur_line_vis = _split_width(self.ed.lines[self.ed.cy][:self.ed.cx], w - 2)
        rows.append(f"{C_BORDER}{border}{C_RESET}")
        # 输入区视觉行封顶: 无标记粘贴(PyCharm/conhost)整段原文进编辑器, 帧高超过
        # 终端高度后每键重绘必滚屏 —— 输入框狂闪的根因。只画含光标的尾部窗口
        # (claude 同款), 光标定位按窗口内实画行数重算。
        # ponytail: 预算 14 行按空闲态留给上下边框/工具条/忙区; 忙区在途工具行很多仍可能超
        cap = max(3, shutil.get_terminal_size((100, 24)).lines - 14)
        vis: list[str] = []
        for li, chunks in enumerate(chunks_per_line):
            for ci, chunk in enumerate(chunks):
                mark = f"{C_TEXT}>{C_RESET} " if (li == 0 and ci == 0) else "  "
                vis.append(f"{mark}{chunk}{C_RESET}")
        cur_row = sum(len(c) for c in chunks_per_line[:self.ed.cy]) + len(cur_line_vis) - 1
        start = max(0, min(len(vis) - cap, cur_row))
        end = min(len(vis), start + cap)
        if start:
            rows.append(f"{C_DIM}… 上略 {start} 行{C_RESET}")
        rows += vis[start:end]
        rows.append(f"{C_BORDER}{border}{C_RESET}")
        # 工具条
        if self._exit_pending and time.monotonic() - self._exit_pending <= EXIT_WINDOW:
            hint = f"{C_WARN}» 再按一次 ctrl+c 退出{C_RESET}"
        elif self.busy:
            hint = f"{C_WARN}» 运行中 · ctrl+c 打断{C_RESET}"
        else:
            hint = f"{C_DIM}» /new /resume /goal · exit 退出{C_RESET}"
        ctx_max = int(os.environ.get("ANTHROPIC_CONTEXT_TOKENS", "200000"))
        pct = min(100, round(self._last_tin / ctx_max * 100)) if self._last_tin else 0
        cc = "\x1b[31m" if pct >= 95 else "\x1b[33m" if pct >= 50 else "\x1b[32m"
        filled = round(pct / 100 * 10)
        tin_bar = f"{cc}{'█' * filled}{'░' * (10 - filled)}{C_RESET} {C_DIM}{fmt_tokens(self._last_tin)}/{fmt_tokens(ctx_max)} · {pct}%{C_RESET}"
        rows.append(f" {hint}{C_DIM} · {tin_bar}{C_RESET}")
        # 重绘。两层防闪(远端/低配终端, MobaXterm 实测):
        # 1) 内容没变就不写 —— 忙时主循环 10Hz 醒, 只有秒数/tok 变了才值得重画;
        # 2) 要写就把 擦+帧体+光标落位 并成一次 write(单 flush, SSH 不拆包),
        #    光标藏→画→落位→显, 不让终端看到中间态; ?2026 同步更新让支持的
        #    终端(VTE/kitty/新 PuTTY 系)整帧原子呈现, 不支持的当未知序列忽略。
        if rows == self._last_rows and (self.ed.cy, self.ed.cx) == self._last_cur \
                and self._frame_rows:
            return
        self._last_rows = rows
        self._last_cur = (self.ed.cy, self.ed.cx)
        erase = self._erase_seq()
        self._frame_rows = len(rows)
        body = "\n".join(rows) + "\n"
        if self.term.vt:
            # 光标逻辑位(cy,cx) → 视觉行: 贪心折行对前缀一致, 用前缀折行数定位
            row_in = len(cur_line_vis) - 1
            up = end - 1 - cur_row + 3  # 窗口内光标下方编辑行 + 底边线 + 工具条 + 帧尾空行
            col = 2 + cells(cur_line_vis[-1])  # "> " 前缀 2 格
            self._park_down = up  # 下次擦帧先原路下移回来, 防重绘整体上浮
            self.term.write(
                f"{ESC}[?2026h{ESC}[?25l" + erase + body
                + f"{ESC}[{up}A{ESC}[{col + 1}G{ESC}[?25h{ESC}[?2026l")
        else:
            self.term.write(erase + body)

    # ---- 键处理 ----
    def _on_key(self, key: str) -> None:
        trace(f"on_key {key!r}")
        if key == "CTRL_C":
            now = time.monotonic()
            if now - self._last_cc < 0.1:
                return  # conpty 同击双投递去重
            self._last_cc = now
            if self.busy:
                if self._exit_pending and now - self._exit_pending <= EXIT_WINDOW:
                    raise SystemExit(0)
                self._exit_pending = now
                if not self._interrupt_pending:
                    self._interrupt_pending = True
                    self.agent.interrupt("用户按了 ctrl+c")
                    self._q.put(("line", "[dim]⚡ 打断请求已发出(再按一次 ctrl+c 退出)…[/dim]"))
                return
            if self.ed.text() or self._pending_pick is not None:
                self.ed.clear()
                self._pending_pick = None
                self._pick_idx = 0
                self._dirty = True
                return
            if self._exit_pending and now - self._exit_pending <= EXIT_WINDOW:
                raise SystemExit(0)
            self._exit_pending = now
            self._dirty = True
            return
        self._exit_pending = 0.0
        # 无标记粘贴收集: PyCharm/ConPTY 不透传 bracketed paste(探针实测纯字符流,
        # 整块 <1ms 到齐 + 末尾孤立 \r 晚 ~100ms), 逐键直插会让粘贴末尾的换行把
        # 整段直接提交出去且永不折叠。改成整段先攒, 流断了统一定夺折叠/展开,
        # 语义对齐 bracketed paste(粘完停住等回车)
        if self._np is not None:
            if len(key) == 1 and (key.isprintable() or key == "\t"):
                self._np += key
                self._np_t = time.monotonic()
                return
            if key not in ("\r", "\n"):
                self._np_flush()  # 控制键混入: 内容放回编辑器, 该键继续走正常分支
        elif (len(key) == 1 and (key.isprintable() or key == "\t")
                and self._pending_pick is None and self.term.more_input()):
            self._np = key  # 窗口内还有后续键 = 高速注入开始; 人手两键进不了这个窗口
            self._np_t = time.monotonic()
            return
        if key == "CTRL_D":
            if not self.busy and not self.ed.text():
                raise SystemExit(0)
            return
        if key in ("UP", "DOWN"):
            if self._pending_pick is not None:  # picker 态: ↑↓ 移高亮, 不走历史导航
                n = len(self._pending_pick)
                self._pick_idx = (self._pick_idx + (1 if key == "DOWN" else -1)) % n
            else:
                self._nav(key)
            self._dirty = True
            return
        if key == "ESC" and self._pending_pick is not None:
            self._pending_pick = None  # picker 取消
            self._dirty = True
            return
        if key == "PASTE_CLIP":  # conhost 关 processed input 后 ctrl+v 走这里取剪贴板
            t = self.term.paste_clipboard()
            if t:
                self.ed.handle("PASTE_ON")
                self.ed.insert_paste(t)  # 与 bracketed paste 同一折叠判定
                self.ed.handle("PASTE_OFF")
                self._dirty = True
            return
        if key in ("\r", "\n"):  # \n 兼底: 没关掉 ICRNL 的环境 Enter 会变 \n
            if self.ed.pasting:
                self.ed.handle(key)  # 粘贴内的换行, 不提交
                self._dirty = True
                return
            if self._np is not None:  # 收集态: \r/\n 是流的一部分, 原样攒(\r\n 由 insert_paste 归一)
                self._np += key
                if self.term.more_input():
                    self._np_t = time.monotonic()
                    return
                self._np_flush()  # 流断(\r 后无后续): 折叠定夺, 不提交
                return
            if self._pending_pick is None and self.term.more_input():
                # 无标记粘贴以换行开头(首行是空行): 同样开收集, 见 _on_key 顶部
                self._np = key
                self._np_t = time.monotonic()
                return
            if self.ed.lines[self.ed.cy].endswith("\\"):
                self.ed.handle("\r")  # 行尾反斜杠 = 软换行(claude 同款), 不提交
                self._dirty = True
                return
            t = self.ed.expand(self.ed.text()).strip()  # 占位符还原成粘贴原文
            self.ed.clear()
            self.hist_idx = -1
            if self._pending_pick is not None:
                picks, self._pending_pick = self._pending_pick, None
                self.do_resume(picks[self._pick_idx][0])
                self._dirty = True
                return
            if not t:
                self._dirty = True
                return
            if t.lower() in ("exit", "quit"):
                raise SystemExit(0)
            if self.busy:
                # claude/hermes 同款: 忙时回车 = 打断当前轮 + 文本排下一轮(steer)
                if not self._interrupt_pending:
                    self._interrupt_pending = True
                    self.agent.interrupt("用户按了 ctrl+c")
                    self._q.put(("line", "[dim]⚡ 已请求打断, 这条排下一轮[/dim]"))
                self._queued_text = (self._queued_text + "\n" + t) if self._queued_text else t
                self._dirty = True
                return
            self.hist.insert(0, t)
            self._dirty = True
            self._submit(t)
            return
        self.ed.handle(key)
        self._dirty = True

    def _np_flush(self) -> None:
        """无标记粘贴流结束: 整段走折叠判定(与 bracketed/clipboard 同一入口);
        不自动提交, 等用户回车 —— 粘贴末尾的孤立换行不再把整段直接发出去。"""
        buf, self._np = self._np, None
        trace(f"np_flush {len(buf or '')} chars")
        if buf:
            self.ed.handle("PASTE_ON")
            self.ed.insert_paste(buf)
            self.ed.handle("PASTE_OFF")
            self._dirty = True

    def _nav(self, key: str) -> None:
        ed = self.ed
        # 多行缓冲先走行间移动, 顶/底边缘才是历史
        if key == "UP" and ed.cy > 0:
            ed.cy -= 1
            ed.cx = min(ed.cx, len(ed.lines[ed.cy]))
            return
        if key == "DOWN" and ed.cy < len(ed.lines) - 1:
            ed.cy += 1
            ed.cx = min(ed.cx, len(ed.lines[ed.cy]))
            return
        if not self.hist:
            return
        if key == "UP":
            if self.hist_idx == -1:
                self.hist_draft = ed.text()
                self.hist_idx = 0
            elif self.hist_idx < len(self.hist) - 1:
                self.hist_idx += 1
            else:
                return
        else:
            if self.hist_idx == -1:
                return
            self.hist_idx -= 1
            if self.hist_idx < 0:
                ed.set_text(self.hist_draft)
                self.hist_idx = -1
                return
        ed.set_text(self.hist[self.hist_idx])

    # ---- 主循环 ----
    def run(self) -> None:
        self.start()
        if not self.term.vt:
            self._run_plain()  # 管道 stdin / 老 conhost 无 VT: 烙定区照常 + cooked input()
            return
        self._render_frame()
        try:
            while True:
                key = self.term.read_key(0.1 if self.busy else 0.2)
                self._drain_bg()
                self._drain_q()  # 轮内的工具行/分段定稿要即时上屏, 不能憋到轮末
                if key:
                    self._on_key(key)
                elif self._np is not None and time.monotonic() - self._np_t > 0.1:
                    self._np_flush()  # 流尾无换行的粘贴(短文本/IME 串): 静默超时放回
                if self.busy and self._th is not None and not self._th.is_alive():
                    self._finish_turn()
                elif not self.busy and self._task_backfill():
                    pass  # 空闲期后台任务完成: 回填唤醒主对话(事件驱动, 不轮询模型)
                if self._dirty or self.busy:
                    self._render_frame()
                    self._dirty = False
        except (SystemExit, KeyboardInterrupt):
            pass
        finally:
            self.stop()

    def _run_plain(self) -> None:
        """无 VT 退行式: 不画框、不玩光标, input() 接行; 忙时排水队列到轮末。
        ponytail: cooked input() 接不住多行粘贴(终端行缓冲逐行喂), 多行粘贴在
        此模式仍会逐行提交; 现代终端(WT/PyCharm)都能开 VT 走上面的启发式。"""
        import signal as _s

        def _int(sig, frm):
            self.agent.interrupt("用户打断")
            _s.signal(_s.SIGINT, _s.SIG_DFL)  # 再按直接退出

        try:
            while True:
                try:
                    text = input(f"{C_TEXT}> {C_RESET}").strip()
                except EOFError:
                    break
                except KeyboardInterrupt:
                    print()
                    continue
                if not text:
                    continue
                try:
                    if text.lower() in ("exit", "quit"):
                        break
                    self._submit(text)
                    if self._pending_pick is not None:
                        try:
                            num = input("编号> ").strip()
                        except (EOFError, KeyboardInterrupt):
                            num = ""
                        picks, self._pending_pick = self._pending_pick, None
                        if num.isdigit() and 1 <= int(num) <= len(picks):
                            self.do_resume(picks[int(num) - 1][0])
                        continue
                    if self.busy:
                        _s.signal(_s.SIGINT, _int)
                        while True:
                            while self.busy and self._th is not None and self._th.is_alive():
                                self._drain_q()
                                self._drain_bg()
                                time.sleep(0.1)
                            self._drain_q()
                            self._finish_turn()
                            if not self.busy:
                                break  # turn_finished 可能链式 goal/cron 续跑, 追到停为止
                        _s.signal(_s.SIGINT, _s.SIG_DFL)
                except SystemExit:
                    break
        finally:
            self.stop()

    def _drain_bg(self) -> None:
        while True:
            try:
                kind, payload = self._bg.get_nowait()
            except queue.Empty:
                return
            if kind == "line":
                self.log_write(payload)

    def _drain_q(self) -> None:
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                return
            kind = item[0]
            if kind == "line":
                self.log_write(item[1])
            elif kind == "render":
                self.log_render(item[1])
            elif kind == "usage":
                self._last_tin = item[1]

    # ---- 一轮对话 ----
    def _submit(self, text: str) -> None:
        if text.lower() in ("/resume", "/r"):
            if self.busy:
                self.log_write("[dim]当前轮还在跑, 先 ctrl+c 打断再 /resume[/dim]")
                return
            picks = self.resume_picker()
            if picks:
                self._pending_pick = picks
            return
        if text.lower() in ("/new", "/n"):
            if self.busy:
                self.log_write("[dim]当前轮还在跑, 先 ctrl+c 打断再 /new[/dim]")
                return
            self.new_chat()
            return
        if text.lower().startswith("/title"):
            arg = text[6:].strip()
            if not arg:
                cur = self.state.get("title")
                self.log_write(f"[dim]标题: {cur or '(无, /title <名字> 设置)'}[/dim]")
                return
            self.state["title"] = arg[:60]
            if self.sess_path is not None:
                with self._sess_lock:
                    save_session(self.sess_path, self.state["messages"], self.agent.usage,
                                 self.state["marks"], self.workdir, goal=self.state.get("goal"),
                                 title=self.state["title"], archive=self.agent.archive,
                                 plugin_state=self.agent.plugin_state,
                                 tasks=self.task_board.snapshot() if self.task_board else None)
            self.log_write(f"[cyan]📝 已命名: {self.state['title']}[/cyan]")
            return
        if text.lower().startswith("/goal"):
            self.handle_goal(text[5:].strip())
            return
        self.chat_line("user", text)
        self.run_turn(text)

    def run_turn(self, text: str) -> None:
        self._turn_ok = False
        self.busy = True
        self._turn_t0 = time.monotonic()
        self._verb = hash(text) % len(_SPINNER_VERBS)
        self._out_chars = 0
        with self._seg_lock:
            self._seg = {"think": "", "text": ""}
        # mcp_servers.json 变了 → 重建 agent(与原 tui 同款)
        if config_stamp() != self.mcp_stamp:
            self.mcp_stamp = config_stamp()
            try:
                self.agent = build_agent(self.workdir, task_board=self.task_board)  # 任务簿跨重建存活
                self.agent.session_path = self.sess_path  # 重建后接回会话指路
                if self.state["goal"]:
                    attach_goal(self.agent, self.state["goal"])
                self._q.put(("line", "[dim](检测到 mcp_servers.json 变更, 已重载 MCP 工具)[/dim]"))
            except Exception as e:
                self._q.put(("line", f"[dim](MCP 重载失败, 沿用旧配置: {e})[/dim]"))
        msgs = self.state["messages"] + [{"role": "user", "content": user_content(text)}]
        self._th = threading.Thread(target=self._turn_worker, args=(msgs,), daemon=True)
        self._th.start()

    def _turn_worker(self, msgs: list[dict]) -> None:
        """worker 线程: 只改 _seg 与 _q, 不碰终端(单写者原则)。"""
        q = self._q
        with self._seg_lock:
            self._inflight.clear()  # 上轮异常中断的残留在途记录不跨轮
        think_buf = text_buf = ""
        tool_t0 = {}
        think_t0 = think_last = None
        n_tools = 0

        def flush_seg() -> None:
            nonlocal think_buf, text_buf
            if (think_buf.strip() and SHOW_THINKING) or text_buf.strip():
                q.put(("render", _turn_renderable(think_buf, text_buf, fold=True)))
                think_buf, text_buf = "", ""

        try:
            for ev in self.agent.stream(msgs):
                kind = ev[0]
                if kind == "thinking":
                    now = time.monotonic()
                    think_t0 = think_t0 or now
                    think_last = now
                    think_buf += ev[1]
                elif kind == "text":
                    text_buf += ev[1]
                    self._out_chars = len(text_buf)
                elif kind == "tool_start":
                    tool_t0[ev[1]] = time.monotonic()
                    with self._seg_lock:
                        self._inflight[ev[1]] = (ev[2], ev[3] or {})
                elif kind == "tool_result":
                    flush_seg()
                    n_tools += 1
                    _, _id, name, input_json, output = ev
                    with self._seg_lock:
                        self._inflight.pop(_id, None)
                    dur = time.monotonic() - tool_t0.pop(_id, time.monotonic())
                    try:
                        args = json.loads(input_json)
                    except json.JSONDecodeError:
                        args = {}
                    q.put(("line", tool_line(name, args, dur, output)))
                elif kind == "usage":
                    q.put(("usage", ev[1]))
                elif kind == "compact":
                    q.put(("line", f"[dim]🗜 上下文压缩: {fmt_tokens(ev[1])} → ~{fmt_tokens(ev[2])} tokens[/dim]"))
                elif kind == "shed":
                    q.put(("line", f"[dim]🧹 清理旧工具输出 {ev[1]} 条 → ~{fmt_tokens(ev[2])} tokens[/dim]"))
                elif kind == "interrupted":
                    q.put(("line", f"[yellow]⚡ 已打断: {ev[1]}[/yellow]"))
                elif kind == "compact_error":
                    q.put(("line", f"[dim](自动压缩已停用: {ev[1]})[/dim]"))
                elif kind == "empty_retry":
                    q.put(("line", f"[yellow]⚠ 模型返回空回复，重试 {ev[1]}/3[/yellow]"))
                elif kind == "empty_giveup":
                    q.put(("line", f"[yellow]✕ {ev[1]}[/yellow]"))
                elif kind == "turn_limit":
                    q.put(("line", f"[yellow]■ 已达最大轮数 {ev[1]}, 本轮中止(继续发消息可接着干)[/yellow]"))
                with self._seg_lock:
                    self._seg = {"think": think_buf, "text": text_buf}
            self.state["messages"] = msgs
            self._turn_ok = True
        except Exception as e:
            flush_seg()
            q.put(("line", f"[red]对话出错: {e}[/red]"))
            return
        # 落盘 + marks(与原 tui 同口径)
        self.state["marks"].append({
            "at": len(self.state["messages"]),
            "thought": (max(1, round(think_last - think_t0)) if think_t0 is not None else None),
            "tools": n_tools,
        })
        if self.sess_path is None:
            self.sess_path = new_session_file(self.workdir)
            self.agent.session_path = self.sess_path  # 压缩摘要指路用
        try:
            with self._sess_lock:
                save_session(self.sess_path, self.state["messages"], self.agent.usage,
                             self.state["marks"], self.workdir, goal=self.state["goal"],
                             title=self.state.get("title"), archive=self.agent.archive,
                             plugin_state=self.agent.plugin_state,
                             tasks=self.task_board.snapshot() if self.task_board else None)
        except Exception as e:
            q.put(("line", f"[dim](会话保存失败: {e})[/dim]"))
        self._maybe_auto_title()
        flush_seg()
        marks = []
        if think_t0 is not None:
            marks.append(f"Thought for {max(1, round(think_last - think_t0))}s")
        if n_tools:
            marks.append(f"ran {n_tools} tool call{'s' if n_tools > 1 else ''}")
        if marks:
            q.put(("line", f"[dim]{', '.join(marks)}[/dim]"))

    def _finish_turn(self) -> None:
        self._drain_q()
        self.busy = False
        self._turn_t0 = None
        self._interrupt_pending = False
        with self._seg_lock:
            self._seg = {"think": "", "text": ""}
        self._last_tin = self.agent.usage.get("last_in") or self._last_tin
        self._dirty = True
        self.turn_finished()

    def _task_backfill(self) -> bool:
        """已完成的子代理任务回填成 user 消息唤醒主对话(Orca 信箱回填语义)。
        返回是否触发了续跑。优先级: 排队用户文本 > task 回填 > cron > goal。"""
        if not self.task_board:
            return False
        done = self.task_board.uncollected()
        if not done:
            return False
        self.task_board.mark_collected([it["id"] for it in done])
        icon = {"done": "📥", "failed": "⚠", "blocked": "⏸", "interrupted": "⚡"}
        for it in done:
            self.log_write(f"{icon.get(it['status'], '📥')} [cyan]{it['id']}[/cyan] "
                           f"{it['status']}: {it['title']}")
        self.run_turn(backfill_text(done))
        return True

    def turn_finished(self) -> None:
        """忙时插话(steer) > task 回填 > cron 唤醒 > goal 续跑。"""
        if self._queued_text:
            queued, self._queued_text = self._queued_text, None
            self.chat_line("user", queued)
            self.run_turn(queued)
            return
        if self._task_backfill():
            return
        while not self.wakeup.empty():
            prompt = self.wakeup.get()
            self.log_write("[bold cyan]⏰ [定时任务触发][/bold cyan]")
            self.run_turn(prompt)
            return
        g = self.state["goal"]
        if g and g["status"] == "active" and self._turn_ok:
            if g["turns_used"] >= g["max_turns"]:
                g["status"] = "paused"
                self.log_write(f"[yellow]🎯 goal 预算用完({g['max_turns']} 轮), 已暂停 — /goal resume 继续, /goal off 放弃[/yellow]")
            else:
                g["turns_used"] += 1
                self.log_write(f"[bold cyan]🎯 [goal 续跑 {g['turns_used']}/{g['max_turns']}][/bold cyan]")
                self.run_turn(continuation_prompt(g))

    # ---- /new / /resume / /goal ----
    def handle_goal(self, arg: str) -> None:
        """goal 设置并立即开跑; /goal 查看; /goal resume 恢复; /goal off 清除。"""
        g = self.state["goal"]
        if not arg:
            if g:
                self.log_write(f"[cyan]🎯 goal[{g['status']}] 第 {g['turns_used']}/{g['max_turns']} 轮: {g['objective']}[/cyan]")
            else:
                self.log_write("[dim]用法: /goal <目标> · /goal resume · /goal off[/dim]")
            return
        if arg == "off":
            if g:
                detach_goal(self.agent)
                self.state["goal"] = None
                self.log_write("[dim]🎯 goal 已清除(状态史见会话)[/dim]")
            else:
                self.log_write("[dim]当前没有 goal[/dim]")
            return
        if arg == "resume":
            if g and g["status"] in ("paused", "blocked"):
                g["status"] = "active"
                g["turns_used"] = 0  # 重新给满预算
                self.log_write(f"[cyan]🎯 goal 已恢复, 预算重置为 {g['max_turns']} 轮: {g['objective']}[/cyan]")
            else:
                self.log_write("[dim]没有可恢复的 paused/blocked goal[/dim]")
            return
        if self.busy:
            self.log_write("[dim]当前轮还在跑, 等它结束再设 goal[/dim]")
            return
        if g:
            detach_goal(self.agent)  # 覆盖旧 goal
        self.state["goal"] = {
            "objective": arg,
            "status": "active",
            "turns_used": 1,
            "max_turns": GOAL_MAX_TURNS,
        }
        attach_goal(self.agent, self.state["goal"])
        self.log_write(f"[cyan]🎯 goal 已设定(预算 {GOAL_MAX_TURNS} 轮, /goal off 取消): {arg}[/cyan]")
        self.chat_line("user", f"/goal {arg}")
        self.run_turn(continuation_prompt(self.state["goal"]))

    def new_chat(self) -> None:
        self.state["messages"] = []
        self.state["marks"] = []
        self.state["title"] = None
        if self.state["goal"]:
            detach_goal(self.agent)
        self.state["goal"] = None
        self.sess_path = None
        if self.task_board:
            self.task_board.load([])  # 新对话清任务簿(running 线程的 finish 找不到 id 自动丢弃)
        self.agent.session_path = None  # 旧会话文件的 archive 不再指路
        self.agent.usage = {"input": 0, "output": 0, "calls": 0}
        self.agent._last_prompt_tokens = None
        self.agent.archive = []  # 新对话不背上一场的压缩原文档案
        self.agent.plugin_state = {}  # 游标等随会话状态一并清零
        attach_plugins(self.agent)  # archive 清零后重建插件基线(否则旧游标大于新长度, 压缩不再留痕)
        self._last_tin = 0
        self._erase_frame()
        self.console.print("[dim](新对话, 下轮落盘另起新会话)[/dim]")
        self._dirty = True

    def do_resume(self, path) -> None:
        trace(f"resume {path.name} begin, {len(self.state['messages']) if isinstance(self.state, dict) else '?'} msgs")
        t0 = time.monotonic()
        data = load_session_data(path)
        self.state["messages"] = data["messages"]
        self.state["marks"] = data.get("marks", []) or []
        self.state["title"] = data.get("title")
        self.agent.archive = data.get("archive") or []  # 压缩原文档案接回(旧文件无此键)
        self.agent.plugin_state = data.get("plugin_state") or {}  # 插件随会话状态捡回
        attach_plugins(self.agent)  # archive/plugin_state 在 build_agent 后才接回, 重跑 attach 重建基线
        g = data.get("goal")
        self.state["goal"] = g
        if self.task_board:
            self.task_board.load(data.get("tasks") or [])  # 任务簿捡回; running→interrupted 不回填
            stale = [it for it in self.task_board.snapshot() if it["status"] == "interrupted"]
            if stale:
                self.log_write(f"[yellow]⚠ {len(stale)} 个后台任务随上次进程中断(task_1...), 可 retry_of 重派[/yellow]")
        if g:
            attach_goal(self.agent, g)
            self.log_write(f"[cyan]🎯 goal 恢复[{g['status']}] 第 {g['turns_used']}/{g['max_turns']} 轮: {g['objective']}[/cyan]")
        self.sess_path = path
        self.agent.session_path = path  # 压缩摘要指路用
        if data.get("usage"):
            self.agent.restore(data["usage"])
        tin = self.agent.usage.get("last_in") or est_tokens(
            [{"role": "system", "content": self.agent._system()}] + self.state["messages"])
        self._last_tin = tin
        self.log_write(f"[dim]已恢复 {path.stem} · {len(self.state['messages'])} 条消息 · 回放最近 {min(RESUME_REPLAY, len(self.state['messages']))} 条:[/dim]")
        marks_by_at = {m["at"]: m for m in self.state["marks"]}
        msgs = self.state["messages"]
        tool_uses_by_id: dict = {}
        for m in msgs:  # 全量收集 tool_use 供配对, 只回放尾部窗口
            content = m.get("content")
            if m["role"] == "assistant" and isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        tool_uses_by_id[b["id"]] = (b.get("name", "?"), b.get("input", {}))

        def _marks_at(at: int) -> None:
            mk = marks_by_at.get(at)
            if mk:
                parts = []
                if mk.get("thought"):
                    parts.append(f"Thought for {mk['thought']}s")
                if mk.get("tools"):
                    parts.append(f"ran {mk['tools']} tool call{'s' if mk['tools'] > 1 else ''}")
                if parts:
                    self.log_write(f"[dim]{', '.join(parts)}[/dim]")

        start = max(0, len(msgs) - RESUME_REPLAY)
        for idx, m in enumerate(msgs[start:], start):
            content = m.get("content")
            is_tool_result = isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
            if is_tool_result:
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        name, args = tool_uses_by_id.get(b.get("tool_use_id"), ("?", {}))
                        self.log_write(tool_line(name, args, 0.0, result_text(b.get("content", ""))))
                _marks_at(idx + 1)
            elif m["role"] == "user":
                self.chat_line("user", text_of(m).strip())
            elif m["role"] == "assistant":
                th = "".join(
                    b.get("thinking", "") for b in (content or [])
                    if isinstance(b, dict) and b.get("type") == "thinking"
                ) if isinstance(content, list) else ""
                t = text_of(m).strip()
                if (th and SHOW_THINKING) or t:
                    self.log_render(_turn_renderable(th, t, fold=True))
                    _marks_at(idx + 1)
        trace(f"resume done in {time.monotonic() - t0:.2f}s")

    # ---- 会话标题: 首轮后异步生成(hermes/codex 同款: 已有标题不覆盖, 失败静默), /title 手动改 ----
    @staticmethod
    def _clean_title(raw: str) -> str:
        t = raw.strip().splitlines()[0].strip().strip("\"'“”‘’「」『』").rstrip(".。！!？?").strip("\"'“”‘’「」『』")
        t = re.sub(r"^(title|标题)\s*[:：]\s*", "", t, flags=re.I)
        return t[:40]

    def _maybe_auto_title(self) -> None:
        """前两次交换窗口内, 后台线程起 3-7 词标题; 失败静默(纯 UI 增强)。"""
        if self.state.get("title") or self.sess_path is None:
            return
        if getattr(self.agent, "model", None) is None:  # 假 agent(测试)不起真调用
            return
        if sum(1 for m in self.state["messages"] if m.get("role") == "user") > 2:
            return

        def work() -> None:
            try:
                from core.model import ChatModel
                u = next((text_of(m) for m in self.state["messages"] if m.get("role") == "user"), "")[:500]
                a = next((text_of(m) for m in reversed(self.state["messages"])
                          if m.get("role") == "assistant"), "")[:300]
                if not u.strip():
                    return
                raw = ChatModel(os.environ["ANTHROPIC_MODEL"], max_tokens=64).complete(
                    "",
                    f"给这段对话起一个 3-7 个词的标题, 用用户使用的语言。\n"
                    f"只输出标题本身: 不要引号、不要句号、不要前缀。\n\n用户: {u}\n\n助手: {a}")
                title = self._clean_title(raw)
                if not title:
                    return
                with self._sess_lock:
                    if not self.state.get("title"):  # 手动 /title 先到则让位
                        self.state["title"] = title
                        save_session(self.sess_path, self.state["messages"], self.agent.usage,
                                     self.state["marks"], self.workdir, goal=self.state.get("goal"),
                                     title=title, archive=self.agent.archive,
                                     plugin_state=self.agent.plugin_state,
                                     tasks=self.task_board.snapshot() if self.task_board else None)
            except Exception:
                pass  # ponytail: 标题纯 UI 增强, 失败静默; hermes 会报错上屏, 我们不值当

        threading.Thread(target=work, daemon=True).start()

    def resume_picker(self) -> list | None:
        picks = list_sessions(self.workdir)
        if not picks:
            self.log_write("[dim]本工作目录还没有历史会话[/dim]")
            return None
        if not self.term.vt:  # 退行式没有活动区, 列表照旧打印 + 编号选择
            from rich.markup import escape

            for i, (_f, ts, snippet, n) in enumerate(picks, 1):
                self.console.print(f"  [cyan]{i}[/]. {ts}  ({n} 条)  {escape(snippet)}")
            self.console.print("[dim]输入编号选会话, 空回车取消[/dim]")
            self._dirty = True
            return picks
        self._pick_idx = 0  # VT: 列表画进活动区帧里, 键位在 _on_key 分派
        self._dirty = True
        return picks


# ---- 无头模式(与 tui.py 同语义) ----
def _headless(argv: list[str]) -> None:
    prompt_parts: list[str] = []
    resume_id: str | None = None
    i = 0
    while i < len(argv):
        if argv[i] in ("--resume", "-r"):
            if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                resume_id = argv[i + 1]
                i += 2
            else:
                resume_id = ""
                i += 1
        else:
            prompt_parts.append(argv[i])
            i += 1
    prompt = " ".join(prompt_parts).strip() or sys.stdin.read().strip()
    if not prompt:
        raise SystemExit("无头模式需要 prompt: -p \"问题\" 或 stdin 传入")
    agent = build_agent(os.getcwd())
    workdir = os.getcwd()
    messages = []
    sess_path = None
    if resume_id is not None:
        if resume_id:
            sess_path = project_dir(workdir) / f"{resume_id}.json"
        else:
            files = sorted(project_dir(workdir).glob("*.json"))
            if not files:
                raise SystemExit("本工作目录没有历史会话")
            sess_path = files[-1]
        if sess_path.exists():
            data = load_session_data(sess_path)
            messages = data["messages"]
            agent.archive = data.get("archive") or []
            agent.plugin_state = data.get("plugin_state") or {}
            attach_plugins(agent)  # archive/plugin_state 在 build_agent 后才接回, 重跑 attach 重建基线
            if data.get("usage"):
                agent.restore(data["usage"])
            print(f"(接着会话 {sess_path.stem}, 已有 {len(messages)} 条)", file=sys.stderr)
        else:
            print(f"(新会话 {sess_path.stem})", file=sys.stderr)
    messages = messages + [{"role": "user", "content": prompt}]
    if sess_path is None:  # 新会话先定路径: 压缩摘要要指路"原文在本会话文件"
        sess_path = new_session_file(workdir)
    agent.session_path = sess_path
    import signal as _sig

    def _sigint(signum, frame):
        agent.interrupt("用户打断")
        _sig.signal(_sig.SIGINT, _sig.SIG_DFL)

    _sig.signal(_sig.SIGINT, _sigint)
    agent.invoke(messages)
    # 后台子代理续跑(Orca 信箱语义): 主轮结束后等任务收工, 回填唤醒接着跑, 到没有未决任务为止。
    # ponytail: 无头模式没有空闲事件循环, 用轮询 join; 会话中断时 running 任务落盘可 resume 重派。
    while not agent.was_interrupted:
        board = getattr(agent, "task_board", None)
        if board is None:
            break
        while board.running():
            time.sleep(0.2)
        done = board.uncollected()
        if not done:
            break
        board.mark_collected([it["id"] for it in done])
        for it in done:
            print(f"({it['id']} {it['status']}: {it['title']})", file=sys.stderr)
        messages.append({"role": "user", "content": backfill_text(done)})
        agent.invoke(messages)
    if agent.was_interrupted:
        print("(已打断, 以上是收到的部分内容)", file=sys.stderr)
    print(text_of(messages[-1]))
    save_session(sess_path, messages, agent.usage, workdir=workdir, archive=agent.archive,
                 plugin_state=agent.plugin_state,
                 tasks=getattr(agent, "task_board", None) and agent.task_board.snapshot())
    u = agent.usage
    print(f"(tokens: in {u['input']:,} / out {u['output']:,}, {u['calls']} calls)", file=sys.stderr)
    print(f"(session: {sess_path.stem})", file=sys.stderr)


def main() -> None:
    if sys.platform == "win32":
        # stdout 被重定向成管道(PyCharm/ConPTY)时编码退回 locale(GBK), rich 框线/中文直接崩
        for s in (sys.stdout, sys.stderr):
            try:
                if (s.encoding or "").lower() not in ("utf-8", "utf8"):
                    s.reconfigure(encoding="utf-8")
            except Exception:
                pass
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print('用法: tui.py [-r <会话id>] | [-p "任务"]')
        return
    if len(sys.argv) > 1 and sys.argv[1] == "-p":
        _headless(sys.argv[2:])
        return
    argv = sys.argv[1:]
    resume_id = None
    if argv and argv[0] in ("--resume", "-r"):
        resume_id = argv[1] if len(argv) > 1 else ""
    ZanyTui(os.getcwd(), resume_id).run()


if __name__ == "__main__":
    main()
