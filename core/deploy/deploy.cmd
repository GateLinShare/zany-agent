@echo off
rem zany 一键部署(Windows 原生版, 对应 deploy.sh): uv(缺则提示装) + uv sync + 全局命令 zany
rem 用法: 仓库根 cmd/PowerShell 跑 deploy.cmd (fresh clone 即可, python/依赖由 uv 管理)
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."
set "REPO=%CD%"

rem [0/3] 密钥: 运行时读 仓库根.env 优先, 缺则 ~/.zany/.env 兜底(与 deploy.sh 同口径)。
rem 缺时自 env.example 播种后继续部署 —— 部署本身不需要密钥, 填好密钥即可用
if not exist "%USERPROFILE%\.zany\.env" if not exist .env (
  if not exist "%USERPROFILE%\.zany" mkdir "%USERPROFILE%\.zany"
  copy /y env.example "%USERPROFILE%\.zany\.env" >nul
  echo [0/3] 已播种 %USERPROFILE%\.zany\.env(自 env.example, 需填 ANTHROPIC_* 密钥)
)

rem [1/3] uv: 没有就提示装(官方安装器, 落 %USERPROFILE%\.local\bin)
where uv >nul 2>nul
if errorlevel 1 (
  echo [1/3] 未找到 uv, 请先安装再重跑本脚本:
  echo   powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
  exit /b 1
)
echo [1/3] uv 已有

rem [2/3] 依赖: --all-extras(develop 有 feishu/browser extra, master extras 为空, 两分支同口径)
uv sync --all-extras
if errorlevel 1 exit /b 1

rem 浏览器内核: 浏览器属 develop 增量(master 无 core/plugins/browser.py, 跳过); 安装脚本走 Git Bash
if exist core\plugins\browser.py (
  echo [browser] 本分支有浏览器模块, 内核安装: Git Bash 里跑 bash install_browser.sh
) else (
  echo [browser] 本分支无浏览器模块, 跳过内核安装
)

rem [3/3] 全局命令: console-script exe(非 .cmd 批处理!)。cwd 即 agent 工作目录。
rem .cmd 会被 cmd 批处理层截获 ctrl+c 弹 "Terminate batch job (Y/N)?", exe 让 ctrl+c 直达进程;
rem uv trampoline 内嵌 venv python 绝对路径, 拷去任意 PATH 目录均可跑。
rem master 装 zany; develop 装 zany-dev(避免覆盖全局 zany 到 develop 代码)
set "CMD=zany"
for /f "delims=" %%b in ('git branch --show-current') do if /i "%%b"=="develop" set "CMD=zany-dev"
set "BIN=%USERPROFILE%\.local\bin"
if not exist "%BIN%" mkdir "%BIN%"
if not exist ".venv\Scripts\zany.exe" (
  echo [!] 未生成 .venv\Scripts\zany.exe, 检查 pyproject 的 [project.scripts] 后重跑 uv sync
  exit /b 1
)
copy /y ".venv\Scripts\zany.exe" "%BIN%\%CMD%.exe" >nul
del "%BIN%\%CMD%.cmd" 2>nul
echo [3/3] 全局命令: %BIN%\%CMD%.exe

echo.
echo 部署完成。用法(任意目录):
echo   %CMD%                    TUI
echo   %CMD% -p "..."           无头单次
echo   uv run eval/main.py [name]  评测
endlocal
