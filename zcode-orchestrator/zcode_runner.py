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
import concurrent.futures
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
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


def get_rollout_dir() -> Path:
    zcode_home = os.environ.get("ZCODE_HOME")
    base = Path(zcode_home).expanduser() if zcode_home else (Path.home() / ".zcode")
    return base / "cli" / "rollout"


def format_tokens(count: int) -> str:
    if count >= 1_000_000:
        return f"{count / 1_000_000:.2f}M"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def summarize_tool_calls(tool_calls: list[dict], max_items: int = 5) -> str:
    if not tool_calls:
        return "final-reply"
    items: list[str] = []
    for tc in tool_calls[:max_items]:
        if not isinstance(tc, dict):
            continue
        name = str(tc.get("toolName") or tc.get("name") or "tool")
        inp = tc.get("input") or tc.get("args") or {}
        target = ""
        if isinstance(inp, dict):
            fp = inp.get("file_path") or inp.get("path")
            if fp:
                target = Path(str(fp)).name
            elif inp.get("command"):
                cmd_s = " ".join(str(inp["command"]).split())
                target = cmd_s[:42] + ("…" if len(cmd_s) > 42 else "")
            elif inp.get("pattern"):
                target = str(inp["pattern"])[:32]
        items.append(f"{name}({target})" if target else name)
    if len(tool_calls) > max_items:
        items.append(f"+{len(tool_calls) - max_items} more")
    return ", ".join(items)


def extract_rollout_usage(entry: dict) -> dict[str, int]:
    resp = entry.get("response") if isinstance(entry.get("response"), dict) else {}
    u = resp.get("usage") or entry.get("usage") or {}
    if not u and isinstance(resp.get("body"), dict):
        u = resp["body"].get("usage") or {}
    if not isinstance(u, dict):
        u = {}
    return {
        "input": int(u.get("inputTokens", u.get("input_tokens", 0)) or 0),
        "output": int(u.get("outputTokens", u.get("output_tokens", 0)) or 0),
        "cache_read": int(u.get("cacheReadTokens", u.get("cache_read_input_tokens", 0)) or 0),
    }


def format_rollout_turn(
    entry: dict,
    turn_idx: int,
    elapsed_sec: float | None = None,
    label: str = "GLM-5.4",
) -> tuple[str, dict[str, int]]:
    resp = entry.get("response") if isinstance(entry.get("response"), dict) else {}
    dur_ms = int(entry.get("durationMs") or 0)
    tools_str = summarize_tool_calls(resp.get("toolCalls") or [])
    usage = extract_rollout_usage(entry)

    prefix = f"[{label} | {format_elapsed(elapsed_sec)}]" if elapsed_sec is not None else f"[{label}]"
    tok_str = (
        f"in={format_tokens(usage['input'])}"
        f"(cache={format_tokens(usage['cache_read'])}) "
        f"out={format_tokens(usage['output'])}"
    )
    line = f"{prefix} Turn #{turn_idx} ({dur_ms / 1000:.1f}s) | {tools_str} | tok: {tok_str}"
    note = " ".join(str(resp.get("text") or "").split())
    if note:
        snippet = note[:110] + ("…" if len(note) > 110 else "")
        line += f"\n    └─ {snippet}"
    return line, usage


class LiveProgressWatcher:
    """Tails ZCode's rollout JSONL in real time and emits compact turn progress to stderr."""

    def __init__(
        self,
        model_label: str,
        provider_id: str,
        resume: str | None = None,
        rollout_dir: Path | None = None,
        progress_file: str | None = None,
        heartbeat_sec: int = 20,
        poll_interval: float = 0.8,
        stream=None,
        worker_tag: str | None = None,
        prompt_hint: str | None = None,
        claimed_files: set[str] | None = None,
        claim_lock: threading.Lock | None = None,
        emit_lock: threading.Lock | None = None,
    ):
        self.model_label = f"{model_label}/{worker_tag}" if worker_tag else model_label
        self.provider_id = provider_id
        self.resume = resume
        self.rollout_dir = rollout_dir or get_rollout_dir()
        self.progress_file = Path(progress_file).expanduser() if progress_file else None
        self.heartbeat_sec = max(5, int(heartbeat_sec))
        self.poll_interval = poll_interval
        self.stream = stream if stream is not None else sys.stderr
        self.prompt_hint = (prompt_hint or "").strip()[:60]
        self._claimed_files = claimed_files
        self._claim_lock = claim_lock
        self._emit_lock = emit_lock

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started_at = time.time()
        self._last_emit = self._started_at
        self._target_file: Path | None = None
        self._initial_files: set[str] = set()
        self._seen_lines = 0
        self.turns = 0
        self.total_in = 0
        self.total_out = 0
        self.total_cache = 0
        self.session_id: str | None = resume

    def _emit(self, message: str) -> None:
        self._last_emit = time.time()
        def _write() -> None:
            try:
                print(message, file=self.stream, flush=True)
            except OSError:
                pass
            if self.progress_file:
                try:
                    self.progress_file.parent.mkdir(parents=True, exist_ok=True)
                    with open(self.progress_file, "a", encoding="utf-8") as fh:
                        fh.write(message + "\n")
                except OSError:
                    pass

        if self._emit_lock is not None:
            with self._emit_lock:
                _write()
        else:
            _write()

    def _snapshot(self) -> None:
        if self.resume:
            cand = self.rollout_dir / f"model-io-{self.resume}.jsonl"
            self._target_file = cand
            if cand.is_file():
                try:
                    self._seen_lines = len(cand.read_text(encoding="utf-8", errors="replace").splitlines())
                except OSError:
                    self._seen_lines = 0
        elif self.rollout_dir.is_dir():
            self._initial_files = {p.name for p in self.rollout_dir.glob("model-io-sess_*.jsonl")}

    def _file_matches_prompt(self, path: Path) -> bool:
        if not self.prompt_hint:
            return True
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                first_line = fh.readline(512 * 1024)
            if not first_line:
                return False
            # JSON strings escape newlines/quotes; match a clean prefix of the first line of prompt
            first_prompt_line = next((ln.strip() for ln in self.prompt_hint.splitlines() if ln.strip()), "")
            probe = first_prompt_line[:40]
            if not probe:
                return True
            escaped = json.dumps(probe, ensure_ascii=True)[1:-1]
            raw_probe = json.dumps(probe, ensure_ascii=False)[1:-1]
            return (raw_probe in first_line) or (escaped in first_line)
        except OSError:
            return False

    def _discover_target(self) -> None:
        if self._target_file is not None or not self.rollout_dir.is_dir():
            return
        candidates: list[tuple[float, Path]] = []
        for p in self.rollout_dir.glob("model-io-sess_*.jsonl"):
            if p.name in self._initial_files:
                continue
            try:
                mt = p.stat().st_mtime
            except OSError:
                continue
            if mt >= self._started_at - 2.0:
                candidates.append((mt, p))
        if not candidates:
            return
        candidates.sort(key=lambda item: item[0], reverse=True)

        chosen: Path | None = None
        if self._claim_lock is not None and self._claimed_files is not None:
            with self._claim_lock:
                for _, p in candidates:
                    if p.name in self._claimed_files:
                        continue
                    if self._file_matches_prompt(p):
                        self._claimed_files.add(p.name)
                        chosen = p
                        break
        else:
            chosen = candidates[0][1]

        if chosen is not None:
            self._target_file = chosen
            m_sid = chosen.name.removeprefix("model-io-").removesuffix(".jsonl")
            self.session_id = m_sid
            self._emit(
                f"[{self.model_label} | {format_elapsed(time.time() - self._started_at)}] "
                f"会话已建立: {m_sid} (provider={self.provider_id})"
            )

    def poll_once(self) -> None:
        self._discover_target()
        if not self._target_file or not self._target_file.is_file():
            return
        try:
            raw_lines = self._target_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return
        if len(raw_lines) <= self._seen_lines:
            return
        for raw in raw_lines[self._seen_lines:]:
            raw = raw.strip()
            if not raw:
                self._seen_lines += 1
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                # Line may still be mid-write; retry on next poll
                break
            self._seen_lines += 1
            self.turns += 1
            msg, usage = format_rollout_turn(
                entry,
                turn_idx=self.turns,
                elapsed_sec=time.time() - self._started_at,
                label=self.model_label,
            )
            self.total_in += usage["input"]
            self.total_out += usage["output"]
            self.total_cache += usage["cache_read"]
            self._emit(msg)

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_interval):
            self.poll_once()
            now = time.time()
            if now - self._last_emit >= self.heartbeat_sec:
                self._emit(
                    f"[{self.model_label} | {format_elapsed(now - self._started_at)}] "
                    f"正在思考/执行中... (已完成 {self.turns} 轮, "
                    f"累计 in={format_tokens(self.total_in)} out={format_tokens(self.total_out)})"
                )

    def start(self) -> None:
        self._started_at = time.time()
        self._last_emit = self._started_at
        self._snapshot()
        self._emit(
            f"[{self.model_label} | 00:00] 已派发任务 -> {self.provider_id}"
            + (f" (resume={self.resume})" if self.resume else "")
        )
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.poll_once()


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
    show_progress: bool = False,
    progress_file: str | None = None,
    heartbeat_sec: int = 20,
    worker_tag: str | None = None,
    claimed_files: set[str] | None = None,
    claim_lock: threading.Lock | None = None,
    emit_lock: threading.Lock | None = None,
) -> tuple[int, str, str, dict | None]:
    cfg_payload = build_personal_provider_config(
        providers=providers,
        active_provider_id=active_provider["id"],
        model=model,
        reasoning_level=reasoning,
    )

    fd, tmp_path = tempfile.mkstemp(prefix="zcode-provider-", suffix=".json")
    watcher: LiveProgressWatcher | None = None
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

        if show_progress:
            watcher = LiveProgressWatcher(
                model_label=model,
                provider_id=active_provider["id"],
                resume=resume,
                progress_file=progress_file,
                heartbeat_sec=heartbeat_sec,
                worker_tag=worker_tag,
                prompt_hint=prompt if claimed_files is not None else None,
                claimed_files=claimed_files,
                claim_lock=claim_lock,
                emit_lock=emit_lock,
            )
            watcher.start()

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        try:
            raw_out, raw_err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise

        stdout = redact_secrets(raw_out or "", providers)
        stderr = redact_secrets(raw_err or "", providers)
        parsed = parse_zcode_json(stdout)
        return proc.returncode, stdout, stderr, parsed
    finally:
        if watcher is not None:
            watcher.stop()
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
                show_progress=not args.no_progress,
                progress_file=args.progress_file,
                heartbeat_sec=args.heartbeat,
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


def cmd_watch(args: argparse.Namespace) -> int:
    rollout_dir = get_rollout_dir()
    if not rollout_dir.is_dir():
        print(f"未找到 ZCode 会话日志目录: {rollout_dir}", file=sys.stderr)
        return 1

    if args.session:
        target = rollout_dir / f"model-io-{args.session}.jsonl"
        if not target.is_file():
            print(f"未找到指定会话日志: {target}", file=sys.stderr)
            return 1
    else:
        files = sorted(
            rollout_dir.glob("model-io-sess_*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not files:
            print("当前没有任何 ZCode 会话记录。", file=sys.stderr)
            return 1
        target = files[0]

    sid = target.name.removeprefix("model-io-").removesuffix(".jsonl")
    seen = 0
    total_in = total_out = total_cache = 0
    turns_out = []

    def dump_new(limit_tail: int | None = None) -> None:
        nonlocal seen, total_in, total_out, total_cache
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        new_slice = lines[seen:]
        if limit_tail and seen == 0 and len(new_slice) > limit_tail:
            # Accumulate skipped turns into totals before printing tail
            for raw in new_slice[:-limit_tail]:
                try:
                    u = extract_rollout_usage(json.loads(raw))
                    total_in += u["input"]
                    total_out += u["output"]
                    total_cache += u["cache_read"]
                except ValueError:
                    pass
                seen += 1
            new_slice = new_slice[-limit_tail:]

        for raw in new_slice:
            raw = raw.strip()
            if not raw:
                seen += 1
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                break
            seen += 1
            m_info = entry.get("model") if isinstance(entry.get("model"), dict) else {}
            label = str(m_info.get("modelId") or "GLM-5.4")
            msg, u = format_rollout_turn(entry, turn_idx=seen, label=label)
            total_in += u["input"]
            total_out += u["output"]
            total_cache += u["cache_read"]
            if args.json:
                turns_out.append(
                    {
                        "turn": seen,
                        "provider": m_info.get("providerId"),
                        "model": label,
                        "durationMs": entry.get("durationMs"),
                        "tools": summarize_tool_calls((entry.get("response") or {}).get("toolCalls") or []),
                        "usage": u,
                    }
                )
            else:
                print(msg, flush=True)

    if not args.json:
        print(f"=== ZCode 会话进展: {sid} ===")
    dump_new(limit_tail=args.tail)

    if args.follow and not args.json:
        print("(持续监听中，按 Ctrl+C 退出...)", flush=True)
        try:
            while True:
                time.sleep(1.0)
                dump_new()
        except KeyboardInterrupt:
            pass

    if args.json:
        print(
            json.dumps(
                {
                    "sessionId": sid,
                    "turns": seen,
                    "total_usage": {
                        "inputTokens": total_in,
                        "cacheReadTokens": total_cache,
                        "outputTokens": total_out,
                        "totalTokens": total_in + total_out,
                    },
                    "history": turns_out,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(
            f"--- 累计 {seen} 轮 | in={format_tokens(total_in)} "
            f"(cache={format_tokens(total_cache)}) | out={format_tokens(total_out)} "
            f"| total={format_tokens(total_in + total_out)} ---"
        )
    return 0


def rotate_providers(providers: list[dict], worker_index: int, balance_keys: bool) -> list[dict]:
    if not providers or not balance_keys or len(providers) <= 1:
        return list(providers)
    offset = worker_index % len(providers)
    return providers[offset:] + providers[:offset]


def parse_fanout_tasks(
    tasks_file: str | None,
    inline_tasks: list[str] | None,
    default_cwd: str,
    default_mode: str,
    default_reasoning: str,
    default_model: str,
    default_timeout: int,
) -> list[dict]:
    raw_items: list = []
    if tasks_file:
        data = json.loads(Path(tasks_file).expanduser().read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("tasks"), list):
            raw_items.extend(data["tasks"])
        elif isinstance(data, list):
            raw_items.extend(data)
        else:
            raise ValueError("tasks-file 必须是 JSON 数组或包含 'tasks' 数组的对象")
    for item in inline_tasks or []:
        if "::" in item:
            name, prompt = item.split("::", 1)
            raw_items.append({"name": name.strip(), "prompt": prompt.strip()})
        else:
            raw_items.append({"prompt": item.strip()})

    if not raw_items:
        raise ValueError("请通过 --tasks-file 或至少一个 --task 提供并行子任务")

    tasks: list[dict] = []
    for idx, entry in enumerate(raw_items, 1):
        if isinstance(entry, str):
            entry = {"prompt": entry}
        if not isinstance(entry, dict):
            raise ValueError(f"第 {idx} 个任务格式无效，应为对象或字符串")
        prompt = ""
        if entry.get("prompt_file"):
            prompt = Path(entry["prompt_file"]).expanduser().read_text(encoding="utf-8").strip()
        elif entry.get("prompt"):
            prompt = str(entry["prompt"]).strip()
        if not prompt:
            raise ValueError(f"第 {idx} 个任务缺少 prompt 或 prompt_file")

        name = str(entry.get("name") or f"task-{idx}").strip()
        cwd = str(Path(entry.get("cwd") or default_cwd).expanduser().resolve())
        tasks.append(
            {
                "index": idx - 1,
                "name": name,
                "prompt": prompt,
                "cwd": cwd,
                "mode": entry.get("mode") or default_mode,
                "reasoning": entry.get("reasoning") or default_reasoning,
                "model": entry.get("model") or default_model,
                "timeout": int(entry.get("timeout") or default_timeout),
                "attach": list(entry.get("attach") or []),
                "provider": entry.get("provider"),
                "resume": entry.get("resume"),
            }
        )
    return tasks


def aggregate_usages(results: list[dict]) -> dict[str, int]:
    totals = {
        "modelRequestCount": 0,
        "inputTokens": 0,
        "cacheReadTokens": 0,
        "cacheWriteTokens": 0,
        "outputTokens": 0,
        "totalTokens": 0,
    }
    for r in results:
        u = r.get("usage")
        if not isinstance(u, dict):
            continue
        for k in totals:
            totals[k] += int(u.get(k, 0) or 0)
    return totals


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "_", name.strip(), flags=re.UNICODE).strip("._")
    return cleaned or "worker"


def cmd_fanout(args: argparse.Namespace) -> int:
    cfg_path = find_config_path(args.config)
    cfg = load_config(cfg_path)
    runtime = find_zcode_runtime()
    providers = cfg.get("providers", [])
    if not providers:
        raise RuntimeError("config.json 中未配置任何 providers。")

    default_mode = args.mode or "plan"
    default_reasoning = args.reasoning or "low"
    default_model = args.model or cfg.get("model", "GLM-5.4")
    default_timeout = int(args.timeout or cfg.get("timeout_seconds", 600))
    failover_keywords = cfg.get("failover_error_keywords", [])
    balance_keys = not args.no_balance_keys

    tasks = parse_fanout_tasks(
        tasks_file=args.tasks_file,
        inline_tasks=args.task,
        default_cwd=args.cwd,
        default_mode=default_mode,
        default_reasoning=default_reasoning,
        default_model=default_model,
        default_timeout=default_timeout,
    )

    max_workers = max(1, min(int(args.max_workers), len(tasks)))
    claimed_files: set[str] = set()
    claim_lock = threading.Lock()
    emit_lock = threading.Lock()
    t_all = time.time()

    if not args.no_progress:
        with emit_lock:
            print(
                f"[fanout] 启动 {len(tasks)} 个并行 {default_model} 子 Agent "
                f"(并发={max_workers}, mode={default_mode}, reasoning={default_reasoning}, "
                f"双Key负载均衡={'ON' if balance_keys else 'OFF'})",
                file=sys.stderr,
                flush=True,
            )

    def run_worker(task: dict) -> dict:
        idx = task["index"]
        if task.get("provider"):
            worker_providers = [p for p in providers if p["id"] == task["provider"]]
            if not worker_providers:
                raise RuntimeError(f"未在 config.json 中找到 provider: {task['provider']}")
        else:
            worker_providers = rotate_providers(providers, idx, balance_keys=balance_keys)

        worker_tag = f"w{idx + 1}:{task['name'][:16]}"
        attempts = []
        last_rc = 1
        last_parsed = None
        last_stdout = ""
        last_stderr = ""
        used_provider = worker_providers[0]["id"]
        wt0 = time.time()

        for p_idx, prov in enumerate(worker_providers):
            used_provider = prov["id"]
            pt0 = time.time()
            try:
                rc, stdout, stderr, parsed = run_once(
                    runtime=runtime,
                    providers=providers,
                    active_provider=prov,
                    prompt=task["prompt"],
                    cwd=task["cwd"],
                    model=task["model"],
                    reasoning=task["reasoning"],
                    mode=task["mode"],
                    attachments=task["attach"],
                    resume=task["resume"],
                    cont=False,
                    timeout=task["timeout"],
                    show_progress=not args.no_progress,
                    progress_file=args.progress_file,
                    heartbeat_sec=args.heartbeat,
                    worker_tag=worker_tag,
                    claimed_files=claimed_files,
                    claim_lock=claim_lock,
                    emit_lock=emit_lock,
                )
            except subprocess.TimeoutExpired:
                rc, stdout, stderr, parsed = 124, "", f"Execution timed out after {task['timeout']}s", None

            p_elapsed = round(time.time() - pt0, 2)
            last_rc, last_stdout, last_stderr, last_parsed = rc, stdout, stderr, parsed
            attempts.append({"provider": used_provider, "rc": rc, "elapsed_sec": p_elapsed})

            if rc == 0 and parsed is not None:
                break

            has_next = p_idx + 1 < len(worker_providers)
            if has_next and should_failover(rc, stdout, stderr, failover_keywords):
                with emit_lock:
                    print(
                        f"[failover/{worker_tag}] {used_provider} 失败 (rc={rc})，"
                        f"自动切换 -> {worker_providers[p_idx + 1]['id']}",
                        file=sys.stderr,
                        flush=True,
                    )
                continue
            break

        total_elapsed = round(time.time() - wt0, 2)
        if not args.no_progress:
            status_str = "OK" if last_rc == 0 else f"FAIL(rc={last_rc})"
            u = (last_parsed or {}).get("usage") or {}
            with emit_lock:
                print(
                    f"[fanout/{worker_tag}] 完成 [{status_str}] ({total_elapsed}s, provider={used_provider}, "
                    f"reqs={u.get('modelRequestCount', 0)}, tok={format_tokens(int(u.get('totalTokens', 0) or 0))})",
                    file=sys.stderr,
                    flush=True,
                )

        return {
            "index": idx,
            "name": task["name"],
            "ok": last_rc == 0,
            "provider": used_provider,
            "model": task["model"],
            "mode": task["mode"],
            "reasoning_level": task["reasoning"],
            "cwd": task["cwd"],
            "sessionId": (last_parsed or {}).get("sessionId"),
            "response": (last_parsed or {}).get("response") if last_parsed else last_stdout,
            "usage": (last_parsed or {}).get("usage"),
            "elapsed_sec": total_elapsed,
            "attempts": attempts,
            "stderr": last_stderr if last_rc != 0 else "",
        }

    results_by_idx: dict[int, dict] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(run_worker, t): t["index"] for t in tasks}
        for fut in concurrent.futures.as_completed(future_map):
            idx = future_map[fut]
            try:
                results_by_idx[idx] = fut.result()
            except Exception as exc:
                results_by_idx[idx] = {
                    "index": idx,
                    "name": tasks[idx]["name"],
                    "ok": False,
                    "error": str(exc),
                }

    ordered_results = [results_by_idx[i] for i in range(len(tasks))]
    succeeded = sum(1 for r in ordered_results if r.get("ok"))
    failed = len(ordered_results) - succeeded
    provider_breakdown: dict[str, int] = {}
    for r in ordered_results:
        pid = r.get("provider") or "unknown"
        provider_breakdown[pid] = provider_breakdown.get(pid, 0) + 1

    summary = {
        "ok": failed == 0,
        "host": socket.gethostname(),
        "platform": platform.system(),
        "total_tasks": len(ordered_results),
        "succeeded": succeeded,
        "failed": failed,
        "elapsed_sec": round(time.time() - t_all, 2),
        "provider_breakdown": provider_breakdown,
        "total_usage": aggregate_usages(ordered_results),
        "results": ordered_results,
    }

    if args.out_dir:
        out_dir = Path(args.out_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        for r in ordered_results:
            fname = f"{r['index'] + 1:02d}_{_safe_filename(r['name'])}.md"
            body = (
                f"# {r['name']}\n\n"
                f"- status: {'OK' if r.get('ok') else 'FAIL'}\n"
                f"- provider: {r.get('provider')}\n"
                f"- sessionId: {r.get('sessionId')}\n"
                f"- elapsed_sec: {r.get('elapsed_sec')}\n\n"
                f"{r.get('response') or r.get('stderr') or r.get('error') or ''}\n"
            )
            (out_dir / fname).write_text(body, encoding="utf-8")

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        tu = summary["total_usage"]
        print(
            f"=== Fanout 完成: {succeeded}/{len(ordered_results)} 成功 "
            f"| 耗时 {summary['elapsed_sec']}s | 请求 {tu['modelRequestCount']} 次 "
            f"| total={format_tokens(tu['totalTokens'])} "
            f"(in={format_tokens(tu['inputTokens'])}, cache={format_tokens(tu['cacheReadTokens'])}, "
            f"out={format_tokens(tu['outputTokens'])}) ==="
        )
        for r in ordered_results:
            tag = "OK" if r.get("ok") else "FAIL"
            print(f"\n--- [{tag}] {r['name']} ({r.get('provider')} | {r.get('elapsed_sec')}s | {r.get('sessionId')}) ---")
            print((r.get("response") or r.get("stderr") or r.get("error") or "(无输出)").strip())

    return 0 if failed == 0 else 1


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
    p_run.add_argument("--no-progress", action="store_true", help="关闭 stderr 实时轮次进展输出")
    p_run.add_argument("--progress-file", help="将实时轮次进展同步写入指定日志文件")
    p_run.add_argument("--heartbeat", type=int, default=20, help="长轮次心跳提示间隔（秒，默认 20）")
    p_run.add_argument("--ssh", help="可选：显式通过 SSH 转发到指定远程主机执行")
    p_run.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_run.set_defaults(func=cmd_run)

    p_watch = sub.add_parser("watch", help="查看或实时跟踪 ZCode 会话的每轮工具调用与 Token 进展")
    p_watch.add_argument("--session", help="指定 sessionId (sess_...)，默认查看最近一次会话")
    p_watch.add_argument("--tail", type=int, default=20, help="最多显示最近 N 轮（默认 20）")
    p_watch.add_argument("-f", "--follow", action="store_true", help="持续跟踪实时进展（类似 tail -f）")
    p_watch.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_watch.set_defaults(func=cmd_watch)

    p_fan = sub.add_parser("fanout", help="并行唤起多个 GLM-5.4 子 Agent 分头调研或分模块编码（支持双 Key 负载均衡）")
    p_fan.add_argument("--tasks-file", help="JSON 任务清单文件（数组或 {'tasks': [...]}）")
    p_fan.add_argument("--task", action="append", help="内联子任务，格式 '名称::指令' 或直接 '指令'（可重复）")
    p_fan.add_argument("--cwd", default=".", help="默认工作目录（单个任务可在 JSON 中覆盖）")
    p_fan.add_argument("--mode", choices=["yolo", "build", "edit", "plan", "guarded"], default="plan", help="默认权限模式（调研推荐 plan，编码用 yolo）")
    p_fan.add_argument("--model", help="默认模型 ID（默认 GLM-5.4）")
    p_fan.add_argument("--reasoning", choices=["low", "high", "max"], default="low", help="默认推理强度（并行调研推荐 low）")
    p_fan.add_argument("--max-workers", type=int, default=4, help="最大并行子 Agent 数（默认 4）")
    p_fan.add_argument("--no-balance-keys", action="store_true", help="关闭主备双 Key 轮询负载均衡（全部优先主 Key）")
    p_fan.add_argument("--timeout", type=int, help="单个子 Agent 超时秒数（默认 600）")
    p_fan.add_argument("--out-dir", help="可选：将每个子 Agent 的 Markdown 报告与 summary.json 保存到指定目录")
    p_fan.add_argument("--no-progress", action="store_true", help="关闭 stderr 实时进度流")
    p_fan.add_argument("--progress-file", help="将所有子 Agent 实时进展同步写入日志文件")
    p_fan.add_argument("--heartbeat", type=int, default=20, help="长轮次心跳提示间隔（秒，默认 20）")
    p_fan.add_argument("--json", action="store_true", help="输出聚合 JSON 结果")
    p_fan.set_defaults(func=cmd_fanout)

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
