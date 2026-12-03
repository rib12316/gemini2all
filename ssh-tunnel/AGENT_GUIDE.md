# AGENT_GUIDE：交给新会话 / AI Agent 的免密登录与反向代理执行手册

如果你是一个新启动的 AI Agent，用户要求你为一台新服务器配置 **SSH 免密登录 + 本地代理反向代理（支持 Antigravity / VS Code IDE 远程后端高速下载）**，请按以下步骤执行，无需从零编写脚本：

## 1. 首选命令（标准直连 / ContainerSSH / 临时跳板全自动识别）

```bash
python ssh-tunnel/bootstrap.py --alias <主机别名> --password "<密码>" ssh -p <端口> <用户>@<主机>
```

- **本机代理自动探测**：自动识别 Clash Verge (`7897`)、Clash (`7890`)、v2rayN (`10809`/`10808`) 或 Windows 系统代理。
- **远端反代全覆盖**：自动写入 `~/.curlrc`、`~/.wgetrc`、`~/.local-proxy.sh`、`~/.bashrc`（第 1 行）及 root 时的 `/etc/environment`，确保非交互式 IDE 后端安装脚本也能走代理高速下载。
- **ContainerSSH 自动识别**：如遇超算互联网（`ssh.zzai.scnet.cn`）等平台网关拒绝容器内 `authorized_keys`，脚本会自动识别 `ContainerSSH`、验证反代并输出本机公钥，请直接把公钥交给用户粘贴到平台网页端「SSH 密钥管理」。

## 2. 隔离容器 + VPN 登录节点（如沐曦 / H3C 傲飞集群）

若平台端口映射 IP 不可直达，但本机能连上登录节点（如 `12.8.5.13`）且容器能连回登录节点内网 IP（如 `10.7.100.13:22`）：
1. 把本机公钥写入登录节点，在 `~/.ssh/config` 中配置 `Host <jump>` 与 `Host <alias>`（`HostName 127.0.0.1`、`Port <专属端口>`、`ProxyJump <jump>`、`RemoteForward 7897 127.0.0.1:7897`）；
2. 调用 `bootstrap.build_container_reverse_tunnel_script(...)` 生成持久化恢复脚本放到容器挂载目录（如 `/private/xx/start_muxi_ssh.sh`），将容器生成的隧道公钥追加到登录节点 `~/.ssh/authorized_keys`；
3. 容器启动命令设为 `bash -c "bash /private/xx/start_muxi_ssh.sh && sleep infinity"` 即可重启/重建自动恢复。

## 3. Windows VPN + Clash 502 快速修复

```bash
python ssh-tunnel/bootstrap.py --bypass-proxy "12.8.*;60.28.74.250;123.150.16.130"
```

## 4. 一键安装为本机全局 Antigravity Skill

```bash
python ssh-tunnel/bootstrap.py --install-skill
```
安装到 `~/.gemini/antigravity/skills/ssh-bootstrap/SKILL.md` 后，所有新会话将自动识别并按本手册执行。
