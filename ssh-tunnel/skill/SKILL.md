---
name: ssh-bootstrap
description: 一键为新电脑或新远程服务器配置免密 SSH 登录与本地代理反向代理（7897/7890，加速 Antigravity/IDE 后端下载与远端访问 GitHub）。当用户要求配免密登录、SSH 反向代理、连接 AutoDL / 超算互联网 ContainerSSH / 沐曦傲飞隔离容器 / 临时跳板机，或排查 VPN 与 Clash 冲突时激活本技能。
---

# SSH 免密登录与反向代理标准 SOP（`gemini2all/ssh-tunnel`）

> 适用工具：`gemini2all/ssh-tunnel/bootstrap.py`（纯 Python 3 标准库，零外部依赖，跨 Windows/macOS/Linux）。
> 本地常见路径：`c:\Users\lenovo\.gemini\antigravity\playground\ionic-telescope\gemini2all\ssh-tunnel\bootstrap.py`（若不存在可从 `https://github.com/rib12316/gemini2all` 克隆）。

## 快速决策树（先判断服务器类型）

### 场景 A：标准直连 SSH（AutoDL、SeetaCloud、普通云主机、固定端口映射）
用户给出类似 `ssh -p 18251 root@connect.westd.seetacloud.com` + 密码：

```bash
python bootstrap.py --alias <别名> --password "<密码>" ssh -p <端口> <用户>@<主机>
```

脚本会自动完成：
1. 检测/生成本机 SSH 密钥（`~/.ssh/id_ed25519` 或 `~/.ssh/id_rsa`）与本机代理端口（默认 Clash Verge `7897`）；
2. 通过安全 `SSH_ASKPASS`（自动处理 `&`、`%`、`^`、`|` 等特殊字符）一次性写入远端 `~/.ssh/authorized_keys`、`~/.curlrc`、`~/.wgetrc`、`~/.local-proxy.sh`、`~/.bashrc`（第 1 行）及 root 时的 `/etc/environment`；
3. 幂等写入 `~/.ssh/config`（含 `RemoteForward 7897 127.0.0.1:7897`）；
4. 实测 `ssh -o BatchMode=yes <别名>` 免密登录与远端 `curl https://github.com` 反向代理。

> **Windows 特殊提示**：如果当前终端的 `run_command` 报 `powershell: executable file not found in %PATH%`，直接用 `run_workflow` 运行 Python 调用 `bootstrap.py` 或 `C:\Windows\System32\OpenSSH\ssh.exe`。

---

### 场景 B：`ContainerSSH` 平台网关（如超算互联网 `ssh.zzai.scnet.cn:58222`）
- **特征**：`bootstrap.py` 写入远端反代成功，但 `ssh -v` 报 `compat_banner: no match: ContainerSSH` 且 `BatchMode=yes` 被拒。
- **原因**：`ContainerSSH` 网关在进入容器前校验**平台侧托管的公钥**，不读容器内的 `~/.ssh/authorized_keys`。
- **处理方式**：
  1. `bootstrap.py` 会自动检测 `ContainerSSH`，验证 `RemoteForward 7897` 反代生效，并打印本机公钥；
  2. 直接把本机公钥提供给用户，让其粘贴到平台网页端「个人中心 / SSH 密钥管理」保存即可免密。

---

### 场景 C：内网隔离容器 + VPN 登录节点（如 H3C 傲飞 / 沐曦集群）
- **特征**：
  - 需先连企业/集群 VPN（如 H3C iNode），且 VPN 只放行登录节点网段（如 `12.8.5.0/24`），计算节点端口映射 IP（如 `191.128.x.x`）无法直连；
  - 本机可 SSH 登录集群登录节点（如 `user@12.8.5.13`），且容器内能连回登录节点的集群内网 IP（如 `10.7.100.13:22`）。
- **标准解法（反向隧道 + `ProxyJump`）**：
  1. 先把本机公钥写入登录节点（`Host <name>-jump`，指向 `12.8.5.13`）实现跳板免密；
  2. 在容器持久化目录（如 `/private/xx/`）生成启动恢复脚本（可用 `bootstrap.build_container_reverse_tunnel_script()` 生成），包含：
     - 拉起容器内 `sshd`（监听 `2222`）并写入本机公钥；
     - 写入 `~/.curlrc`、`~/.wgetrc`、`~/.local-proxy.sh`、`~/.bashrc`；
     - 生成持久化容器隧道密钥（放持久化目录并授权到登录节点 `~/.ssh/authorized_keys`）；
     - 后台 `while true` 保活 `ssh -N -R <专属端口>:127.0.0.1:2222 <jump_user>@<jump_internal_ip>`；
  3. 本机 `~/.ssh/config` 写入 `Host <name>-dev`（`HostName 127.0.0.1`、`Port <专属端口>`、`ProxyJump <name>-jump`、`RemoteForward 7897 127.0.0.1:7897`）；
  4. 以后重建容器时，把平台「启动命令」设为 `bash -c "bash <持久化目录>/start_ssh_tunnel.sh && sleep infinity"` 即可零手动操作秒连。

---

### 场景 D：一次性/短时效跳板 Token（如 HiDevLab `ssh -J jt_xxx:TOKEN@...`）
- `bootstrap.py` 会自动识别进入 `--mode tunnel` 持久隧道模式：仅消耗 1 次跳板连接建立 `-L 22222` + `-R 7897` 主隧道，写入 `~/.ssh/config` 指向 `127.0.0.1:22222`，并保持隧道常驻。

---

### 场景 E：VPN 已连通但浏览器访问内网门户报 502（Clash Verge 冲突）
- **原因**：Windows 系统代理 `ProxyOverride` 缺少该内网段（如 `12.8.*`），浏览器把内网请求发给了 `127.0.0.1:7897`。
- **一键修复**：
  ```bash
  python bootstrap.py --bypass-proxy "12.8.*;60.28.74.250;123.150.16.130"
  ```
  立即写入注册表并触发 WinINet 刷新，无需重启浏览器或关闭 Clash。

---

### 场景 F：断网 / 休眠重连后远端 IDE 报 `context deadline exceeded` 或 `connection refused`
- **原因**：IDE 自带 SSH 抢占或僵尸化远端反代端口，断网后旧连接未释放、无自动重连。
- **一劳永逸方案（`proxy_keeper.py` 断网自愈守护）**：
  1. 在远端 `Machine/settings.json` 与 `/etc/environment` 使用独立反代端口（如 `17897`，与 IDE SSH 解耦，移除 `~/.ssh/config` 中同端口的 `RemoteForward`）；
  2. 启动并注册开机静默自启守护：
     ```bash
     python ssh-tunnel/proxy_keeper.py --hosts <别名1> <别名2> --local-port 7897 --remote-port 17897 --install-startup
     ```
  3. 断网重连后自动用纯 Python `/proc/net/tcp` 清理远端僵尸端口并重绑隧道，每 60 秒自动探活。

---

## 安全与验收底线
1. **绝不把真实密码、私钥或 API Key 写入仓库文件**；临时 askpass 文件必须在执行后自动删除。
2. 每次配置完成后必须给出实测结果：免密登录主机名 + 远端经 `7897` 访问 `https://github.com` 的 HTTP 状态码。
