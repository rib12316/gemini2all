# ssh-tunnel：通用远程免密 + 本地代理反代一键初始化（支持直连服务器与临时跳板）

**不绑定任何特定平台**——无论你刚在一台新电脑上装完 Antigravity，还是要连 **AutoDL / SeetaCloud / 云服务器 / 内网穿透** 或 **HiDevLab 等临时跳板 Token 平台**，只需运行一条命令（或双击 `Setup-Remote.cmd`），即可一步完成：

1. **自动准备本机 SSH 密钥**：若新电脑还没有 `~/.ssh/id_ed25519` 或 `id_rsa`，自动生成免口令密钥对；
2. **自动识别本机代理端口**：自动检测 Clash Verge (`7897`)、Clash (`7890`)、v2rayN (`10809`/`10808`) 或系统代理端口；
3. **免密 + 远端全链路反代一键落盘**（自动喂入一次密码，密码绝不落盘；同时兼容 `root` 与非 `root` 普通用户）：
   - 幂等写入远端 `~/.ssh/authorized_keys`（配好 `700`/`600` 权限）；
   - 写入远端 `~/.curlrc`、`~/.wgetrc`、`~/.local-proxy.sh`（注入 `~/.bashrc` 首行）及 `/etc/environment`（root 时），确保 **Antigravity / IDE 首次连接非交互式下载远端 Agent 后端（`curl`/`wget`）也直接走本地代理高速下载**；
4. **智能区分两种连接模式并自动写入本机 `~/.ssh/config`**：
   - **普通直连 / 固定跳板模式（`direct`，默认用于 AutoDL、VPS、内网穿透等）**：直接在 `~/.ssh/config` 写入 `Host <别名>` + `RemoteForward 7897 127.0.0.1:<本机代理端口>`，**跑完即退，无需后台常驻任何窗口**！
   - **持久隧道模式（`tunnel`，遇到 `-J jt_...:TOKEN@...` 等临时跳板时自动启用）**：只消耗 1 次临时跳板连接拉起持久主隧道（`-L 22222` + `-R 7897`），通过隧道完成公钥与反代初始化，并保持窗口在线——即使平台临时 Token 过期，Antigravity 仍可随时免密重连！

---

## 快速使用（新电脑刚装完 Antigravity）

### 1. 一键初始化任意远程服务器（推荐入口：`bootstrap.py` / `Setup-Remote.cmd`）

```bash
cd ssh-tunnel

# 交互模式（Windows 可直接双击 Setup-Remote.cmd）：按提示粘贴 ssh 命令与一次密码即可
python bootstrap.py

# 示例 A：AutoDL / 普通固定端口服务器（自动走 direct 模式，配完无需挂窗口）
python bootstrap.py --alias autodl-gpu ssh -p 10021 root@connect.example.com

# 示例 B：临时跳板 Token 平台（自动识别为 tunnel 模式，自动配免密+反代并保持持久隧道）
python bootstrap.py --alias dev-ascend ssh -J user:TOKEN@jump.example.com:2234 root@10.0.0.8
```

完成后直接在 **Antigravity 桌面端 / Antigravity IDE** 的 Remote-SSH 中连接对应 `<别名>`，即可**免密直连 + 走本地代理高速下载安装远端 Agent 后端**。

### 2. 日常仅重开持久隧道（`tunnel.py` / `Start-DevTunnel.cmd`）

对于临时跳板平台，首次用 `bootstrap.py` 初始化后，后续电脑重启或断网只需用新临时命令重新拉起隧道：

```bash
python tunnel.py --alias dev-ascend ssh -J user:NEW_TOKEN@jump.example.com:2234 root@10.0.0.8
# 或双击 Start-DevTunnel.cmd 粘贴临时命令
```

---

## `bootstrap.py` 参数说明

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--alias` | 根据主机地址自动生成 | 写入 `~/.ssh/config` 的 `Host` 别名 |
| `--mode` | `auto` | `auto`（自动识别普通主机 vs 临时跳板）、`direct`（写 `RemoteForward`，无常驻窗口）、`tunnel`（持久本地隧道） |
| `--password` | 交互时隐式输入 | 目标机密码（仅在内存中通过 `SSH_ASKPASS` 使用一次，绝不落盘；已免密可直接回车） |
| `--proxy-port` | 自动探测（如 `7897`/`7890`/`10809`） | 本机代理监听端口 |
| `--remote-proxy-port` | `7897` | 远端反向代理监听端口 `127.0.0.1:<port>` |
| `--local-port` | `22222` | `tunnel` 模式下的本地 SSH 转发端口 |
| `--no-proxy` | 关闭 | 仅配置免密登录，不配置反向代理 |

> **远端临时开关代理小贴士**：初始化后远端终端已内置 `proxy_off`（临时直连国内源）和 `proxy_on`（恢复走本地反代）两个快捷函数。
