---
name: glm
description: >-
  OPT-IN ONLY — Never activate automatically on normal coding requests. Activate ONLY
  when the user explicitly invokes `/glm`, asks to turn on GLM / ZCode delegation mode
  (e.g. "开启 glm", "用 glm5.4 做", "交给 zcode 实现"), or when the workspace contains a
  `.glm-mode` marker file and the user requests implementation work. Coordinates a
  two-tier workflow where Antigravity discusses technical details, designs the plan,
  and reviews/verifies results, while delegating concrete coding tasks to ZCode (GLM-5.4)
  on the active host (local Windows or remote SSH Linux).
---

# Antigravity + ZCode (GLM-5.4) 协作开发工作流

本技能实现「**Antigravity 架构师/验收官 + ZCode GLM-5.4 执行工程师**」的分工模式，且自动适配当前运行环境：
- 本地打开 Antigravity → 直接调用**本机 Windows** 的 ZCode (GLM-5.4)
- Antigravity 通过 Remote SSH 连接远程服务器 → 直接调用**该远程 Linux 服务器**上的 ZCode (GLM-5.4)

## 开关规则（默认关闭）

- **默认关闭**：普通对话不要擅自调用 `zcode_runner.py`。
- **开启条件**：
  1. 用户显式输入 `/glm` 或明确要求开启 GLM / ZCode 分工模式；或
  2. 当前项目根目录存在 `.glm-mode` 文件且用户提出开发/改动任务。
- **关闭条件**：用户说「关闭 glm」「退出 glm 模式」「后面你自己写」时，立即停止委派给 ZCode，恢复 Antigravity 直接编码。

---

## 调度脚本定位

脚本随本插件一起安装（本地与远程路径一致）：
- 脚本路径：`~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py`
  （或本技能相对路径 `../../scripts/zcode_runner.py` / `scripts/zcode_runner.py`）
- 配置文件：`~/.gemini/config/plugins/zcode-glm-delegator/config.json`（已内置主备 BigModel API Key 自动切换与默认 `GLM-5.4`）

运行命令：
- Linux / macOS（远程 SSH）：`python3 ~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py ...`
- Windows（本地）：`python "%USERPROFILE%\.gemini\config\plugins\zcode-glm-delegator\scripts\zcode_runner.py" ...`

---

## 标准 4 阶段协作流程

### 阶段 1：需求对齐与技术细节确认（Antigravity 主导）
1. 先阅读相关代码、目录结构与约束，掌握上下文。
2. 与用户讨论并敲定关键技术细节：架构边界、数据结构、接口契约、依赖/性能要求、验收标准。
3. 存在歧义时先向用户澄清，不要盲目把模糊需求直接甩给 ZCode。

### 阶段 2：设计开发计划与任务拆解（Antigravity 主导）
1. 输出清晰的开发计划：
   - 改动范围（涉及哪些文件/模块）
   - 拆分为粒度适中、可独立验证的子任务（Task 1, Task 2, ...）
   - 每个子任务的明确验收命令/测试标准
2. 向用户确认计划后再进入执行阶段（如果用户已明确说“直接设计并交给 glm 做”，可先落盘设计文档再直接推进）。
3. 建议把详细设计/规格写入临时或项目内的 Markdown 文件（例如 `.glm-plan.md` 或 `/tmp/glm-task-1.md`），便于通过 `--attach` 或 `--prompt-file` 精准传给 ZCode，避免命令行转义问题。

### 阶段 3：派发给当前机器的 ZCode GLM-5.4 执行
1. **首次执行前做环境自检**（仅首次）：
   ```bash
   python3 ~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py doctor
   ```
   （Windows 下用 `python`。）若远端未部署运行时，提示用户在本地执行 `python deploy.py remote --ssh <host>` 同步。
2. **派发子任务（带实时进展输出）**：
   将清晰的规格、目标文件、禁止事项和自测命令写入任务提示词文件，然后调用：
   ```bash
   python3 ~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py run \
     --cwd "<工作区绝对路径>" \
     --prompt-file "<任务提示词文件路径>" \
     --attach "<可选：设计文档路径>" \
     --progress-file "<临时进展日志路径，如 /tmp/glm-progress.log>" \
     --mode yolo \
     --reasoning low \
     --json
   ```
   - **推理等级建议**：常规功能开发、文档、单元测试推荐 `--reasoning low`（速度快、省额度）；复杂核心算法或疑难 Bug 再开 `--reasoning high` 或 `--reasoning max`。
   - **实时进展可见性（避免让用户空等）**：
     - `zcode_runner.py run` 默认每完成一轮模型调用都会往 `stderr` 和 `--progress-file` 实时写入简洁进展（轮次、耗时、调用了哪些 `Read/Write/Edit/Bash` 工具、Token 消耗与说明摘要），单轮超过 20 秒自动打心跳。
     - 后台运行超过 ~25–30 秒时，Antigravity 可通过读取 `--progress-file` 或运行 `zcode_runner.py watch` 简要向用户同步当前进展，并配合 `update_focus` / `update_steps` 让用户实时看到执行状态。
   - 从 JSON 返回值中记录 `sessionId`、`provider`、`usage`（Token 消耗）和 `response`。
3. **分工纪律**：在 GLM 协作模式开启期间，**不要绕过 ZCode 自己把整块代码写完**；你的职责是把任务规格写透、让 ZCode GLM-5.4 动手实现，然后你做严格审查与验收。

### 阶段 4：代码审查、测试验收与定向返工（Antigravity 主导）
1. ZCode 完成后，Antigravity 必须亲自检查：
   - 查看 `git status` / `git diff` 或读取修改后的文件；
   - 运行单元测试、编译检查或验收命令。
2. **若发现 Bug、遗漏或不符合设计**：
   - 不要直接大改重写，而是基于上一步返回的 `sessionId` 把精准的 Review 意见和报错日志发回给同一个 ZCode 会话定向修复：
     ```bash
     python3 ~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py run \
       --cwd "<工作区绝对路径>" \
       --resume "<sessionId>" \
       --prompt-file "<修复意见文件>" \
       --mode yolo \
       --json
     ```
3. 所有检查通过后，向用户汇报：完成了哪些任务、使用了哪个主机/模型（`host` / `provider`）、关键改动文件、验证结果，以及本次 GLM-5.4 的 **Token 消耗摘要**（`inputTokens` / `cacheReadTokens` / `outputTokens` / `modelRequestCount`）。
