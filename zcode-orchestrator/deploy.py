#!/usr/bin/env python3
"""Deploy Antigravity + ZCode (GLM-5.4) orchestrator plugin locally (Windows/Linux)
and/or to any remote SSH Linux server.

Requires `config.json` next to this script (copy `config.example.json` and fill in
your BigModel API keys first); deployment stops with a clear hint when it is missing.

Usage:
  python deploy.py local
  python deploy.py remote --ssh dev-remote
  python deploy.py remote --ssh dev-remote --live
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

PROJECT_ROOT = Path(__file__).resolve().parent
PLUGIN_NAME = "zcode-glm-delegator"
PLACEHOLDER_PREFIX = "YOUR_"
EXIT_CONFIG_NOT_READY = 2


def resolve_config_path(project_root: Path | None = None, allow_global_fallback: bool = False) -> Path | None:
    """Locate config.json next to deploy.py; optionally fall back to installed global plugin for remote deploys."""
    root = PROJECT_ROOT if project_root is None else Path(project_root)
    local_cfg = root / "config.json"
    if local_cfg.is_file():
        return local_cfg
    if allow_global_fallback and project_root is None:
        global_cfg = Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_NAME / "config.json"
        if global_cfg.is_file():
            return global_cfg
    return None


def check_deploy_config(project_root: Path | None = None, allow_global_fallback: bool = False) -> int:
    """Validate config.json before anything is deployed.

    Returns 0 when the file can be shipped. A missing or unparsable file prints an
    actionable hint (instead of a raw FileNotFoundError traceback) and returns a
    non-zero exit code; keys left as template placeholders only produce a warning.
    """
    root = PROJECT_ROOT if project_root is None else Path(project_root)
    cfg_path = resolve_config_path(project_root, allow_global_fallback=allow_global_fallback)
    if cfg_path is None:
        expected = root / "config.json"
        print(f"[错误] 未找到配置文件: {expected}", file=sys.stderr)
        print("请先完成以下步骤，再重新运行 deploy.py：", file=sys.stderr)
        print("  1. 将 config.example.json 复制为 config.json；", file=sys.stderr)
        print("  2. 编辑 config.json，把其中的占位符替换为你自己的 BigModel Coding Plan API Key。", file=sys.stderr)
        return EXIT_CONFIG_NOT_READY

    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"[错误] config.json 无法读取或不是合法的 JSON（{exc}），请对照 config.example.json 检查。", file=sys.stderr)
        return EXIT_CONFIG_NOT_READY

    providers = cfg.get("providers") if isinstance(cfg, dict) else None
    unfilled = [
        p.get("id") or f"providers[{idx}]"
        for idx, p in enumerate(providers or [])
        if not isinstance(p, dict) or not str(p.get("apiKey", "")).strip() or str(p.get("apiKey", "")).startswith(PLACEHOLDER_PREFIX)
    ]
    if unfilled:
        print("[提示] 以下 provider 的 apiKey 仍为空或占位符，切换到它时调用会失败: " + ", ".join(unfilled), file=sys.stderr)
    return 0


def find_local_zcode_assets() -> tuple[Path | None, Path | None]:
    """Locate local zcode.cjs and zcode-builtin.json for bundling/remote sync."""
    cjs_candidates = [
        Path(r"D:\zcode\resources\glm\zcode.cjs"),
        Path(r"C:\Program Files\ZCode\resources\glm\zcode.cjs"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "ZCode" / "resources" / "glm" / "zcode.cjs",
        Path.home() / ".local" / "share" / "zcode-runtime" / "zcode.cjs",
    ]
    builtin_candidates = [
        Path(r"D:\zcode\resources\config\provider\zcode-builtin.json"),
        Path(r"C:\Program Files\ZCode\resources\config\provider\zcode-builtin.json"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "ZCode" / "resources" / "config" / "provider" / "zcode-builtin.json",
        Path.home() / ".local" / "share" / "zcode-runtime" / "zcode-builtin.json",
        PROJECT_ROOT / "zcode-builtin.json",
    ]
    cjs = next((p for p in cjs_candidates if p.is_file()), None)
    builtin = next((p for p in builtin_candidates if p.is_file()), None)
    return cjs, builtin


def stage_plugin_dir(target_dir: Path, include_builtin: bool = True) -> None:
    """Copy plugin source + zcode_runner.py + config.json into target_dir."""
    if target_dir.exists():
        shutil.rmtree(target_dir)
    shutil.copytree(PROJECT_ROOT / "plugin", target_dir)

    scripts_dir = target_dir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(PROJECT_ROOT / "zcode_runner.py", scripts_dir / "zcode_runner.py")
    if (PROJECT_ROOT / "swarm_engine.py").is_file():
        shutil.copy2(PROJECT_ROOT / "swarm_engine.py", scripts_dir / "swarm_engine.py")
    cfg_src = resolve_config_path() or (PROJECT_ROOT / "config.json")
    if cfg_src.resolve() != (target_dir / "config.json").resolve():
        shutil.copy2(cfg_src, target_dir / "config.json")

    if include_builtin:
        _, builtin = find_local_zcode_assets()
        if builtin:
            shutil.copy2(builtin, target_dir / "zcode-builtin.json")


def deploy_local(live_test: bool = False) -> int:
    dest = Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_NAME
    print(f"[本地部署] 正在安装插件到: {dest}")
    stage_plugin_dir(dest, include_builtin=True)
    print("[OK] 已写入全局插件目录（Antigravity 2.0 桌面端与 Antigravity IDE 共用此目录，无需重复安装）。")

    runner = dest / "scripts" / "zcode_runner.py"
    cmd = [sys.executable, str(runner), "doctor"]
    if live_test:
        cmd.append("--live")
    print("\n[自检] 运行本机 doctor 检查...")
    res = subprocess.run(cmd)
    return res.returncode


def build_tar_bytes(files: list[tuple[Path, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for src, arcname in files:
            info = tf.gettarinfo(str(src), arcname=arcname)
            if arcname.endswith(".py"):
                info.mode = 0o755
            elif arcname.endswith("config.json"):
                info.mode = 0o600
            with open(src, "rb") as fh:
                tf.addfile(info, fh)
    return buf.getvalue()


def deploy_remote(
    ssh_host: str,
    sync_runtime: bool,
    live_test: bool,
    auto_install_node: bool = True,
) -> int:
    print(f"[远程部署] 目标 SSH 主机: {ssh_host}")

    # 1. Check basic connectivity & remote python3 (incl. AutoDL/conda paths)/node(>=24)/zcode
    probe_script = (
        "echo HOST=$(hostname); "
        "echo ARCH=$(uname -m); "
        "PY_BIN=$(command -v python3 || ls -1 /root/miniconda3/bin/python3 /opt/conda/bin/python3 /usr/local/bin/python3 /usr/bin/python3 2>/dev/null | head -n1 || true); "
        "if [ -n \"$PY_BIN\" ] && ! command -v python3 >/dev/null 2>&1 && [ -w /usr/local/bin ]; then ln -sf \"$PY_BIN\" /usr/local/bin/python3 2>/dev/null || true; fi; "
        "echo PY=$PY_BIN; "
        "NODE_BIN=$(ls -1 ~/.local/bin/node 2>/dev/null || command -v node || ls -1 ~/.nvm/versions/node/*/bin/node 2>/dev/null | head -n1 || true); "
        "echo NODE=$NODE_BIN; "
        "if [ -n \"$NODE_BIN\" ]; then echo NODE_VER=$($NODE_BIN -v 2>/dev/null || true); else echo NODE_VER=; fi; "
        "echo ZCODE=$(command -v zcode || true); "
        "echo RUNTIME=$([ -f ~/.local/share/zcode-runtime/zcode.cjs ] && echo yes || echo no)"
    )
    probe = subprocess.run(
        ["ssh", "-o", "ConnectTimeout=15", ssh_host, probe_script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if probe.returncode != 0:
        print(f"[失败] 无法 SSH 连接到 {ssh_host}:\n{probe.stderr}", file=sys.stderr)
        return probe.returncode

    info = {}
    for line in probe.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            info[k.strip()] = v.strip()
    print(
        f"[探测] 远端主机={info.get('HOST')} ({info.get('ARCH')}) | python3={info.get('PY') or 'MISSING'} | "
        f"node={info.get('NODE') or 'MISSING'} ({info.get('NODE_VER') or '-'}) | "
        f"zcode={info.get('ZCODE') or '未安装'} | runtime_cjs={info.get('RUNTIME')}"
    )

    # 2. Pack plugin + runner + config + builtin json
    cjs_path, builtin_path = find_local_zcode_assets()
    cfg_src = resolve_config_path(allow_global_fallback=True) or (PROJECT_ROOT / "config.json")
    plugin_files: list[tuple[Path, str]] = [
        (PROJECT_ROOT / "plugin" / "plugin.json", f"{PLUGIN_NAME}/plugin.json"),
        (PROJECT_ROOT / "plugin" / "README.md", f"{PLUGIN_NAME}/README.md"),
        (PROJECT_ROOT / "plugin" / "skills" / "glm" / "SKILL.md", f"{PLUGIN_NAME}/skills/glm/SKILL.md"),
        (PROJECT_ROOT / "zcode_runner.py", f"{PLUGIN_NAME}/scripts/zcode_runner.py"),
        (cfg_src, f"{PLUGIN_NAME}/config.json"),
    ]
    if (PROJECT_ROOT / "swarm_engine.py").is_file():
        plugin_files.append((PROJECT_ROOT / "swarm_engine.py", f"{PLUGIN_NAME}/scripts/swarm_engine.py"))
    if builtin_path:
        plugin_files.append((builtin_path, f"{PLUGIN_NAME}/zcode-builtin.json"))

    payload = build_tar_bytes(plugin_files)
    print(f"[上传] 正在同步 Antigravity 插件与调度脚本 ({len(payload) // 1024} KB)...")
    up = subprocess.run(
        [
            "ssh", ssh_host,
            f"mkdir -p ~/.gemini/config/plugins && rm -rf ~/.gemini/config/plugins/{PLUGIN_NAME} && "
            f"tar -xzf - -C ~/.gemini/config/plugins && chmod 600 ~/.gemini/config/plugins/{PLUGIN_NAME}/config.json",
        ],
        input=payload,
    )
    if up.returncode != 0:
        print("[失败] 插件上传失败。", file=sys.stderr)
        return up.returncode
    print(f"[OK] 已部署插件到远端 ~/.gemini/config/plugins/{PLUGIN_NAME}/")

    # 3. Sync portable zcode.cjs runtime if remote lacks zcode CLI & runtime
    need_runtime = sync_runtime and not info.get("ZCODE") and info.get("RUNTIME") != "yes"
    if need_runtime:
        if not cjs_path:
            print("[警告] 本机未找到 zcode.cjs，跳过运行时同步；请在远端手动安装 zcode。")
        else:
            rt_files = [(cjs_path, "zcode.cjs")]
            if builtin_path:
                rt_files.append((builtin_path, "zcode-builtin.json"))
            print(f"[打包] 正在压缩本机便携运行时 zcode.cjs 并同步到远端 ~/.local/share/zcode-runtime/ ...")
            rt_payload = build_tar_bytes(rt_files)
            print(f"[上传] 压缩后大小: {len(rt_payload) / (1024 * 1024):.2f} MB，开始传输...")
            up_rt = subprocess.run(
                [
                    "ssh", ssh_host,
                    "mkdir -p ~/.local/share/zcode-runtime && tar -xzf - -C ~/.local/share/zcode-runtime",
                ],
                input=rt_payload,
            )
            if up_rt.returncode != 0:
                print("[失败] 远端 zcode 运行时同步失败。", file=sys.stderr)
                return up_rt.returncode
            print("[OK] 已同步 zcode.cjs 运行时到远端 ~/.local/share/zcode-runtime/")

    def _node_major(ver: str) -> int:
        v = ver.strip().lstrip("v")
        try:
            return int(v.split(".", 1)[0])
        except ValueError:
            return 0

    need_node = not info.get("ZCODE") and _node_major(info.get("NODE_VER", "")) < 24
    if need_node:
        if not auto_install_node:
            print(
                f"\n[注意] 远端 Node.js 版本不足（当前: {info.get('NODE_VER') or '未安装'}，zcode.cjs 需要 Node >= 24）。"
                "请手动安装 Node 24 或去掉 --no-install-node 重跑。",
                file=sys.stderr,
            )
            return 1
        py_remote = info.get("PY") or "python3"
        print(f"\n[安装] 远端需要 Node.js >= 24（当前: {info.get('NODE_VER') or '未安装'}），正在自动安装 Node 24 LTS ({info.get('ARCH')})...")
        install_node_script = (
            "set -e\n"
            f"PY_BIN={py_remote}\n"
            "ARCH=$(uname -m)\n"
            "case \"$ARCH\" in\n"
            "  x86_64) NARCH=\"x64\" ;;\n"
            "  aarch64|arm64) NARCH=\"arm64\" ;;\n"
            "  *) echo \"Unsupported arch: $ARCH\"; exit 1 ;;\n"
            "esac\n"
            "VER=$( (curl --noproxy '*' -fsSL --max-time 20 https://npmmirror.com/mirrors/node/index.json "
            "|| curl -fsSL --max-time 20 https://nodejs.org/dist/index.json) | \"$PY_BIN\" -c "
            "\"import sys,json; data=json.load(sys.stdin); print(next(x['version'] for x in data if x['version'].startswith('v24.')))\")\n"
            "TAR=\"node-${VER}-linux-${NARCH}.tar.xz\"\n"
            "echo \"Downloading ${TAR}...\"\n"
            "curl --noproxy '*' -fSL --connect-timeout 15 --max-time 120 -o \"/tmp/${TAR}\" \"https://npmmirror.com/mirrors/node/${VER}/${TAR}\" "
            "|| curl -fSL --connect-timeout 15 --max-time 180 -o \"/tmp/${TAR}\" \"https://nodejs.org/dist/${VER}/${TAR}\"\n"
            "rm -rf ~/.local/node-dist && mkdir -p ~/.local/node-dist ~/.local/bin\n"
            "tar -xJf \"/tmp/${TAR}\" -C ~/.local/node-dist --strip-components=1\n"
            "rm -f \"/tmp/${TAR}\" ~/.zcode/cli/db/db.sqlite*\n"
            "ln -sf ~/.local/node-dist/bin/node ~/.local/bin/node\n"
            "ln -sf ~/.local/node-dist/bin/npm ~/.local/bin/npm\n"
            "ln -sf ~/.local/node-dist/bin/npx ~/.local/bin/npx\n"
            "grep -qF '$HOME/.local/bin' ~/.bashrc 2>/dev/null || sed -i '1i export PATH=\"$HOME/.local/bin:$PATH\"' ~/.bashrc\n"
            "echo \"Installed Node: $(~/.local/bin/node -v)\"\n"
        )
        inst = subprocess.run(["ssh", ssh_host, install_node_script])
        if inst.returncode != 0:
            print("[失败] 远端自动安装 Node 24 失败，请检查远端网络或代理。", file=sys.stderr)
            return inst.returncode

    # 4. Run remote doctor check
    py_remote = info.get("PY") or "python3"
    live_flag = " --live" if live_test else ""
    print("\n[自检] 正在远端执行 doctor 检查...")
    doc = subprocess.run(
        [
            "ssh", ssh_host,
            f"PATH=\"$HOME/.local/bin:/usr/local/bin:$PATH\" {py_remote} ~/.gemini/config/plugins/{PLUGIN_NAME}/scripts/zcode_runner.py doctor{live_flag}",
        ]
    )
    return doc.returncode


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="部署 Antigravity + ZCode (GLM-5.4) 协作插件")
    sub = parser.add_subparsers(dest="target", required=True)

    p_loc = sub.add_parser("local", help="部署到本机全局 Antigravity 插件目录（App & IDE 共用）")
    p_loc.add_argument("--live", action="store_true", help="部署后执行 GLM-5.4 真实连通性测试")

    p_rem = sub.add_parser("remote", help="一键部署到远程 SSH 服务器（含便携 ZCode 运行时与 Node 24 自动安装）")
    p_rem.add_argument("--ssh", required=True, help="~/.ssh/config 中的主机别名，例如 dev-remote")
    p_rem.add_argument("--no-sync-runtime", action="store_true", help="不上传本机 zcode.cjs（远端已自行装好 zcode 时可用）")
    p_rem.add_argument("--no-install-node", action="store_true", help="跳过远端自动安装 Node.js 24")
    p_rem.add_argument("--live", action="store_true", help="部署后在远端执行 GLM-5.4 真实连通性测试")

    args = parser.parse_args()
    rc = check_deploy_config(allow_global_fallback=(args.target == "remote"))
    if rc:
        return rc
    if args.target == "local":
        return deploy_local(live_test=args.live)
    return deploy_remote(
        args.ssh,
        sync_runtime=not args.no_sync_runtime,
        live_test=args.live,
        auto_install_node=not args.no_install_node,
    )


if __name__ == "__main__":
    raise SystemExit(main())
