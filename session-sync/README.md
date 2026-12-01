# session-sync：Antigravity 同账号跨设备会话与 Artifacts 同步（Google 云盘）

Antigravity 即使登录同一个 Google 账号，聊天会话和生成的 Artifacts 产物默认也只保存在每台电脑本地（`~/.gemini/antigravity` 与 `~/.gemini/antigravity-ide`）。

本模块通过 **Google 云端硬盘（Google Drive）** 实现**桌面端 2.0 + Antigravity IDE 双端会话、Artifacts 产物、置顶/星标注解与项目关联**的跨电脑增量双向同步（纯 Python 标准库，零第三方依赖）。

---

## 核心特性

1. **双端全覆盖**：同时同步 **Antigravity 2.0 桌面端**（`antigravity`）与 **Antigravity IDE**（`antigravity-ide`）的全部会话、Markdown/图片 Artifacts（`brain/<id>/`）、自定义标题/星标/置顶（`annotations/`）及关联项目元数据。
2. **SQLite 热备份与安全合并**：
   - `push` 时使用 SQLite 原生在线 `backup()` 接口做快照，即使 Antigravity 开着也不会拷坏 WAL 数据库；
   - `pull` 时按 `(step_count, last_modified_time)` 增量比对，**绝不用旧版本覆盖步数更多的新会话**；两台电脑各自新建的会话自动并存合并！
   - 自动检测 Antigravity 是否正在运行，防止运行中内存缓存冲掉新拉取的会话列表，并自动重置缓存索引 `agyhub_summaries_proto.pb`。
3. **跨电脑路径自动映射**：如果电脑 A 用户名是 `C:\Users\lenovo`，电脑 B 是 `C:\Users\work`（甚至 macOS/Linux），`pull` 时会自动重映射工作区 URI 中的用户主目录前缀（也支持 `--map-path OLD=NEW` 自定义盘符映射）。
4. **支持两种 Google 云盘接入方式**：
   - **方式 A（推荐 · 零配置）**：两台电脑安装并登录官方 **Google 云端硬盘桌面版（Google Drive for Desktop）**，脚本自动识别挂载盘（如 `G:\我的云端硬盘\AntigravitySessionSync` 或 `G:\My Drive\AntigravitySessionSync`），开箱即用！
   - **方式 B（免装桌面客户端 · 直连 Google Drive API）**：对于没装云盘客户端的电脑，支持纯脚本 OAuth 2.0 浏览器登录直连 Google Drive REST API v3（自动走本机 Clash Verge `7897` 等代理）。

---

## 快速使用

### 方案 A：使用 Google 云端硬盘桌面版（最省心，零配置）

1. 在电脑 A 和电脑 B 安装登录同一个账号的 **Google 云端硬盘桌面版**（确保出现 `我的云端硬盘` / `My Drive` 盘符）。
2. **离开电脑 A 前**：双击 `Sync-Sessions.cmd`（或执行 `python sync.py push`）。
3. **打开电脑 B 后（启动 Antigravity 之前）**：双击 `Sync-Sessions.cmd`（或执行 `python sync.py pull` / `python sync.py sync`），再打开 Antigravity 即可看到全部历史会话并无缝接着聊！

（如果云盘目录在自定义位置，可传 `--dir "D:\GoogleDrive\AntigravitySessionSync"` 或设置环境变量 `AGY_SYNC_DIR`。）

### 方案 B：免安装客户端，纯脚本直连 Google Drive API

1. 在 [Google Cloud Console](https://console.cloud.google.com/) 启用 **Google Drive API**，创建一个 **Desktop App（桌面应用）** 类型的 OAuth 客户端，下载 JSON 为 `client_secret.json`（已被 `.gitignore` 保护）。
2. 在每台电脑首次执行一次浏览器授权（自动检测本机 `7897`/`7890` 代理）：
   ```bash
   python session-sync/sync.py auth --client-secret path/to/client_secret.json
   ```
   授权令牌会加密权限保存在本机 `~/.gemini/session-sync-gdrive-token.json`，之后无需再传 `--client-secret`。
3. 日常同步：
   ```bash
   # 查看本机与云端会话差异
   python session-sync/sync.py status

   # 双向增量同步（先拉取云端更新，再上传本机新增/更新；pull 时请先关闭 Antigravity）
   python session-sync/sync.py sync

   # 仅上传本机新会话（Antigravity 开着也能随时安全 push！）
   python session-sync/sync.py push

   # 仅拉取云端新会话（若两台电脑代码盘符不同，可加 --map-path 映射）
   python session-sync/sync.py pull --map-path "file:///e%3A/=file:///d%3A/"
   ```
