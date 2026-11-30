# zcode-orchestrator：Antigravity + ZCode GLM-5.4 协作调度

**Antigravity 负责设计与验收，ZCode（GLM-5.4）负责执行。**

- Antigravity：需求澄清、架构设计、任务拆解、代码审查、测试验收。
- ZCode GLM-5.4：在 **Antigravity 当前所在的机器** 上完成具体编码。

## 架构：本地 / 远程自动适配

```
            Antigravity（设计 / 审查 / 验收）
                         │  zcode_runner.py run --prompt-file task.md --json
          ┌──────────────┴──────────────┐
   本地 Windows 模式                 Remote-SSH 模式（经 ssh-tunnel 别名 dev-remote）
   驱动本机 ZCode                    驱动远端 Linux 上的 ZCode
   python .../zcode_runner.py        python3 .../zcode_runner.py
          │                                   │
          └──────────▶ BigModel Coding Plan API（主 Key 失败自动切备用 Key）
```

`zcode_runner.py` 不区分调用方在哪，只解析**当前机器**的 ZCode 运行时：

1. `ZCODE_CJS` / `ZCODE_BIN` 环境变量（显式指定）；
2. `PATH` 上的 `zcode`；
3. 已知的 `zcode.cjs` 位置（Windows 桌面端安装目录、Linux `~/.local/share/zcode-runtime/` 等）。

因此 Antigravity 在本地打开项目就在本地执行；通过 Remote-SSH 打开远端项目就在远端执行，命令完全一致。
模型与 provider 选择通过临时的 `ZCODE_PERSONAL_PROVIDER_CONFIG_FILE` 注入，
**不会修改** 你在 ZCode 桌面端的任何个人配置。

## 配置

`config.json` 含真实 API Key，已被 `.gitignore` 忽略，仓库只提供模板：

```bash
cd zcode-orchestrator
cp config.example.json config.json
```

编辑 `config.json`：

| 字段 | 说明 |
| --- | --- |
| `model` / `reasoning_level` / `default_mode` / `timeout_seconds` | 默认模型、推理强度、权限模式（`yolo` / `build` / `edit` / `plan` / `guarded`）、单次超时 |
| `providers[].id` | provider 标识，主备按数组顺序尝试 |
| `providers[].apiKey` | 你的 BigModel Coding Plan API Key（替换 `YOUR_PRIMARY_...` / `YOUR_BACKUP_...` 占位符） |
| `failover_error_keywords` | 命中这些关键字的失败才会切换到备用 Key |

配置文件查找顺序：`--config` → 环境变量 `ZCODE_ORCHESTRATOR_CONFIG` → 脚本目录及上级的 `config.json`
→ `~/.gemini/config/plugins/zcode-glm-delegator/config.json` → `~/.local/share/zcode-runtime/config.json`。

## 部署

```bash
cd zcode-orchestrator

# 本地：安装到 ~/.gemini/config/plugins/zcode-glm-delegator/，并运行 doctor 自检
python deploy.py local

# 远程：通过 ~/.ssh/config 中的别名一键部署（插件 + 调度脚本 + 配置 + 便携 zcode.cjs 运行时）
python deploy.py remote --ssh dev-remote

# 部署后做真实连通性测试（逐个测试主备 Key，会消耗少量额度）
python deploy.py local --live
python deploy.py remote --ssh dev-remote --live

# 远端已自行安装 zcode 时，不上传本机 zcode.cjs
python deploy.py remote --ssh dev-remote --no-sync-runtime
```

说明：

- 缺少 `config.json` 时 `deploy.py` 会提示「复制 `config.example.json`」并以退出码 `2` 结束，不会部署半成品。
- `--ssh dev-remote` 即 [ssh-tunnel](../ssh-tunnel/) 建立的本地隧道别名，远端需有 `python3` 与 Node.js ≥ 20。
- 远端 `config.json` 权限为 `600`；远程自检在远端执行 `doctor`。

自检与手动派发：

```bash
python zcode_runner.py doctor                 # 检查运行时 / Node / provider（Key 已脱敏）
python zcode_runner.py doctor --live          # 真实调用测试
python zcode_runner.py run --cwd <项目目录> --prompt-file <任务说明.md> --mode yolo --json
python zcode_runner.py run --cwd <项目目录> --resume <sessionId> --prompt-file <返工意见.md>
python zcode_runner.py toggle status
```

## 默认关闭与 3 种按需开启方式

插件**不包含任何常驻规则**，普通对话下 Antigravity 不会调用 ZCode。仅在以下情况进入 GLM 协作模式：

| 方式 | 做法 | 适用 |
| --- | --- | --- |
| 1. `/glm` 技能 | 输入 `/glm <需求>`，或明确说「开启 glm」「交给 zcode 实现」 | 单次任务 |
| 2. `.glm-mode` 项目标记 | 在项目根目录执行 `python zcode_runner.py toggle on --cwd <项目目录>`（生成 `.glm-mode`，关闭用 `toggle off`） | 整个项目持续协作 |
| 3. 插件总开关 | 插件只有安装后才可见：`python deploy.py local` 即开启；在 Antigravity 插件管理中禁用/卸载 `zcode-glm-delegator`（或删除 `~/.gemini/config/plugins/zcode-glm-delegator/`）即全局关闭 | 整机级别 |

模式开启后 Antigravity 的职责是写清规格、让 ZCode 实现，再亲自审查与运行测试；
说「关闭 glm」即恢复 Antigravity 直接编码。完整流程见 [plugin/skills/glm/SKILL.md](plugin/skills/glm/SKILL.md)。

## 并行多 GLM-5.4 子 Agent（`fanout` · 极致省 Gemini 额度）

面对大型仓库或独立多模块时，一条命令并行唤起多个 GLM-5.4 子 Agent（默认自动在主备双 Key 之间轮询负载均衡，并发不互相挤占，遇 429 自动互备）：

```bash
# 并行只读调研（--mode plan --reasoning low）：Gemini 只需读浓缩简报，大幅节省 Gemini 额度
python zcode_runner.py fanout \
  --cwd /path/to/repo \
  --task "架构调研::只读分析核心模块结构、入口与接口，输出不超过800字含文件路径和行号" \
  --task "测试调研::只读分析测试体系、运行方式与薄弱点，输出不超过800字" \
  --mode plan --reasoning low --max-workers 4 --out-dir ./tmp-reports --json

# 也支持从 JSON 文件批量传入任务列表（可并行只读调研或并行修改互不冲突的模块）
python zcode_runner.py fanout --cwd /path/to/repo --tasks-file tasks.json --json
```

`deploy.py remote` 会自动检测远端架构（`x64` / `aarch64`），若远端缺少 Node 24+ 将自动下载安装 Node 24 LTS 到 `~/.local/bin/node` 并完成 `doctor --live` 验收。

## 实时会话进展与跟踪

`zcode_runner.py run` 默认开启**实时轮次进展流**（输出到 `stderr`，不污染 `--json` 的 `stdout`）：

- 每完成一轮模型调用，立即打印耗时、工具调用摘要（如 `Read(main.py)`、`Edit(test_all.py)`、`Bash(unittest)`）、Token 消耗与说明片段；
- 单轮等待超过 `--heartbeat`（默认 20 秒）自动输出心跳；
- 可加 `--progress-file <path>` 同步落盘，或加 `--no-progress` 关闭。

也可随时用 `watch` 子命令查看或实时跟踪会话进展：

```bash
# 查看最近一次会话的每轮工具调用与累计 Token
python zcode_runner.py watch

# 实时跟踪（类似 tail -f）
python zcode_runner.py watch -f

# 查看指定会话的 JSON 明细
python zcode_runner.py watch --session sess_xxxx --json
```

## 文件说明

```
zcode-orchestrator/
├── config.example.json     # 配置模板（仅占位符）
├── deploy.py               # 本地 / 远程部署
├── zcode_runner.py         # 调度器：run / fanout / watch / doctor / toggle
└── plugin/                 # Antigravity 插件（plugin.json + /glm 技能）
```

## 安全说明

- `config.json`、`zcode-builtin.json`、`.glm-mode` 已被 `.gitignore` 忽略；提交前请确认 `git status` 中没有它们。
- 所有输出（`doctor`、`run`、错误日志）中的 API Key 均被脱敏为 `前6位...后4位`。
- 主备切换只在失败信息命中 `failover_error_keywords` 时触发；**执行超时（rc=124）不会重跑**，避免重复执行有副作用的任务。
- `default_mode` 默认为 `yolo`（ZCode 自动执行命令）。如需更谨慎，改为 `plan` 或 `guarded`，或派发时加 `--mode`。
