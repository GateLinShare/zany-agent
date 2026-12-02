# eval/terminal-bench4 — Terminal-Bench 4.0 跑分方案

Terminal-Bench 4.0（66 题，Stanford/Laude，Harbor Hub 口径）的本地跑分配方。
0.1.x 的老链路见同目录 `../terminal-bench/`（tb harness + 86 题旧口径，保留不动）。

## 与本地 0.1.x 的差异

| | 0.1.x（现跑） | 4.0 |
|---|---|---|
| harness | `tb` CLI（terminal-bench 0.2.x） | **Harbor**（`uv tool install harbor`，另一套 CLI） |
| 数据集 | git 分支 `dataset/terminal-bench-core/v0.1.x`，86 题 | 语义化版本发布，4.0.0=66 题；github 仓 tag `v4.0.0` 的 `tasks/` 即源（HF `harborframework/terminal-bench@4.0.0` 同物） |
| 任务格式 | `task.yaml` + `docker-compose.yaml`，两个公共 base 镜像 | `task.toml` + `environment/Dockerfile` + `tests/Dockerfile`，每题自带环境定义 |
| 资源 | 基本不限（我们自己加 test-timeout） | 每题标定 CPU/内存/时限（Anthropic infrastructure-noise 方法论），agent 超时平铺 8h，**不要覆盖** |
| 题面 | 通用运维/构建 | 软件/ML/科学/运维/安全/硬件/媒体，多为领域真题（Coq、Freecad、UEFI、WAL/MVCC、vllm/sglang…），无 0.1.x 的 qemu/kernel 编译重题 |
| 版本 | 冻结 beta | 连续基准+语义版本（4.1.0=66 题 2026-11-03，榜单口径随版本走） |

## 怎么跑

### 0. 环境准备（新增 harness，不动 0.1.x 的 tb）

```bash
uv tool install harbor            # harbor CLI，与 tb 并存
# 网络走代理：harbor 拉 Hub/HF 数据集、任务镜像 build 期 clone/pip 都吃环境变量
export HTTPS_PROXY=socks5://127.0.0.1:10808 HTTP_PROXY=socks5://127.0.0.1:10808
```

### 1. 数据集（clone tag，口径可复现，沿用 /tmp 模式）

```bash
git clone --depth 1 -b v4.0.0 https://github.com/harbor-framework/terminal-bench /tmp/tb4-dataset
# 想刷最新补丁版改 -b v4.1.0；榜单对齐用 4.0.0
```

### 2. oracle 冒烟（先验判分链路，官方口径 oracle×5 全题；本地先抽样）

```bash
harbor run -p /tmp/tb4-dataset/tasks --agent oracle \
  -o /tmp/tb4-runs --n-concurrent 2 --task-id html-js-filter interleaved-vigenere
```

- 任务镜像每题本地 build，`FROM` 多为 docker hub 公共基础镜像：hub 直连不通就先 `docker pull docker.1ms.run/<base>` 再 retag 回原名（build 查本地缓存即命中，0.1.x 同套路）。
- build 期/运行期要外网的题（git clone、pip、HF 模型）依赖容器内网络出口；出不去的题按 0.1.x broken-networking 先例记豁免，不硬修。

### 3. 接 zany（真正的活：写 adapter）

harbor 的 agent 走 `--agent-import-path <pkg.module:Class>`，实现 `harbor.agents.base.BaseAgent`
（参照仓里 `src/harbor/agents/installed/claude_code.py` 的 CLI-agent 模板：装 agent 进环境 →
喂 instruction → 收日志/判分）。zany 侧要点：

- 容器内跑 frozen `zany -p "<instruction>"`（或 pip 装仓库），`.env` 指向 GLM 代理端点；
  工具面用内置五件套 + execute，MCP 关掉
- 8h agent 超时是榜单口径，GLM 长上下文漫谈抽风会烧满时限——先抽样验证稳定性再跑全量
- adapter 代码放 `eval/terminal-bench4/zany-adapter/`（独立小包，entry 不进 core）

### 4. 全量与口径

```bash
harbor run -p /tmp/tb4-dataset/tasks --agent-import-path zany_tb.agent:ZanyAdapter \
  -o /tmp/tb4-runs/run-$(date +%Y%m%d-%H%M%S) --n-concurrent 2
```

- 分数 = resolution rate（verifier 自动判分），对照 Harbor Hub 4.0 榜单
- 已知本环境硬伤（见下方豁免口径）

## 本地首跑战果（2026-11-16，oracle 冒烟 5 题）

- **4 过 1 环境豁免**：bun-sourcemap-leak、html-js-filter、interleaved-vigenere、data-anonymization 全 1；
  react-lead-form 见豁免①。判分链路可信，全 5 题任务镜像本地 build 成功
- 基础镜像预拉：`docker.1ms.run` 会限流，换 `docker.m.daocloud.io`（pull 后 `docker tag` 回原名，
  build 查本地缓存即命中）；digest 固定版可从 daocloud 按 digest 拉

### 环境豁免口径（跑分声明剔除，非题的错）

| 类 | 题 | 原因 |
|---|---|---|
| GPU（task.toml gpus=1，共 3 题） | fp8-rmsnorm-gemm、jax-speedrun-gpu、math-eval-grader | 本地无卡（sglang-qwen-burst/vllm-deepseek-streaming 是 gpus=0 CPU 题，**不在**剔除列） |
| digest 固定 base（7 题） | react-lead-form、fin-saccr-rwa、hof-topology-interpenetration、shadow-relay、telecom-entity-resolution、wal-recovery-ordering、vpp-loss-divergence | Dockerfile `FROM xx@sha256:...` 时 BuildKit 强制远端 HEAD，宿主 daemon 配的 registry.docker-cn.com 镜像源已死 → i/o timeout；换源需改宿主 daemon 配置（共享 daemon，禁动）。tag 版镜像预拉可绕，digest 版绕不了 |

即 66 - 3(GPU) - 7(digest) = 56 题为本地可跑口径。另：harbor 一次 trial 的 env build 失败
（如 react）会连带中止同 job 其他 in-flight trial（data-anonymization 首跑被误杀，单跑即过），
批量跑分前先单独冒烟 build 不过的题。

## 待拍板

- 版本锚 4.0.0（对标榜单）还是 4.1.0（最新修复）
- oracle 全量 ×5 的范围（环境豁免题剔除后 56 题，还是全 66 题跑齐并声明豁免）
- zany adapter 开工（eval/terminal-bench4/zany-adapter/）
