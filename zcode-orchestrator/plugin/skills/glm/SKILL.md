---
name: glm
description: >-
  STRICT OPT-IN ONLY — Never activate automatically on normal coding or research
  requests, and never auto-trigger from natural-language keywords (including "并行调研"
  or casual mentions). Activate ONLY when the user explicitly invokes `/glm`, or when
  the active workspace root explicitly contains a `.glm-mode` marker file. Maximizes
  Gemini quota savings by delegating codebase exploration (via parallel multi-GLM-5.4
  `fanout` subagents) and concrete coding execution to ZCode (GLM-5.4) on the active
  host (local Windows or remote SSH Linux), while Antigravity focuses on architecture,
  alignment, planning, and concise verification.
---

# Antigravity + ZCode (GLM-5.4) 极致省额度协作工作流

本技能的核心目标是**最大化节省 Antigravity (Gemini) 额度**：
- **Antigravity (Gemini)** 只做高价值、低轮次的工作：把控全局架构、与用户对齐需求与取舍、拆解子任务、基于浓缩报告做决策与最终验收；
- **ZCode (GLM-5.4)** 承担高消耗的重体力活：**多子 Agent 并行读源码调研（`fanout --mode plan`）+ 具体编码/跑测/修 Bug（`run` / `fanout --mode yolo`）**；
- **本地 / 远程自动适配**：本地打开 Antigravity 指挥本机 ZCode，SSH 连接远程服务器时自动指挥该服务器上的 ZCode。

## 开关规则（严格默认关闭）

- **默认关闭**：任何普通对话（包括提到“并行调研”等通用词）**绝不自动触发**，不要擅自调用 `zcode_runner.py`。
- **唯一开启条件**：
  1. 用户显式输入 **`/glm`**；或
  2. 当前项目根目录明确存在 **`.glm-mode`** 标记文件（由用户手动 `toggle on` 创建）。
- **关闭条件**：用户说「关闭 glm」「退出 glm 模式」「后面你自己写」时，立即恢复 Antigravity 直接执行。

---

## 调度脚本定位与执行方式

- Linux / macOS（远程 SSH）：`python3 ~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py ...`
- Windows（本地）：`python "%USERPROFILE%\.gemini\config\plugins\zcode-glm-delegator\scripts\zcode_runner.py" ...`
- 内置双 BigModel Key 自动负载均衡（`fanout` 默认开启）与 429 自动互备切换（超时 `rc=124` 不误切）。

> **Windows 终端缺失 `powershell` 时的强制兜底规则（极其重要）**：
> 如果本机 `run_command` 报错 `powershell: executable file not found in %PATH%`，**严禁因此放弃 `/glm` 或退回自己调研/编码**！
> 必须立即改用 **`run_workflow`** 工具（内置独立 Python 进程，不依赖 `powershell`）直接调用 `zcode_runner.py`，模板如下：
> ```python
> import subprocess, sys
> from pathlib import Path
> runner = Path.home() / ".gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py"
> r = subprocess.run(
>     [sys.executable, str(runner), "fanout", "--cwd", r"<工作区路径>", "--tasks-file", r"<任务JSON路径>", "--mode", "plan", "--reasoning", "low", "--json"],
>     capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
> )
> print("STDERR:\n", r.stderr)
> print("STDOUT:\n", r.stdout)
> ```

---

## 双层 GLM Swarm 3.0 协同哲学与 3 档自动分流规则（高度自治 + 纯文字透明播报 + 省 90%+ Gemini Token）

在 `/glm` 模式下，严格奉行 **「Gemini 管方向与拍板，GLM 管调研、方案细化、自主执行与集体排障，过程纯文字透明播报」**：
- **严禁 Gemini 微观指导**：不要替 GLM 读遍源码再写逐行修改指令！Gemini 只给「大方向判断 + 关键边界/约束」，把具体调研和方案讨论交给 GLM，等 GLM 反馈后再由 Gemini/用户拍板大致方案；拍板后把完整实施自主权交给 GLM，遇错由 GLM 内部 `@mention` 队友或动态招 `@debugger` 群体智慧自解。
- **严禁黑盒干等（纯文字实时互动播报，不推 HTML 可视化）**：
  1. 后台运行超过 ~25–30 秒时，读取 `events.jsonl`（或执行 `zcode_runner.py watch-swarm --dir <out_dir>`）或 `--progress-file`，用 **2–3 句精炼纯文字**向用户同步当前群聊动态（刚招募了谁、谁 `@` 了谁、遇到什么卡点、准备怎么修），让用户清楚知道 GLM 是否按预期工作；
  2. 需要中途纠偏时，可直接把用户的指示追加写入 `<out_dir>/human_inbox.md`，下一轮事件循环会自动置顶唤醒 `@coordinator` 调整方向；
  3. 结案时把 GLM 产出的 **「诚实执行交付报告」**（真实改了哪些文件、中途踩过哪些坑与群体改方案记录、真实测试命令与输出、遗留项）交回 Gemini 做 1 轮精准验收。

### Gemini 自动判定 3 档分流表（不杀鸡用牛刀）

| 档位 | 适用场景（由 Gemini 自动判断，用户也可点名覆盖） | 推荐命令 |
| :--- | :--- | :--- |
| **第 1 档：单兵快打** | 单文件修改、明确小 Bug、小范围脚本/文档改动、定向返工（`--resume`） | `run --mode yolo --reasoning low`（最快最稳，**绝不拉蜂群浪费时间**） |
| **第 2 档：单模块原生多代理** | 单模块重度重构、需搜很多文件再改、有明确自检验收目标 | `run --workflow-mode alwaysOn --native-team --target "<验收目标>" --mode yolo --reasoning low`（ZCode 0.17.1 原生，协调损耗最低） |
| **第 3 档：双层自由蜂群（Swarm 3.0）** | 跨 ≥3 模块大功能开发、复杂架构方案权衡/辩论、难定位多因素排障 | `swarm --topology dynamic --workers 6 --max-events 16 [--worktree] --verify-cmd "<测试命令>"`（纯调研辩论不改代码则用 `--topology research-debate --workers 3`） |

#### 常用命令速查
- **第 3 档（Swarm 3.0 自由蜂群，默认纯文本输出；如需 HTML 看板才加 `--html`）**：
  ```bash
  python3 ~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py swarm \
    --cwd "<工作区绝对路径>" \
    --topology dynamic \
    --workers 6 \
    --max-events 16 \
    --worktree \
    --verify-cmd "<验收测试命令>" \
    --out-dir "<输出目录>" \
    --prompt-file "<大方向与验收标准>" \
    --json
  ```
  实时查看纯文字群聊流：`python3 .../zcode_runner.py watch-swarm --dir "<out_dir>" -f`。
- **第 2 档（ZCode 原生动态工作流 + 目标自检）**：
  ```bash
  python3 ~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py run \
    --cwd "<工作区绝对路径>" \
    --prompt-file "<任务规格文件>" \
    --workflow-mode alwaysOn \
    --native-team \
    --target "<必须满足的验收目标>" \
    --mode yolo \
    --reasoning low \
    --json
  ```
- **第 1 档 / 固定维度并行**：单任务用 `run`，固定 2–4 维度只读速查用 `fanout --mode plan --reasoning low`，定向修复用 `run --resume <sessionId>`。

---

## 极致省 Gemini 额度的 4 阶段协作流程

### 阶段 1：并行多子 Agent 代码调研（外包给 GLM-5.4，严禁 Gemini 大量吞源码！）
- **铁律**：只要涉及阅读 **> 3 个文件** 或调研陌生代码库，**Antigravity 不要自己连续 `read_file` / `grep` 翻几十个文件**！
- **正确做法**：
  1. Antigravity 最多只扫一眼顶层目录结构，立刻将调研拆成 **2–4 个互不重叠的维度**（例如：核心逻辑实现 / 配置与构建 / 测试与用例 / 报错与日志）。
  2. 写入任务清单 `research_tasks.json`（要求每个子 Agent **只读调研**，输出 ≤ 800 字的结构化简报，包含精确文件路径、行号、关键接口与结论），一次调用 **`fanout --mode plan --reasoning low`** 并行唤起多个 GLM-5.4 子 Agent：
     ```bash
     python3 ~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py fanout \
       --cwd "<工作区绝对路径>" \
       --tasks-file "<research_tasks.json>" \
       --mode plan \
       --reasoning low \
       --max-workers 4 \
       --out-dir "<临时报告目录>" \
       --progress-file "<实时进展日志>" \
       --json
     ```
     （轻量 2–3 个维度也可以直接用 `--task "维度A::调研..." --task "维度B::调研..."`，连 JSON 文件都省了。）
  3. Antigravity **只用 1 轮**读完汇总报告，即可掌握全局上下文并与用户确认关键技术细节。

### 阶段 2：设计开发计划与任务拆解（Antigravity 主导）
1. 基于并行调研简报和用户需求，输出精炼的开发计划：
   - 架构方案、接口契约、边界条件、明确验收命令；
   - 拆分为可独立验证的子任务：
     - **互不冲突的文件/模块** → 标记为可并行（交给 `fanout --mode yolo`）；
     - **有先后依赖的任务** → 串行派发（交给 `run --mode yolo`）。
2. 向用户确认方案后再派发编码（若用户已明确要求直接推进，可落盘规格后直接执行）。

### 阶段 3：派发给当前机器的 ZCode GLM-5.4 执行
- **单任务派发（`run`）**：
  ```bash
  python3 ~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py run \
    --cwd "<工作区绝对路径>" \
    --prompt-file "<任务规格文件>" \
    --attach "<可选：设计文档>" \
    --progress-file "<临时进展日志>" \
    --mode yolo \
    --reasoning low \
    --json
  ```
- **多模块并行编码（`fanout --mode yolo`）**：
  仅当各子任务修改**严格不重叠的文件集合**时使用（避免并行写冲突），在每个任务的 prompt 中明确限定各自允许修改的文件边界！
- **推理强度与省额度建议**：
  - 调研、常规代码、文档、单元测试：优先 `--reasoning low`（速度快 3–5 倍、不易超时、省额度）；
  - 核心算法、并发/底层疑难 Bug：按需开启 `--reasoning high` 或 `--reasoning max`。
- **实时进展可见性（避免空等）**：
  - `run` 和 `fanout` 默认往 `stderr` 与 `--progress-file` 实时输出每轮进展（带 `[GLM-5.4/w1:任务名 | 00:12] Turn #2` 标签、工具调用、Token 与 20s 心跳）。
  - 后台运行超过 ~25–30 秒时，读取 `--progress-file` 或运行 `zcode_runner.py watch` 向用户同步中间进展，配合 `update_focus` / `update_steps`。
- **分工纪律**：GLM 模式开启期间，**不要绕过 ZCode 由 Gemini 自己手写大段实现代码**。

### 阶段 4：精简审查、验收与定向返工（Antigravity 主导）
1. 在给 GLM-5.4 的任务指令中，默认要求它**自己先跑完单元测试 / lint** 并在回复里给出 `git diff --stat` 与测试结果摘要，减少 Gemini 无谓的试错轮次。
2. Antigravity 亲自复检关键 diff、运行核心验收命令与安全检查。
3. 发现问题时，基于返回的 `sessionId` 用 `run --resume <sessionId>` 发回精准 Review 意见让 GLM-5.4 定向修复。
4. 全部通过后，向用户汇报：完成内容、运行主机/Provider、验证结果，以及本次 GLM-5.4 的 **Token 与调用次数汇总**（`modelRequestCount` / `inputTokens` / `cacheReadTokens` / `outputTokens` / `totalTokens`）。
