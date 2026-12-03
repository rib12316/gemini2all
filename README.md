# gemini2all

面向 Antigravity 的跨机开发三件套：远程免密与反代引导 + 双智能体省额度协作 + 同账号跨设备会话同步。全部基于 Python 标准库，无需第三方依赖。

> **新会话 / AI Agent 速查手册**：直接参考根目录 [`AGENT_GUIDE.md`](AGENT_GUIDE.md) 或运行 `python ssh-tunnel/bootstrap.py --install-skill` 将免密与反代 SOP 安装为本机全局 Antigravity Skill（`ssh-bootstrap`）。

| 模块 | 作用 |
| --- | --- |
| [`ssh-tunnel/`](ssh-tunnel/) | **通用远程免密 + 本地代理反代一键初始化**（`bootstrap.py` / `Setup-Remote.cmd` / `skill/SKILL.md`）：自动适配 AutoDL/VPS 直连、`ContainerSSH` 网关（超算互联网）、隔离容器反向隧道（沐曦/傲飞）、临时跳板 `-J` 与 Windows VPN/Clash `--bypass-proxy` 绕过 |
| [`zcode-orchestrator/`](zcode-orchestrator/) | **Antigravity（设计 / 验收）+ ZCode GLM-5.4（并行调研 / 编码）** 协作插件与调度器，本地 Windows 与远程 Linux（自动发现 conda `python3` + 国内 `npmmirror` 极速装 Node 24）自动适配 |
| [`session-sync/`](session-sync/) | **同账号跨电脑会话与 Artifacts 增量同步**（`sync.py` / `Sync-Sessions.cmd`）：通过 Google 云盘（挂载盘零配置或直连 REST API）双向同步桌面端 2.0 与 Antigravity IDE 会话、Artifacts 与路径映射 |

## 架构联动

```
┌─ 本地 Windows ────────────────────────────────────────┐   ┌─ 远端 Linux 开发机 ──────────────┐
│                                                       │   │                                  │
│  Antigravity IDE ──▶ dev-remote (127.0.0.1:22222) ─═══╪═══▶ sshd :<port>                  │
│         │       ssh-tunnel/tunnel.py (ssh -N -J …)    │   │                                  │
│         │                                             │   │  ~/.gemini/config/plugins/       │
│         ▼  Remote-SSH 打开远端项目                      │   │    zcode-glm-delegator/   ◀══════╪═ deploy.py remote --ssh dev-remote
│  Antigravity Agent（设计 / 审查 / 验收）                  │   │      skills/glm  (/glm)          │
│         │  /glm  或  .glm-mode                         │   │      scripts/zcode_runner.py    │
│         ▼                                             │   │         │ run --prompt-file …          │
│  zcode_runner.py ──▶ 当前机器的 ZCode GLM-5.4            │   │         ▼                        │
│         │      （本地模式直接驱动本机 ZCode）               │   │  ZCode GLM-5.4 ──▶ BigModel API │
│  Clash Verge 127.0.0.1:7897 ◀════ -R 7897 ══════════════╪═══╝  127.0.0.1:7897 (代理出网)      │
└───────────────────────────────────────────────────────┘   └──────────────────────────────────┘
```

流程：

1. **建隧道**：`ssh-tunnel/tunnel.py` 用平台临时 `ssh -J` 命令建立长连接，本地得到 `dev-remote`（`127.0.0.1:22222`），远端得到 `127.0.0.1:7897` 代理。
2. **连远端**：Antigravity IDE 通过 Remote-SSH 连接 `dev-remote` 打开项目。
3. **部署插件**：`zcode-orchestrator/deploy.py remote --ssh dev-remote` 把 `/glm` 技能、调度脚本、配置（含主备 Key）和便携 ZCode 运行时同步到远端。
4. **极致省额度协作开发**：Antigravity 通过 `zcode_runner.py fanout --mode plan` 并行唤起 2–4 个 GLM-5.4 只读子 Agent 调研源码（双 Key 自动负载均衡），只读浓缩简报即可定架构；编码与跑测交给 GLM-5.4（带实时每轮进度流），Antigravity 专注审查与验收。

两个模块相互独立：只在本地使用时无需隧道；只需代理/隧道时无需安装插件。

## 快速上手

### 1. 一键打通远程免密 + 反代高速下载后端（适配所有远程服务器）

```bash
cd ssh-tunnel

# AutoDL / 云服务器 / 内网穿透（自动走 direct 模式，写入 ~/.ssh/config 的 RemoteForward，无需挂窗口）
python bootstrap.py --alias my-gpu ssh -p 10021 root@connect.example.com

# 临时跳板 Token 平台（自动走 tunnel 持久隧道模式，仅用 1 次跳板连接即完成免密+反代并保活）
python bootstrap.py --alias dev-remote ssh -J <user>:<TOKEN>@<jump-host>:<jump-port> -p <port> <user>@<host>
```

Windows 下也可直接双击 `ssh-tunnel/Setup-Remote.cmd` 按提示粘贴 SSH 命令与密码。详见 [ssh-tunnel/README.md](ssh-tunnel/README.md)。

### 2. 配置并部署编排器

```bash
cd zcode-orchestrator
cp config.example.json config.json      # 填入你的 BigModel Coding Plan API Key（主 / 备）

python deploy.py local                  # 本地 Windows
python deploy.py remote --ssh dev-remote   # 远程 Linux（可加 --live 做连通性测试）
python zcode_runner.py doctor           # 自检
```

详见 [zcode-orchestrator/README.md](zcode-orchestrator/README.md)。

### 3. 按需开启 GLM 协作（严格默认关闭）

- 对话中显式输入 `/glm <需求>`；
- 或为项目开启标记：`python zcode_runner.py toggle on --cwd <项目目录>`（关闭：`toggle off`）；
- 或通过安装 / 禁用 `zcode-glm-delegator` 插件做整机级开关。

### 4. 换电脑时同步 Antigravity 会话与 Artifacts（Google 云盘）

```bash
cd session-sync

# 查看本机与云盘会话差异（自动识别 Google 云端硬盘桌面版挂载盘，或使用 auth 直连 API）
python sync.py status

# 双向增量同步（pull 时请先关闭 Antigravity；Windows 可直接双击 Sync-Sessions.cmd）
python sync.py sync
```

详见 [session-sync/README.md](session-sync/README.md)。

## 运行测试

```bash
python -m unittest discover -s tests -v
```

`tests/test_all.py` 覆盖隧道命令解析与参数构造、调度器的脱敏 / 主备切换 / provider 配置 / 模式开关、
部署缺配置时的友好提示，以及仓库级密钥泄露扫描。测试均为纯单元测试，不发起网络请求、不需要 API Key。

## 安全说明

- **永不提交** `config.json`、`zcode-builtin.json`、`.env*`、`.glm-mode`（已在 `.gitignore` 中）；仓库只保留 `config.example.json` 占位模板。
- 文档与示例中的 IP / 域名 / Token 均为占位符，请替换为你自己的值。
- 临时跳板 Token 仅在建立隧道时使用，不要写入文件。
- 隧道两端均绑定 `127.0.0.1`，不对外暴露 SSH 入口或代理端口。
- 调度器所有输出对 API Key 脱敏；默认权限模式为 `yolo`，可改为 `plan` / `guarded`。
- 单元测试中的安全扫描会遍历仓库文件，阻止真实密钥片段被误提交。
