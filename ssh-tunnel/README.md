# ssh-tunnel：持久 SSH 隧道 + 本地代理反代

用**一条**临时的 `ssh -J ...` 命令，换取一条长期在线的本地 SSH 入口，并把本机代理反向暴露给远端开发机。
Antigravity IDE 之后只需连接别名 `dev-remote`，不再依赖平台临时 Token。

## 原理

```
本地 Windows                                   远端开发机
─────────────                                  ─────────────────────
Antigravity IDE ──▶ 127.0.0.1:22222 ══╗
                                       ║  ssh -N -L 22222:127.0.0.1:<远端SSH端口>
                                       ║      -R 7897:127.0.0.1:7897   (经跳板 -J)
Clash Verge 127.0.0.1:7897 ◀═══════════╨◀── 远端 127.0.0.1:7897
```

1. **一次临时 `ssh -J`**：`tunnel.py` 解析你从云平台复制的临时连接命令（含跳板 Token），
   用它建立起一条 `ssh -N` 的长连接隧道。Token 只在建立隧道时用一次。
2. **持久本地隧道 `-L 22222`**：隧道把本地 `127.0.0.1:22222` 映射到远端的 SSH 端口。
   之后 IDE 连接 `127.0.0.1:22222` 走的就是这条已认证的链路，等价于直连远端 SSH，
   因此使用你自己的 `~/.ssh/id_rsa` 即可免密登录，临时 Token 过期也不受影响。
3. **本地代理反代 `-R 7897`**：隧道同时把远端 `127.0.0.1:7897` 反向映射到本地 Clash Verge 的
   `127.0.0.1:7897`。远端的 `curl` / `wget` / `pip` / `npm` 把代理指向本机回环地址即可出网，
   无需在远端额外部署代理，也不开放任何对外监听（两端均绑定 `127.0.0.1`）。

隧道窗口保持打开即持续有效；`Ctrl+C` 关闭隧道。

## 前置条件

- 本地已安装 OpenSSH 客户端（Windows 自带即可），并已生成 `~/.ssh/id_rsa` 密钥对。
- 本地 Clash Verge 正在运行，mixed-port 为 `7897`。
- 远端 `~/.ssh/authorized_keys` 已包含你的公钥（首次可能需要输入一次目标机密码，脚本会自动完成后续免密）。

## 使用方式

```bash
# 方式 A：直接把平台临时命令跟在后面
python tunnel.py ssh -J <user>:<TOKEN>@<jump-host>:<jump-port> -p <remote-ssh-port> <user>@<host>

# 方式 B：不带命令，进入交互模式后粘贴
python tunnel.py

# Windows：双击 Start-DevTunnel.cmd（等价于 python tunnel.py %*）
```

隧道建立后，在 Antigravity IDE 的 Remote-SSH 中连接 `dev-remote` 即可。
若本地 `22222` 已在监听，脚本不会重复建隧道，只做一次免密与代理连通性检测。

## CLI 参数

启动器自身的选项会被消费，其余 token 原样视为粘贴的 `ssh` 命令（`parse_known_args`）。

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--alias` | `dev-remote`（可用环境变量 `DEV_TUNNEL_ALIAS` 覆盖） | IDE 连接别名，即 `~/.ssh/config` 中的 `Host` 名，用于建好后的免密/代理自检 |
| `--local-port` | `22222` | 本地 SSH 入口端口 `127.0.0.1:<port>` |
| `--proxy-port` | `7897` | 本地代理端口（Clash Verge mixed-port） |
| `--remote-proxy-port` | `7897` | 远端反向代理监听端口 `127.0.0.1:<port>` |

示例：

```bash
python tunnel.py --alias dev-remote --local-port 22222 --proxy-port 7897 --remote-proxy-port 7897 \
                 ssh -J <user>:<TOKEN>@<jump-host>:<jump-port> -p <remote-ssh-port> <user>@<host>
```

粘贴的 `ssh` 命令中可识别 `-J`（跳板）、`-p`（端口）、`-l`（用户）、`-i`（私钥）；
从网页/聊天工具复制时带上的 Markdown 转义（`\_`、`\@`）会自动还原。
不接受在 SSH 命令后附加远端执行命令。

## 本地 `~/.ssh/config` 模板

```
Host dev-remote
    HostName 127.0.0.1
    Port 22222
    User <remote-user>
    IdentityFile ~/.ssh/id_rsa
    IdentitiesOnly yes
    ServerAliveInterval 20
    ServerAliveCountMax 3
```

## 远端代理配置示例

端口与 `--remote-proxy-port` 保持一致；如本地代理开启了认证，使用
`http://<proxy-user>:<proxy-password>@127.0.0.1:<port>`。

`~/.curlrc`

```
proxy = http://127.0.0.1:7897
```

`~/.wgetrc`

```
http_proxy = http://127.0.0.1:7897
https_proxy = http://127.0.0.1:7897
no_proxy = localhost,127.0.0.1,::1
```

`/etc/environment`（需重新登录生效）

```
http_proxy="http://127.0.0.1:7897"
https_proxy="http://127.0.0.1:7897"
HTTP_PROXY="http://127.0.0.1:7897"
HTTPS_PROXY="http://127.0.0.1:7897"
no_proxy="localhost,127.0.0.1,::1"
NO_PROXY="localhost,127.0.0.1,::1"
```

验证：

```bash
curl -sI --max-time 8 https://www.example.com | head -n 1
```

## 安全说明

- 临时 Token 仅用于建立隧道，请勿写入任何文件或提交到仓库；过期后重新复制新命令再运行脚本。
- 隧道两端均只绑定 `127.0.0.1`，不会把 SSH 入口或代理暴露给局域网/公网。
- 隧道关闭后，本地 `22222` 与远端 `7897` 均随之不可用。
