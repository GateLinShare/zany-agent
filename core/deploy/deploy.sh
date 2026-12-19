#!/usr/bin/env bash
# 非 bash 调用(sh/dash)转交 bash 重跑: 本脚本用 pipefail 等 bash 语法
[ -n "$BASH_VERSION" ] || exec bash "$0" "$@"
# zany 一键部署(非 docker): uv(缺则装) + uv sync + 全局命令 zany; 浏览器内核为可选件不随部署强制安装
# 用法: bash deploy.sh   (在 fresh clone 上即可跑, python/依赖均由 uv 管理)
set -euo pipefail

# Windows: Git Bash 里跑则转原生 deploy.cmd; WSL 会把环境装到 Linux 侧, 直接指路
case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*) exec cmd //c "$(cygpath -w "${0%.sh}.cmd")" ;;
esac
if uname -r | grep -qi microsoft; then
  echo "WSL 检测到: 本脚本会装 Linux 侧环境; Windows 原生请用 deploy.cmd"
  exit 1
fi

cd "$(dirname "$0")/../.."  # 脚本在 core/deploy/ 下, 仓库根在两级上
REPO=$(pwd)

# 0/4 .env: 运行时数据根(~/.zany)下缺 .env 时自 env.example 播种(填好密钥即可用)
if [ ! -f "$HOME/.zany/.env" ]; then
  mkdir -p "$HOME/.zany"
  cp env.example "$HOME/.zany/.env"
  echo "[0/4] 已播种 $HOME/.zany/.env(自 env.example, 需填 ANTHROPIC_* 密钥)"
fi

# 1/4 uv: 没有就装(官方安装器, 落 ~/.local/bin)
if command -v uv >/dev/null 2>&1; then
  echo "[1/4] uv 已有: $(command -v uv)"
else
  echo "[1/4] 安装 uv"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

# 2/4 依赖: --all-extras(develop 有 feishu/browser extra, master extras 为空=基座, 两分支同口径不会误卸)
echo "[2/4] uv sync --all-extras"
uv sync --all-extras

# 3/4 浏览器内核: 可选件, 部署不强制安装——没有浏览器模块/不想要浏览器时完全不碰 playwright;
# 已装过只提示状态。需要浏览器能力时手动跑: bash install_browser.sh
if [ ! -f core/plugins/browser.py ]; then
  echo "[3/4] 本分支无浏览器模块, 跳过"
elif ls .pw-browsers/chromium_headless_shell-1228/*/chrome-headless-shell >/dev/null 2>&1; then
  echo "[3/4] 浏览器内核已装"
else
  echo "[3/4] 浏览器内核未装(可选): 需要时手动跑 bash install_browser.sh"
fi

# 4/4 全局命令: 代码路径固定到本 checkout, 调用时的 cwd 即 agent 工作目录。
# master 装 zany; develop 装 zany-dev(避免 develop 上跑 deploy.sh 把全局 zany 覆盖到 develop 代码)
if git branch --show-current | grep -q '^develop$'; then
  CMD=zany-dev
else
  CMD=zany
fi
if [ -w /usr/local/bin ] || [ "$(id -u)" = 0 ]; then
  BIN=/usr/local/bin/$CMD
else
  BIN="$HOME/.local/bin/$CMD"
  mkdir -p "$HOME/.local/bin"
fi
# 与二进制部署(release/install.sh)互斥: 目标位上已有 frozen 二进制先移除(二进制不以 #! 开头)
if [ -f "$BIN" ] && [ "$(head -c 2 "$BIN")" != "#!" ]; then
  echo "检测到二进制版 $CMD(release/install.sh 装的), 移除后装源码版"
  rm -f "$BIN"
fi
cat > "$BIN" <<EOF
#!/usr/bin/env bash
# zany coding agent: 以当前目录为工作项目启动(cwd 即 workdir, AGENTS.md/文件工具/execute 全锚定它)
unset VIRTUAL_ENV  # 残留变量会让 uv run 每次警告
exec uv run --project $REPO python $REPO/core/tui.py "\$@"
EOF
chmod +x "$BIN"
echo "[4/4] 全局命令: $BIN"
[ "$BIN" = "$HOME/.local/bin/$CMD" ] && echo "  (确保 $HOME/.local/bin 在 PATH 里)"

echo
echo "部署完成。用法(任意目录):"
echo "  $CMD                   # TUI"
echo "  $CMD -p \"...\"          # 无头单次"
if grep -q 'feishu' pyproject.toml; then
  echo "  <仓库>/gateway/run.sh start # 飞书网关(需 .env 配 FEISHU_*)"
fi
echo "  uv run eval/main.py [name]  # 评测"
