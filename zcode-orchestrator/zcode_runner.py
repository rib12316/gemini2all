#!/usr/bin/env python3
"""Cross-platform ZCode GLM-5.4 task runner for Antigravity (Local Windows & Remote Linux SSH).

Automatically locates the ZCode runtime on whichever machine Antigravity is currently running:
  - Local Antigravity (Windows)  -> drives local Windows ZCode
  - Remote SSH Antigravity (Linux) -> drives ZCode on that remote Linux server

Always isolates model/provider selection via a temporary ZCODE_PERSONAL_PROVIDER_CONFIG_FILE
so the user's interactive ZCode Desktop settings are never modified, and supports automatic
primary -> backup BigModel Coding Plan API key failover.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import time


SCRIPT_DIR = Path(__file__).resolve().parent


def find_config_path(explicit: str | None = None) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"配置文件不存在: {p}")
        return p

    env_cfg = os.environ.get("ZCODE_ORCHESTRATOR_CONFIG")
    candidates = []
    if env_cfg:
        candidates.append(Path(env_cfg).expanduser())
    candidates += [
        SCRIPT_DIR / "config.json",
        SCRIPT_DIR.parent / "config.json",
        SCRIPT_DIR.parent.parent / "config.json",
        Path.home() / ".gemini" / "config" / "plugins" / "zcode-glm-delegator" / "config.json",
        Path.home() / ".local" / "share" / "zcode-runtime" / "config.json",
    ]
    for c in candidates:
        if c.is_file():
            return c.resolve()
    raise FileNotFoundError(
        "未找到 config.json，请通过 --config 或 ZCODE_ORCHESTRATOR_CONFIG 指定。"
    )


def load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def mask_key(key: str) -> str:
    if not key or len(key) <= 10:
        return "***"
    return f"{key[:6]}...{key[-4:]}"


def find_node_binary() -> str | None:
    if os.environ.get("ZCODE_NODE_BIN"):
        p = Path(os.environ["ZCODE_NODE_BIN"]).expanduser()
        if p.is_file():
            return str(p)
    found = shutil.which("node")
    if found:
        return found

    # Common non-PATH locations on Linux (nvm / fnm / volta / local)
    home = Path.home()
    posix_globs = [
        home / ".nvm" / "versions" / "node",
        home / ".local" / "share" / "fnm" / "node-versions",
    ]
    for base in posix_globs:
        if base.is_dir():
            versions = sorted(base.iterdir(), reverse=True)
            for ver in versions:
                for cand in (ver / "bin" / "node", ver / "installation" / "bin" / "node"):
                    if cand.is_file():
                        return str(cand)

    for cand in (
        home / ".volta" / "bin" / "node",
        home / ".local" / "bin" / "node",
        Path("/usr/local/bin/node"),
        Path("/usr/bin/node"),
        Path(r"C:\Program Files\nodejs\node.exe"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def _windows_registry_zcode_dirs() -> list[Path]:
    if os.name != "nt":
        return []
    dirs: list[Path] = []
    try:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for sub in (
                r"Software\Microsoft\Windows\CurrentVersion\Uninstall",
                r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
            ):
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        for idx in range(winreg.QueryInfoKey(key)[0]):
                            name = winreg.EnumKey(key, idx)
                            try:
                                with winreg.OpenKey(key, name) as sk:
                                    dn = ""
                                    try:
                                        dn = str(winreg.QueryValueEx(sk, "DisplayName")[0])
                                    except OSError:
                                        pass
                                    if "zcode" in dn.lower() or "zcode" in name.lower():
                                        try:
                                            loc = str(winreg.QueryValueEx(sk, "InstallLocation")[0])
                                            if loc:
                                                dirs.append(Path(loc))
                                        except OSError:
                                            pass
                            except OSError:
                                pass
                except OSError:
                    pass
    except Exception:
        pass
    return dirs


def find_builtin_provider_config(zcode_cjs: Path | None = None) -> Path | None:
    env_builtin = os.environ.get("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE") or os.environ.get(
        "ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE"
    )
    if env_builtin:
        p = Path(env_builtin).expanduser()
        if p.is_file():
            return p.resolve()

    candidates: list[Path] = []
    if zcode_cjs:
        candidates += [
            zcode_cjs.parent / "zcode-builtin.json",
            zcode_cjs.parent / "provider" / "zcode-builtin.json",
            zcode_cjs.parent.parent / "config" / "provider" / "zcode-builtin.json",
        ]
    candidates += [
        SCRIPT_DIR / "zcode-builtin.json",
        SCRIPT_DIR.parent / "zcode-builtin.json",
        Path.home() / ".local" / "share" / "zcode-runtime" / "zcode-builtin.json",
        Path.home() / ".gemini" / "config" / "plugins" / "zcode-glm-delegator" / "zcode-builtin.json",
    ]
    for d in _windows_registry_zcode_dirs():
        candidates.append(d / "resources" / "config" / "provider" / "zcode-builtin.json")
    for c in candidates:
        if c.is_file():
            return c.resolve()
    return None


def find_zcode_runtime() -> dict:
    """Resolve how to invoke zcode on the current host (Windows or Linux)."""
    # 1. Explicit ZCODE_CJS
    if os.environ.get("ZCODE_CJS"):
        cjs = Path(os.environ["ZCODE_CJS"]).expanduser()
        if cjs.is_file():
            node = find_node_binary()
            if not node:
                raise RuntimeError(f"找到 ZCODE_CJS ({cjs})，但未找到 node 可执行文件")
            return {
                "kind": "node-cjs",
                "cmd": [node, str(cjs.resolve())],
                "cjs": cjs.resolve(),
                "builtin_cfg": find_builtin_provider_config(cjs.resolve()),
            }

    # 2. Explicit ZCODE_BIN
    if os.environ.get("ZCODE_BIN"):
        zbin = Path(os.environ["ZCODE_BIN"]).expanduser()
        if zbin.is_file():
            return {
                "kind": "binary",
                "cmd": [str(zbin.resolve())],
                "cjs": None,
                "builtin_cfg": find_builtin_provider_config(None),
            }

    # 3. `zcode` on PATH
    on_path = shutil.which("zcode")
    if on_path:
        return {
            "kind": "binary",
            "cmd": [on_path],
            "cjs": None,
            "builtin_cfg": find_builtin_provider_config(None),
        }

    # 4. Known zcode.cjs bundle locations (Windows desktop / Linux synced runtime)
    cjs_candidates: list[Path] = [
        Path.home() / ".local" / "share" / "zcode-runtime" / "zcode.cjs",
        Path.home() / ".zcode" / "runtime" / "zcode.cjs",
        SCRIPT_DIR / "runtime" / "zcode.cjs",
    ]
    if os.name == "nt":
        for d in _windows_registry_zcode_dirs():
            cjs_candidates.append(d / "resources" / "glm" / "zcode.cjs")
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        cjs_candidates += [
            Path(r"D:\zcode\resources\glm\zcode.cjs"),
            Path(r"C:\Program Files\ZCode\resources\glm\zcode.cjs"),
            local_app / "Programs" / "ZCode" / "resources" / "glm" / "zcode.cjs",
        ]
    else:
        cjs_candidates += [
            Path("/opt/ZCode/resources/glm/zcode.cjs"),
            Path("/usr/local/lib/zcode/zcode.cjs"),
        ]

    for cjs in cjs_candidates:
        if cjs.is_file():
            node = find_node_binary()
            if not node:
                raise RuntimeError(f"已找到 {cjs}，但当前机器未安装 Node.js (>= 20)。")
            return {
                "kind": "node-cjs",
                "cmd": [node, str(cjs.resolve())],
                "cjs": cjs.resolve(),
                "builtin_cfg": find_builtin_provider_config(cjs.resolve()),
            }

    # 5. Non-PATH Linux/macOS CLI binaries
    if os.name != "nt":
        home = Path.home()
        for b in (
            home / ".local" / "bin" / "zcode",
            home / ".npm-global" / "bin" / "zcode",
            Path("/usr/local/bin/zcode"),
        ):
            if b.is_file():
                return {
                    "kind": "binary",
                    "cmd": [str(b)],
                    "cjs": None,
                    "builtin_cfg": find_builtin_provider_config(None),
                }

    raise RuntimeError(
        "当前机器未找到 ZCode 运行时。\n"
        "  - 本地 Windows：请确认已安装 ZCode 桌面端，或设置环境变量 ZCODE_CJS / ZCODE_BIN。\n"
        "  - 远程 Linux：请在本地运行 `python deploy.py --ssh <你的SSH别名>` 一键同步运行时与技能。"
    )


def build_personal_provider_config(
    providers: list[dict], active_provider_id: str, model: str, reasoning_level: str | None
) -> dict:
    provider_rules = []
    provider_order = []
    for p in providers:
        pid = p["id"]
        provider_order.append(pid)
        provider_rules.append(
            {
                "providerId": pid,
                "templateId": p.get("templateId", "bigmodel-api"),
                "providerName": p.get("name", pid),
                "config": {
                    "group": "standard-personal",
                    "access": {
                        "type": "zhipu-coding-plan-api-key",
                        "apiKey": p["apiKey"],
                    },
                    "personalModelIds": [],
                    "modelOrder": [],
                },
            }
        )

    selection: dict = {
        "providerId": active_provider_id,
        "modelId": model,
    }
    if reasoning_level:
        selection["options"] = {"reasoningLevel": reasoning_level}

    return {
        "schemaVersion": 1,
        "config": {
            "providerOrder": provider_order,
            "providerConfigRules": {"providerRules": provider_rules},
            "modelConfigRules": {
                "providerModelRules": [],
                "manualProviderModelRules": [],
            },
            "defaultModelSelection": selection,
        },
    }


def should_failover(returncode: int, stdout: str, stderr: str, keywords: list[str]) -> bool:
    if returncode == 0 or returncode == 124:
        # 0 = success; 124 = execution timeout (never retry the whole task on backup key)
        return False
    combined = f"{stdout}\n{stderr}".lower()
    if any(kw.lower() in combined for kw in keywords):
        return True
    # Also fail over if CLI exited non-zero without producing a valid JSON response
    try:
        parsed = json.loads(stdout.strip()) if stdout.strip() else {}
        if isinstance(parsed, dict) and parsed.get("response"):
            return False
    except ValueError:
        pass
    return True


def redact_secrets(text: str, providers: list[dict]) -> str:
    out = text
    for p in providers:
        key = p.get("apiKey", "")
        if key:
            out = out.replace(key, mask_key(key))
    return out


def parse_zcode_json(stdout: str) -> dict | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        # Handle any leading diagnostic lines before JSON object
        idx = text.find("{")
        while idx != -1:
            try:
                return json.loads(text[idx:])
            except ValueError:
                idx = text.find("{", idx + 1)
    return None


def run_once(
    runtime: dict,
    providers: list[dict],
    active_provider: dict,
    prompt: str,
    cwd: str,
    model: str,
    reasoning: str | None,
    mode: str,
    attachments: list[str],
    resume: str | None,
    cont: bool,
    timeout: int,
) -> tuple[int, str, str, dict | None]:
    cfg_payload = build_personal_provider_config(
        providers=providers,
        active_provider_id=active_provider["id"],
        model=model,
        reasoning_level=reasoning,
    )

    fd, tmp_path = tempfile.mkstemp(prefix="zcode-provider-", suffix=".json")
    try:
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg_payload, fh, ensure_ascii=False)

        env = os.environ.copy()
        env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"] = tmp_path
        if runtime.get("builtin_cfg"):
            env["ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE"] = str(runtime["builtin_cfg"])
            env["ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"] = str(runtime["builtin_cfg"])

        cmd = list(runtime["cmd"]) + [
            "-p",
            prompt,
            "--cwd",
            cwd,
            "--mode",
            mode,
            "--json",
            "--no-color",
        ]
        if resume:
            cmd += ["--resume", resume]
        elif cont:
            cmd += ["--continue"]
        for att in attachments:
            cmd += ["--attach", str(Path(att).expanduser().resolve())]

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        stdout = redact_secrets(proc.stdout or "", providers)
        stderr = redact_secrets(proc.stderr or "", providers)
        parsed = parse_zcode_json(stdout)
        return proc.returncode, stdout, stderr, parsed
    finally:
        try:
            Path(tmp_path).unlink(missing_ok=True)
        except OSError:
            pass


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg_path = find_config_path(args.config)
    cfg = load_config(cfg_path)
    info = {
        "hostname": socket.gethostname(),
        "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": sys.version.split()[0],
        "config_path": str(cfg_path),
        "model": cfg.get("model", "GLM-5.4"),
        "reasoning_level": cfg.get("reasoning_level", "high"),
        "default_mode": cfg.get("default_mode", "yolo"),
        "providers": [
            {"id": p["id"], "apiKey": mask_key(p.get("apiKey", ""))}
            for p in cfg.get("providers", [])
        ],
        "node": find_node_binary(),
    }
    try:
        rt = find_zcode_runtime()
        info["runtime_kind"] = rt["kind"]
        info["runtime_cmd"] = rt["cmd"]
        info["builtin_cfg"] = str(rt["builtin_cfg"]) if rt["builtin_cfg"] else None
        info["runtime_ok"] = True
    except Exception as exc:
        info["runtime_ok"] = False
        info["runtime_error"] = str(exc)

    if args.live and info.get("runtime_ok"):
        rt = find_zcode_runtime()
        providers = cfg.get("providers", [])
        live_results = []
        for p in providers:
            t0 = time.time()
            rc, out, err, parsed = run_once(
                runtime=rt,
                providers=providers,
                active_provider=p,
                prompt="Reply with exactly: OK_GLM54",
                cwd=str(Path.cwd()),
                model=cfg.get("model", "GLM-5.4"),
                reasoning="low",
                mode="plan",
                attachments=[],
                resume=None,
                cont=False,
                timeout=60,
            )
            live_results.append(
                {
                    "provider": p["id"],
                    "ok": rc == 0 and bool(parsed and parsed.get("response")),
                    "elapsed_sec": round(time.time() - t0, 2),
                    "response": (parsed or {}).get("response", "").strip()[:120],
                    "stderr": err.strip()[:240] if rc != 0 else "",
                }
            )
        info["live_checks"] = live_results

    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print("=== ZCode GLM-5.4 Orchestrator Doctor ===")
        print(f"Host         : {info['hostname']} ({info['platform']})")
        print(f"Config       : {info['config_path']}")
        print(f"Model        : {info['model']} (reasoning={info['reasoning_level']}, mode={info['default_mode']})")
        print(f"Node.js      : {info['node'] or 'NOT FOUND'}")
        if info["runtime_ok"]:
            print(f"ZCode Runtime: [{info['runtime_kind']}] {' '.join(info['runtime_cmd'])}")
            print(f"Builtin Cfg  : {info['builtin_cfg'] or 'auto'}")
        else:
            print(f"ZCode Runtime: ERROR - {info['runtime_error']}")
        print("Providers (priority order):")
        for idx, p in enumerate(info["providers"], 1):
            print(f"  {idx}. {p['id']} ({p['apiKey']})")
        if "live_checks" in info:
            print("Live Checks:")
            for lc in info["live_checks"]:
                status = "OK" if lc["ok"] else "FAIL"
                print(f"  - {lc['provider']}: [{status}] ({lc['elapsed_sec']}s) {lc['response'] or lc['stderr']}")
    return 0 if info.get("runtime_ok") else 1


def cmd_toggle(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).expanduser().resolve()
    marker = cwd / ".glm-mode"
    if args.state == "on":
        marker.write_text(
            json.dumps(
                {"enabled": True, "model": "GLM-5.4", "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"[ON] 已为当前项目开启 GLM-5.4 协作标记: {marker}")
    elif args.state == "off":
        marker.unlink(missing_ok=True)
        print(f"[OFF] 已关闭当前项目的 GLM-5.4 协作标记: {cwd}")
    else:
        enabled = marker.exists()
        print(f"[STATUS] {cwd} -> {'ON (.glm-mode 存在)' if enabled else 'OFF (默认关闭)'}")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg_path = find_config_path(args.config)
    cfg = load_config(cfg_path)

    if args.prompt_file:
        prompt = Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    elif args.prompt:
        prompt = args.prompt
    elif not sys.stdin.isatty():
        prompt = sys.stdin.read()
    else:
        raise SystemExit("错误: 必须通过 -p/--prompt、--prompt-file 或 stdin 提供任务指令。")

    prompt = prompt.strip()
    if not prompt:
        raise SystemExit("错误: 任务指令不能为空。")

    # Optional explicit remote dispatch over SSH when invoked locally with --ssh
    if args.ssh:
        remote_cmd = [
            "ssh",
            args.ssh,
            "python3",
            "~/.gemini/config/plugins/zcode-glm-delegator/scripts/zcode_runner.py",
            "run",
            "--cwd",
            args.cwd,
            "--mode",
            args.mode or cfg.get("default_mode", "yolo"),
            "--model",
            args.model or cfg.get("model", "GLM-5.4"),
            "--reasoning",
            args.reasoning or cfg.get("reasoning_level", "high"),
            "--timeout",
            str(args.timeout or cfg.get("timeout_seconds", 600)),
        ]
        if args.resume:
            remote_cmd += ["--resume", args.resume]
        elif args.cont:
            remote_cmd += ["--continue"]
        if args.json:
            remote_cmd += ["--json"]
        proc = subprocess.run(remote_cmd, input=prompt, text=True, encoding="utf-8")
        return proc.returncode

    runtime = find_zcode_runtime()
    providers = cfg.get("providers", [])
    if not providers:
        raise RuntimeError("config.json 中未配置任何 providers。")

    if args.provider:
        selected = [p for p in providers if p["id"] == args.provider]
        if not selected:
            raise RuntimeError(f"未在 config.json 中找到 provider: {args.provider}")
    else:
        selected = providers

    cwd = str(Path(args.cwd).expanduser().resolve())
    model = args.model or cfg.get("model", "GLM-5.4")
    reasoning = args.reasoning or cfg.get("reasoning_level", "high")
    mode = args.mode or cfg.get("default_mode", "yolo")
    timeout = int(args.timeout or cfg.get("timeout_seconds", 600))
    failover_keywords = cfg.get("failover_error_keywords", [])

    attempts = []
    last_rc = 1
    last_parsed = None
    last_stdout = ""
    last_stderr = ""
    used_provider = selected[0]["id"]

    for idx, prov in enumerate(selected):
        used_provider = prov["id"]
        t0 = time.time()
        try:
            rc, stdout, stderr, parsed = run_once(
                runtime=runtime,
                providers=providers,
                active_provider=prov,
                prompt=prompt,
                cwd=cwd,
                model=model,
                reasoning=reasoning,
                mode=mode,
                attachments=args.attach or [],
                resume=args.resume,
                cont=args.cont,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            rc, stdout, stderr, parsed = 124, "", f"Execution timed out after {timeout}s", None

        elapsed = round(time.time() - t0, 2)
        last_rc, last_stdout, last_stderr, last_parsed = rc, stdout, stderr, parsed
        attempts.append({"provider": used_provider, "rc": rc, "elapsed_sec": elapsed})

        if rc == 0 and parsed is not None:
            break

        has_next = idx + 1 < len(selected)
        if has_next and should_failover(rc, stdout, stderr, failover_keywords):
            print(
                f"[failover] {used_provider} 失败 (rc={rc})，自动切换到备用 API: {selected[idx + 1]['id']} ...",
                file=sys.stderr,
            )
            continue
        break

    result = {
        "ok": last_rc == 0,
        "host": socket.gethostname(),
        "platform": platform.system(),
        "cwd": cwd,
        "provider": used_provider,
        "model": model,
        "reasoning_level": reasoning,
        "mode": mode,
        "sessionId": (last_parsed or {}).get("sessionId"),
        "response": (last_parsed or {}).get("response") if last_parsed else last_stdout,
        "usage": (last_parsed or {}).get("usage"),
        "attempts": attempts,
        "stderr": last_stderr if last_rc != 0 else "",
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"=== ZCode ({model} @ {used_provider} | {socket.gethostname()}) ===")
        if result["sessionId"]:
            print(f"Session: {result['sessionId']}")
        print(result["response"] or "(无响应文本)")
        if last_rc != 0 and last_stderr:
            print(f"\n[STDERR]\n{last_stderr}", file=sys.stderr)

    return 0 if last_rc == 0 else (last_rc or 1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zcode_runner.py",
        description="Antigravity -> ZCode (GLM-5.4) 跨平台本地/远程调度器",
    )
    parser.add_argument("--config", help="自定义 config.json 路径")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_run = sub.add_parser("run", help="向当前机器（本地或远程）的 ZCode GLM-5.4 派发开发任务")
    p_run.add_argument("-p", "--prompt", help="任务指令文本")
    p_run.add_argument("--prompt-file", help="从文件读取任务指令（推荐用于长规格说明）")
    p_run.add_argument("--cwd", default=".", help="目标项目目录（默认当前目录）")
    p_run.add_argument("--attach", action="append", help="附带设计文档/规格文件路径（可重复）")
    p_run.add_argument("--mode", choices=["yolo", "build", "edit", "plan", "guarded"], help="权限模式")
    p_run.add_argument("--model", help="覆盖模型 ID（默认 GLM-5.4）")
    p_run.add_argument("--reasoning", choices=["low", "high", "max"], help="推理强度（默认 high）")
    p_run.add_argument("--provider", help="强制指定 provider id（跳过自动主备切换）")
    p_run.add_argument("--resume", help="续接指定 ZCode sessionId (sess_...)")
    p_run.add_argument("-c", "--continue", dest="cont", action="store_true", help="续接当前目录最近会话")
    p_run.add_argument("--timeout", type=int, help="超时时间（秒，默认 600）")
    p_run.add_argument("--ssh", help="可选：显式通过 SSH 转发到指定远程主机执行")
    p_run.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_run.set_defaults(func=cmd_run)

    p_doc = sub.add_parser("doctor", help="检查当前机器（本地/远程）ZCode 运行时与模型配置")
    p_doc.add_argument("--live", action="store_true", help="执行真实 GLM-5.4 连通性测试（逐个测试主备 Key）")
    p_doc.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_doc.set_defaults(func=cmd_doctor)

    p_tog = sub.add_parser("toggle", help="在项目目录开关 .glm-mode 标记文件")
    p_tog.add_argument("state", choices=["on", "off", "status"], help="on / off / status")
    p_tog.add_argument("--cwd", default=".", help="项目目录（默认当前目录）")
    p_tog.set_defaults(func=cmd_toggle)

    return parser


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
