# AGENT_GUIDE：新会话 / AI Agent 快速上手指南（`gemini2all`）

本仓库包含 3 个开箱即用的 Antigravity 基础设施模块（纯 Python 3 标准库，零第三方依赖）。新会话或 AI Agent 可直接按以下 1 页速查执行：

---

## 1. `ssh-tunnel/`：免密 SSH + 本地代理反代（支持 IDE 后端高速下载）

- **一键安装本机全局 Skill（推荐新机器先跑一次）**：
  ```bash
  python ssh-tunnel/bootstrap.py --install-skill
  ```
  安装至 `~/.gemini/antigravity/skills/ssh-bootstrap/SKILL.md`，后续任何新会话自动按 SOP 执行。
- **标准直连 / ContainerSSH / 临时跳板全自动初始化**：
  ```bash
  python ssh-tunnel/bootstrap.py --alias <别名> --password "<密码>" ssh -p <端口> <用户>@<主机>
  ```
  - 自动检测本机代理（Clash Verge `7897` / Clash `7890` / v2rayN `10809`）；
  - 写入远端 `~/.ssh/authorized_keys`、`~/.curlrc`、`~/.wgetrc`、`~/.local-proxy.sh`、`~/.bashrc`；
  - 遇 `ContainerSSH` 网关（如超算互联网 `ssh.zzai.scnet.cn`）自动识别、验证反代并打印本机公钥供粘贴到平台网页端；
  - 遇隔离容器 + VPN 登录节点（如沐曦 / H3C 傲飞）可调用 `bootstrap.build_container_reverse_tunnel_script()` 生成持久化自启保活脚本 + `ProxyJump` 配置。
- **Windows VPN + Clash 502 一键绕过**：
  ```bash
  python ssh-tunnel/bootstrap.py --bypass-proxy "12.8.*;60.28.74.250;123.150.16.130"
  ```
- **断网 / 休眠自愈反代守护（一劳永逸解决 `context deadline exceeded`）**：
  ```bash
  python ssh-tunnel/proxy_keeper.py --hosts <别名1> <别名2> --local-port 7897 --remote-port 17897 --install-startup
  ```
  自动注册 Windows 开机静默自启，断网重连后自动清理远端僵尸端口（纯 `/proc/net/tcp` 无需 `fuser`/`ss`）并重建反代隧道。

---

## 2. `zcode-orchestrator/`：Antigravity + ZCode (GLM-5.4) 严格 `/glm` 双引擎 Swarm 协作插件

- **本机全局部署**（Antigravity App & IDE 共用 `~/.gemini/config/plugins/zcode-glm-delegator/`）：
  ```bash
  python zcode-orchestrator/deploy.py local --live
  ```
- **远程 SSH 服务器一键部署**（自动同步 `zcode.cjs`、自动发现 conda `python3`、经 `npmmirror --noproxy '*'` 极速安装 Node 24 LTS、执行 `--live` 实测）：
  ```bash
  python zcode-orchestrator/deploy.py remote --ssh <别名> --live
  ```
  > 若仓库目录下未放 `config.json`，`deploy.py` 会自动回退读取本机已安装的 `~/.gemini/config/plugins/zcode-glm-delegator/config.json`。
- **GLM Swarm 3.0 3 档自动分流命令**：
  - 第 1 档（单文件/小改）：`python zcode_runner.py run --cwd <repo> --mode yolo --reasoning low -p "<任务>"`
  - 第 2 档（单模块重度改造，解锁 ZCode 原生动态工作流 + 目标自检）：`python zcode_runner.py run --cwd <repo> --workflow-mode alwaysOn --native-team --target "<验收目标>" -p "<任务>"`
  - 第 3 档（跨多模块/复杂方案/疑难排障，Swarm 3.0 活 `@coordinator` + `@mention` 网状协作 + `board.md`/`events.jsonl` 纯文本直播 + `human_inbox.md` 中途插话；如需 HTML 看板才加 `--html`）：`python zcode_runner.py swarm --cwd <repo> --topology dynamic --workers 6 --max-events 16 [--worktree] -p "<大方向与验收目标>"`
  - 纯文字群聊追踪：`python zcode_runner.py watch-swarm -f`

---

## 3. `session-sync/`：同账号跨电脑会话与 Artifacts 增量同步（Google Drive）

- **查看本机与云端差异**：
  ```bash
  python session-sync/sync.py status
  ```
- **下机前上传（Antigravity 开着也能安全热备）**：
  ```bash
  python session-sync/sync.py push
  ```
- **换机后双向同步（打开 Antigravity 前执行）**：
  ```bash
  python session-sync/sync.py sync
  ```
  > 自动识别 Google Drive for Desktop 挂载盘（`我的云端硬盘` / `My Drive`），也可使用 `auth` 子命令直连 Google Drive API。

---

## 4. 一键回归测试

```bash
python -m unittest discover -s tests -v
```
