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


NATIVE_TEAM_PREAMBLE = (
    "[ZCode Native Multi-Agent Collaboration Mode]\n"
    "You have ZCode's native parallel subagents (`Agent` with `run_in_background: true`, "
    "`subagent_type: \"Explore\"` or `\"general-purpose\"`), teammate messaging (`SendMessage` / "
    "`RespondToCoordinator`), and dynamic workflows (`CreateWorkflow` when enabled).\n"
    "- When exploring multiple modules or performing independent subtasks, spawn parallel subagents "
    "instead of reading everything serially in one thread.\n"
    "- Synthesize subagent outputs, verify changes with tests/checks, and return a concise final brief.\n\n"
)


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
    workflow_mode: str | None = None,
    target: str | None = None,
    target_replace: bool = False,
    disallowed_tools: list[str] | None = None,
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
        if workflow_mode:
            env["ZCODE_DYNAMIC_WORKFLOW_MODE"] = workflow_mode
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
        if workflow_mode:
            cmd += ["--workflow-mode", workflow_mode]
        if target:
            cmd += ["--target", target]
        if target_replace:
            cmd += ["--target-replace"]
        if disallowed_tools:
            cmd += ["--disallowed-tools", *disallowed_tools]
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
            stdin=subprocess.DEVNULL,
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

    workflow_mode = getattr(args, "workflow_mode", None) or cfg.get("workflow_mode")
    target = getattr(args, "target", None)
    target_replace = bool(getattr(args, "target_replace", False))
    native_team = bool(getattr(args, "native_team", False))
    if native_team and not args.ssh:
        prompt = NATIVE_TEAM_PREAMBLE + prompt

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
        if workflow_mode:
            remote_cmd += ["--workflow-mode", workflow_mode]
        if target:
            remote_cmd += ["--target", target]
        if target_replace:
            remote_cmd += ["--target-replace"]
        if native_team:
            remote_cmd += ["--native-team"]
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
                workflow_mode=workflow_mode,
                target=target,
                target_replace=target_replace,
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
        "workflow_mode": workflow_mode,
        "target": target,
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


DEFAULT_SCOUT_LENSES = [
    (
        "scout-arch",
        "Architecture & Data Flow",
        "Map the relevant modules, entry points, interfaces, and call chains. Cite exact file paths and line numbers.",
    ),
    (
        "scout-risks",
        "Edge Cases, Constraints & Security",
        "Identify invariants, error paths, concurrency/IO edge cases, backwards-compatibility constraints, and potential pitfalls.",
    ),
    (
        "scout-tests",
        "Tests, Build & Verification Baseline",
        "Inspect existing test suites, fixtures, build/lint commands, and propose exact verification commands to validate changes.",
    ),
    (
        "scout-deps",
        "Config, Integration & Callers",
        "Check configuration files, CLI arguments, external callers, and cross-module contracts affected by this goal.",
    ),
]


class SwarmBoard:
    """Thread-safe shared blackboard (like /swarm's message board) persisted to board.md."""

    def __init__(self, board_path: Path, goal: str, topology: str) -> None:
        self.path = board_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.entries: list[dict] = []
        header = (
            f"# GLM-5.4 Swarm Shared Blackboard\n\n"
            f"- **Topology**: `{topology}`\n"
            f"- **Started**: {time.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            f"## Goal\n\n{goal.strip()}\n\n---\n"
        )
        self.path.write_text(header, encoding="utf-8")

    def post(self, phase: str, author: str, body: str, meta: dict | None = None) -> None:
        ts = time.strftime("%H:%M:%S")
        meta_parts = [f"{k}={v}" for k, v in (meta or {}).items() if v is not None and v != ""]
        meta_str = f" ({', '.join(meta_parts)})" if meta_parts else ""
        entry_md = f"\n### [{ts}] {phase} | @{author}{meta_str}\n\n{body.strip() or '(empty)'}\n\n---\n"
        with self._lock:
            self.entries.append({"ts": ts, "phase": phase, "author": author, "meta": meta or {}, "body": body})
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(entry_md)

    def read_excerpt(self, max_chars: int = 24000) -> str:
        with self._lock:
            text = self.path.read_text(encoding="utf-8", errors="replace")
        if len(text) <= max_chars:
            return text
        head_budget = min(3000, max_chars // 4)
        tail_budget = max_chars - head_budget - 80
        return text[:head_budget] + "\n\n... [middle board entries truncated for brevity] ...\n\n" + text[-tail_budget:]


def _loads_lenient_json(raw: str) -> dict | None:
    """Parse JSON dict while tolerating common LLM trailing commas before } or ]."""
    for attempt in (raw, re.sub(r",(\s*[}\]])", r"\1", raw)):
        try:
            obj = json.loads(attempt)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return None


def extract_json_block(text: str) -> dict | None:
    """Extract the best valid JSON object from fenced ```json blocks or raw text."""
    if not text:
        return None
    candidates: list[dict] = []
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE):
        obj = _loads_lenient_json(m.group(1))
        if obj is not None:
            candidates.append(obj)

    if not candidates:
        # Fallback: scan balanced brace candidates from outermost `{` ... `}`
        starts = [i for i, ch in enumerate(text) if ch == "{"]
        for st in starts:
            depth = 0
            in_str = False
            esc = False
            for end in range(st, len(text)):
                ch = text[end]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                else:
                    if ch == '"':
                        in_str = True
                    elif ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            obj = _loads_lenient_json(text[st : end + 1])
                            if obj is not None:
                                candidates.append(obj)
                            break

    if not candidates:
        return None
    priority_keys = ("actions", "shards", "verdict", "mentions", "message", "finish")
    for obj in candidates:
        if any(k in obj for k in priority_keys):
            return obj
    return candidates[0]


def _norm_rel_path(p: str) -> str:
    return p.strip().replace("\\", "/").lstrip("./").lower()


def parse_architect_plan(text: str, fallback_goal: str, max_shards: int = 4) -> dict:
    """Parse Architect JSON sharding output; fall back cleanly to 1 shard on malformed text."""
    obj = extract_json_block(text)
    if not obj or not isinstance(obj.get("shards"), list) or not obj["shards"]:
        return {
            "summary": (text or "").strip()[:1000] or "Single-shard execution fallback",
            "verify_cmd": "",
            "shards": [
                {
                    "id": "coder-1",
                    "title": "Primary Implementation",
                    "owned_files": [],
                    "instructions": fallback_goal.strip(),
                }
            ],
        }

    shards: list[dict] = []
    for idx, raw in enumerate(obj["shards"][: max(1, max_shards)], 1):
        if not isinstance(raw, dict):
            continue
        instr = str(raw.get("instructions") or raw.get("prompt") or "").strip()
        if not instr:
            continue
        owned = raw.get("owned_files") or raw.get("files") or []
        if isinstance(owned, str):
            owned = [owned]
        shards.append(
            {
                "id": _safe_filename(str(raw.get("id") or f"coder-{idx}")),
                "title": str(raw.get("title") or f"Shard {idx}").strip(),
                "owned_files": [str(f).strip() for f in owned if str(f).strip()],
                "instructions": instr,
            }
        )
    if not shards:
        shards = [
            {
                "id": "coder-1",
                "title": "Primary Implementation",
                "owned_files": [],
                "instructions": fallback_goal.strip(),
            }
        ]
    return {
        "summary": str(obj.get("summary") or "").strip(),
        "verify_cmd": str(obj.get("verify_cmd") or "").strip(),
        "shards": shards,
    }


def detect_shard_file_overlaps(shards: list[dict]) -> list[tuple[str, str, list[str]]]:
    """Return pairs of shards claiming overlapping owned_files (empty owned_files is treated as wildcard)."""
    overlaps: list[tuple[str, str, list[str]]] = []
    normed = [{_norm_rel_path(f) for f in (s.get("owned_files") or [])} for s in shards]
    for i in range(len(shards)):
        for j in range(i + 1, len(shards)):
            if not normed[i] or not normed[j]:
                overlaps.append((shards[i]["id"], shards[j]["id"], ["*"]))
            else:
                common = sorted(normed[i] & normed[j])
                if common:
                    overlaps.append((shards[i]["id"], shards[j]["id"], common))
    return overlaps


def resolve_non_overlapping_waves(shards: list[dict]) -> list[list[dict]]:
    """Group shards into parallel-safe waves where no two shards in the same wave overlap files."""
    waves: list[list[dict]] = []
    for shard in shards:
        s_files = {_norm_rel_path(f) for f in (shard.get("owned_files") or [])}
        placed = False
        for wave in waves:
            conflict = False
            for existing in wave:
                e_files = {_norm_rel_path(f) for f in (existing.get("owned_files") or [])}
                if not s_files or not e_files or (s_files & e_files):
                    conflict = True
                    break
            if not conflict:
                wave.append(shard)
                placed = True
                break
        if not placed:
            waves.append([shard])
    return waves


def parse_review_verdict(text: str) -> dict:
    """Parse Reviewer verdict (JSON or VERDICT: APPROVE / REQUEST_CHANGES)."""
    obj = extract_json_block(text)
    if obj and ("verdict" in obj or "approved" in obj):
        verdict = str(obj.get("verdict") or ("APPROVE" if obj.get("approved") else "REQUEST_CHANGES")).upper().strip()
        approved = verdict == "APPROVE" or (bool(obj.get("approved")) and verdict != "REQUEST_CHANGES")
        blockers = obj.get("blockers") or []
        if isinstance(blockers, str):
            blockers = [blockers] if blockers.strip() else []
        target_shards = obj.get("target_shards") or []
        if isinstance(target_shards, str):
            target_shards = [target_shards] if target_shards.strip() else []
        return {
            "approved": approved and not blockers,
            "verdict": "APPROVE" if (approved and not blockers) else "REQUEST_CHANGES",
            "blockers": [str(b).strip() for b in blockers if str(b).strip()],
            "target_shards": [str(s).strip() for s in target_shards if str(s).strip()],
            "summary": str(obj.get("summary") or (text or "")[:600]).strip(),
        }

    upper = (text or "").upper()
    if "VERDICT: APPROVE" in upper or "VERDICT:APPROVED" in upper:
        return {"approved": True, "verdict": "APPROVE", "blockers": [], "target_shards": [], "summary": (text or "").strip()}
    if "VERDICT: REQUEST_CHANGES" in upper or "BLOCKER" in upper:
        return {
            "approved": False,
            "verdict": "REQUEST_CHANGES",
            "blockers": [(text or "").strip()[:1200]],
            "target_shards": [],
            "summary": (text or "").strip(),
        }
    return {"approved": True, "verdict": "APPROVE", "blockers": [], "target_shards": [], "summary": (text or "").strip()}


def _git_run(cwd: str, *git_args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", cwd, *git_args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _is_git_repo(cwd: str) -> bool:
    try:
        return _git_run(cwd, "rev-parse", "--is-inside-work-tree", timeout=8).returncode == 0
    except Exception:
        return False


def _git_is_clean(cwd: str) -> bool:
    try:
        r = _git_run(cwd, "status", "--porcelain", timeout=8)
        return r.returncode == 0 and not r.stdout.strip()
    except Exception:
        return False


def _git_diff_snapshot(cwd: str, max_chars: int = 16000) -> tuple[str, str]:
    """Return (diff_stat, diff_body) for review & reporting."""
    if not _is_git_repo(cwd):
        return "(not a git repository)", ""
    stat = _git_run(cwd, "diff", "--stat").stdout.strip()
    untracked = _git_run(cwd, "ls-files", "--others", "--exclude-standard").stdout.strip()
    if untracked:
        stat = (stat + "\nUntracked files:\n" + untracked).strip()
    body = _git_run(cwd, "diff").stdout
    if len(body) > max_chars:
        body = body[:max_chars] + f"\n... [diff truncated at {max_chars} chars]"
    return stat or "(no tracked diff)", body


def _run_verify_cmd(cwd: str, verify_cmd: str, timeout: int = 180) -> dict:
    if not verify_cmd.strip():
        return {"ran": False, "ok": True, "rc": 0, "output": ""}
    t0 = time.time()
    try:
        r = subprocess.run(
            verify_cmd,
            cwd=cwd,
            shell=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        combined = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        if len(combined) > 6000:
            combined = combined[-6000:]
        return {"ran": True, "ok": r.returncode == 0, "rc": r.returncode, "elapsed_sec": round(time.time() - t0, 2), "output": combined}
    except subprocess.TimeoutExpired:
        return {"ran": True, "ok": False, "rc": 124, "elapsed_sec": timeout, "output": f"Verify command timed out after {timeout}s"}


def _swarm_call_agent(
    *,
    role: str,
    worker_index: int,
    prompt: str,
    cwd: str,
    mode: str,
    model: str,
    reasoning: str,
    timeout: int,
    runtime: dict,
    providers: list[dict],
    failover_keywords: list[str],
    balance_keys: bool,
    show_progress: bool,
    progress_file: str | None,
    heartbeat: int,
    claimed_files: set[str],
    claim_lock: threading.Lock,
    emit_lock: threading.Lock,
    resume: str | None = None,
    attachments: list[str] | None = None,
    workflow_mode: str | None = None,
    target: str | None = None,
    disallowed_tools: list[str] | None = None,
) -> dict:
    worker_providers = rotate_providers(providers, worker_index, balance_keys=balance_keys)
    worker_tag = f"swarm:{role[:18]}"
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
                prompt=prompt,
                cwd=cwd,
                model=model,
                reasoning=reasoning,
                mode=mode,
                attachments=attachments or [],
                resume=resume,
                cont=False,
                timeout=timeout,
                show_progress=show_progress,
                progress_file=progress_file,
                heartbeat_sec=heartbeat,
                worker_tag=worker_tag,
                claimed_files=claimed_files,
                claim_lock=claim_lock,
                emit_lock=emit_lock,
                workflow_mode=workflow_mode,
                target=target,
                disallowed_tools=disallowed_tools,
            )
        except subprocess.TimeoutExpired:
            rc, stdout, stderr, parsed = 124, "", f"Execution timed out after {timeout}s", None

        last_rc, last_stdout, last_stderr, last_parsed = rc, stdout, stderr, parsed
        attempts.append({"provider": used_provider, "rc": rc, "elapsed_sec": round(time.time() - pt0, 2)})
        if rc == 0 and parsed is not None:
            break
        if p_idx + 1 < len(worker_providers) and should_failover(rc, stdout, stderr, failover_keywords):
            with emit_lock:
                print(
                    f"[failover/{worker_tag}] {used_provider} 失败 (rc={rc})，自动切换 -> {worker_providers[p_idx + 1]['id']}",
                    file=sys.stderr,
                    flush=True,
                )
            continue
        break

    elapsed = round(time.time() - wt0, 2)
    u = (last_parsed or {}).get("usage") or {}
    if show_progress:
        status_str = "OK" if last_rc == 0 else f"FAIL(rc={last_rc})"
        with emit_lock:
            print(
                f"[swarm/{role}] 完成 [{status_str}] ({elapsed}s, provider={used_provider}, "
                f"reqs={u.get('modelRequestCount', 0)}, tok={format_tokens(int(u.get('totalTokens', 0) or 0))})",
                file=sys.stderr,
                flush=True,
            )
    return {
        "role": role,
        "ok": last_rc == 0,
        "provider": used_provider,
        "model": model,
        "mode": mode,
        "reasoning_level": reasoning,
        "cwd": cwd,
        "sessionId": (last_parsed or {}).get("sessionId"),
        "response": (last_parsed or {}).get("response") if last_parsed else last_stdout,
        "usage": (last_parsed or {}).get("usage"),
        "elapsed_sec": elapsed,
        "attempts": attempts,
        "stderr": last_stderr if last_rc != 0 else "",
    }


def cmd_swarm(args: argparse.Namespace) -> int:
    cfg_path = find_config_path(args.config)
    cfg = load_config(cfg_path)
    runtime = find_zcode_runtime()
    providers = cfg.get("providers", [])
    if not providers:
        raise RuntimeError("config.json 中未配置任何 providers。")

    if args.prompt_file:
        goal = Path(args.prompt_file).expanduser().read_text(encoding="utf-8").strip()
    elif args.prompt:
        goal = args.prompt.strip()
    elif not sys.stdin.isatty():
        goal = sys.stdin.read().strip()
    else:
        raise SystemExit("错误: swarm 必须通过 -p/--prompt、--prompt-file 或 stdin 提供目标指令。")
    if not goal:
        raise SystemExit("错误: swarm 目标指令不能为空。")

    cwd = str(Path(args.cwd).expanduser().resolve())
    topology = args.topology
    model = args.model or cfg.get("model", "GLM-5.4")
    scout_reasoning = args.scout_reasoning or "low"
    coder_reasoning = args.reasoning or cfg.get("reasoning_level", "low")
    timeout = int(args.timeout or cfg.get("timeout_seconds", 600))
    failover_keywords = cfg.get("failover_error_keywords", [])
    balance_keys = not args.no_balance_keys
    workflow_mode = args.workflow_mode or None
    max_review_rounds = max(0, int(args.max_review_rounds))
    show_progress = not args.no_progress

    run_id = time.strftime("%Y%m%d-%H%M%S")
    if args.out_dir:
        out_dir = Path(args.out_dir).expanduser().resolve()
    else:
        out_dir = Path(tempfile.gettempdir()) / "glm-swarm" / f"swarm-{run_id}"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Swarm 3.0 Dynamic Two-Level Engine (Live @coordinator + @mention wakeups + live_board.html + inner ZCode workflow)
    if topology == "dynamic":
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        import swarm_engine

        max_dyn_workers = max(1, min(int(args.workers), 12))
        max_events = max(2, int(getattr(args, "max_events", 16) or 16))
        summary = swarm_engine.run_dynamic_swarm(
            goal=goal,
            cwd=cwd,
            out_dir=out_dir,
            model=model,
            reasoning=coder_reasoning,
            scout_reasoning=scout_reasoning,
            max_workers=max_dyn_workers,
            max_events=max_events,
            timeout=timeout,
            allow_worktree=bool(args.worktree),
            default_workflow_mode=workflow_mode,
            verify_cmd=(args.verify_cmd or "").strip(),
            attachments=args.attach or [],
            show_progress=show_progress,
            progress_file=args.progress_file,
            heartbeat=args.heartbeat,
            balance_keys=balance_keys,
            providers=providers,
            failover_keywords=failover_keywords,
            runtime=runtime,
            enable_html=bool(getattr(args, "html", False)),
            call_agent_fn=_swarm_call_agent,
            extract_json_fn=extract_json_block,
            safe_name_fn=_safe_filename,
            git_run_fn=_git_run,
            is_git_repo_fn=_is_git_repo,
            git_is_clean_fn=_git_is_clean,
            git_diff_snapshot_fn=_git_diff_snapshot,
            run_verify_fn=_run_verify_cmd,
            aggregate_usages_fn=aggregate_usages,
            format_tokens_fn=format_tokens,
        )
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            tu = summary["total_usage"]
            print(
                f"=== GLM-5.4 Swarm 3.0 完成 [{'OK' if summary['ok'] else 'WARN'}] "
                f"| {summary['agent_runs']} 次唤醒 | 耗时 {summary['elapsed_sec']}s | 请求 {tu['modelRequestCount']} 次 "
                f"| total={format_tokens(tu['totalTokens'])} "
                f"(in={format_tokens(tu['inputTokens'])}, cache={format_tokens(tu['cacheReadTokens'])}, "
                f"out={format_tokens(tu['outputTokens'])}) ==="
            )
            if summary.get("html_path"):
                print(f"Live Board   : {summary['html_path']}")
            print(f"Shared Board : {summary['board_path']}")
            print(f"Final Report : {summary['report_path']}")
            print(f"Providers    : {summary['provider_breakdown']}\n")
            print(summary["final_report"])
        return 0 if summary["ok"] else 1

    num_workers = max(1, min(int(args.workers), 4))

    board = SwarmBoard(out_dir / "board.md", goal=goal, topology=topology)
    claimed_files: set[str] = set()
    claim_lock = threading.Lock()
    emit_lock = threading.Lock()
    all_runs: list[dict] = []
    t_all = time.time()
    next_worker_idx = 0

    def alloc_idx() -> int:
        nonlocal next_worker_idx
        i = next_worker_idx
        next_worker_idx += 1
        return i

    def banner(msg: str) -> None:
        if show_progress:
            with emit_lock:
                print(msg, file=sys.stderr, flush=True)

    banner(
        f"[swarm] 启动 GLM-5.4 协同蜂群 (topology={topology}, workers={num_workers}, "
        f"worktree={'ON' if args.worktree else 'OFF'}, workflow={workflow_mode or 'disabled'}, "
        f"双Key={'ON' if balance_keys else 'OFF'}, board={board.path})"
    )

    # ------------------------------------------------------------------
    # PHASE 1: Parallel Scouts (for `full` and `research-debate`)
    # ------------------------------------------------------------------
    scout_results: list[dict] = []
    if topology in ("full", "research-debate"):
        lenses = DEFAULT_SCOUT_LENSES[:num_workers]
        banner(f"[swarm/Phase 1] 启动 {len(lenses)} 个并行只读 Scout 调研并写入共享黑板...")

        def run_scout(lens_tuple: tuple[str, str, str], idx: int) -> dict:
            sid_name, title, focus = lens_tuple
            p = (
                f"You are @{sid_name} ({title}) in a collaborative GLM-5.4 Swarm.\n"
                f"Goal:\n{goal}\n\n"
                f"Your exclusive investigation lens: {focus}\n"
                "Rules:\n"
                "- READ-ONLY exploration. Do NOT edit files.\n"
                "- Cite exact file paths, symbol names, and line numbers.\n"
                "- Keep your post concise (<= 700 words) and structured so peer teammates can critique and build on it.\n"
            )
            res = _swarm_call_agent(
                role=sid_name,
                worker_index=idx,
                prompt=p,
                cwd=cwd,
                mode="plan",
                model=model,
                reasoning=scout_reasoning,
                timeout=timeout,
                runtime=runtime,
                providers=providers,
                failover_keywords=failover_keywords,
                balance_keys=balance_keys,
                show_progress=show_progress,
                progress_file=args.progress_file,
                heartbeat=args.heartbeat,
                claimed_files=claimed_files,
                claim_lock=claim_lock,
                emit_lock=emit_lock,
                attachments=args.attach or [],
            )
            board.post(
                "Phase 1: Parallel Scout",
                sid_name,
                res.get("response") or res.get("stderr") or "(no response)",
                meta={"provider": res.get("provider"), "elapsed": f"{res.get('elapsed_sec')}s", "session": res.get("sessionId")},
            )
            return res

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(lenses)) as pool:
            futs = [pool.submit(run_scout, lens, alloc_idx()) for lens in lenses]
            for f in futs:
                res = f.result()
                scout_results.append(res)
                all_runs.append(res)

    # ------------------------------------------------------------------
    # PHASE 1B (for `research-debate`): Peer Cross-Critique Round via --resume!
    # ------------------------------------------------------------------
    if topology == "research-debate":
        resumable = [r for r in scout_results if r.get("ok") and r.get("sessionId")]
        if len(resumable) >= 2:
            banner(f"[swarm/Phase 2] 启动 {len(resumable)} 个 Scout 同行交叉辩论与质疑 (基于共享黑板 + KV缓存续接)...")
            snapshot = board.read_excerpt(max_chars=22000)

            def run_critique(prev: dict, idx: int) -> dict:
                role_name = f"{prev['role']}-critique"
                p = (
                    f"Peer Debate Round: Below is the full shared blackboard from ALL scouts.\n"
                    f"Read your teammates' posts critically:\n"
                    f"1. Point out any contradictions, blind spots, or risks they missed.\n"
                    f"2. Note where you agree and refine your recommendation.\n"
                    f"Keep your critique <= 400 words.\n\n"
                    f"=== SHARED BLACKBOARD ===\n{snapshot}"
                )
                res = _swarm_call_agent(
                    role=role_name,
                    worker_index=idx,
                    prompt=p,
                    cwd=cwd,
                    mode="plan",
                    model=model,
                    reasoning=scout_reasoning,
                    timeout=timeout,
                    runtime=runtime,
                    providers=providers,
                    failover_keywords=failover_keywords,
                    balance_keys=balance_keys,
                    show_progress=show_progress,
                    progress_file=args.progress_file,
                    heartbeat=args.heartbeat,
                    claimed_files=claimed_files,
                    claim_lock=claim_lock,
                    emit_lock=emit_lock,
                    resume=prev["sessionId"],
                )
                board.post(
                    "Phase 2: Peer Debate",
                    role_name,
                    res.get("response") or res.get("stderr") or "(no response)",
                    meta={"provider": res.get("provider"), "elapsed": f"{res.get('elapsed_sec')}s"},
                )
                return res

            with concurrent.futures.ThreadPoolExecutor(max_workers=len(resumable)) as pool:
                for f in [pool.submit(run_critique, r, alloc_idx()) for r in resumable]:
                    all_runs.append(f.result())

        banner("[swarm/Phase 3] Architect 综合黑板与辩论结果，生成极简决策简报...")
        synth_prompt = (
            "You are @architect synthesizing a multi-agent GLM-5.4 Swarm debate.\n"
            "Produce a concise, actionable executive brief (<= 1000 words) containing:\n"
            "1. Consensus Architecture & Key File Locations\n"
            "2. Resolved Disagreements / Risks & Trade-offs\n"
            "3. Concrete Implementation Plan & Verification Commands\n\n"
            f"=== SHARED BLACKBOARD ===\n{board.read_excerpt(max_chars=26000)}"
        )
        synth = _swarm_call_agent(
            role="architect-synthesis",
            worker_index=alloc_idx(),
            prompt=synth_prompt,
            cwd=cwd,
            mode="plan",
            model=model,
            reasoning=coder_reasoning,
            timeout=timeout,
            runtime=runtime,
            providers=providers,
            failover_keywords=failover_keywords,
            balance_keys=balance_keys,
            show_progress=show_progress,
            progress_file=args.progress_file,
            heartbeat=args.heartbeat,
            claimed_files=claimed_files,
            claim_lock=claim_lock,
            emit_lock=emit_lock,
        )
        all_runs.append(synth)
        board.post("Phase 3: Consensus Brief", "architect", synth.get("response") or "")
        final_text = synth.get("response") or ""
        return _finish_swarm(
            args=args,
            out_dir=out_dir,
            board=board,
            topology=topology,
            cwd=cwd,
            all_runs=all_runs,
            started_at=t_all,
            verdict={"approved": synth.get("ok", False), "verdict": "CONSENSUS", "summary": final_text},
            verify_res={"ran": False, "ok": True, "rc": 0, "output": ""},
            diff_stat="(read-only research-debate)",
            final_text=final_text,
        )

    # ------------------------------------------------------------------
    # PHASE 2 (for `full` and `code-review`): Architect Shard Planning
    # ------------------------------------------------------------------
    banner("[swarm/Phase 2] Architect 读取黑板并拆解互不冲突的并行开发分片...")
    arch_prompt = (
        f"You are @architect coordinating up to {num_workers} parallel GLM-5.4 Coders.\n"
        f"Goal:\n{goal}\n\n"
        "Inspect the shared blackboard (and repo structure if needed), then output a STRICT JSON block in ```json ... ```:\n"
        "```json\n"
        "{\n"
        '  "summary": "Brief architectural plan (<= 200 words)",\n'
        '  "verify_cmd": "Shell command to run unit tests/checks (or empty string)",\n'
        '  "shards": [\n'
        "    {\n"
        '      "id": "coder-1",\n'
        '      "title": "Short shard title",\n'
        '      "owned_files": ["relative/path/file1.py"],\n'
        '      "instructions": "Exact implementation instructions, interfaces, edge cases, and self-checks"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "```\n"
        f"CRITICAL RULES:\n"
        f"- Emit 1 to {num_workers} shards. Only split into multiple shards when files can be strictly disjoint.\n"
        f"- Every file path in `owned_files` MUST belong to AT MOST ONE shard (zero overlap).\n"
        f"- Do NOT edit files yourself; output the plan JSON only.\n\n"
        f"=== SHARED BLACKBOARD ===\n{board.read_excerpt(max_chars=22000)}"
    )
    arch_res = _swarm_call_agent(
        role="architect",
        worker_index=alloc_idx(),
        prompt=arch_prompt,
        cwd=cwd,
        mode="plan",
        model=model,
        reasoning=coder_reasoning,
        timeout=timeout,
        runtime=runtime,
        providers=providers,
        failover_keywords=failover_keywords,
        balance_keys=balance_keys,
        show_progress=show_progress,
        progress_file=args.progress_file,
        heartbeat=args.heartbeat,
        claimed_files=claimed_files,
        claim_lock=claim_lock,
        emit_lock=emit_lock,
        attachments=args.attach or [],
    )
    all_runs.append(arch_res)
    plan = parse_architect_plan(arch_res.get("response") or "", fallback_goal=goal, max_shards=num_workers)
    shards = plan["shards"]
    verify_cmd = (args.verify_cmd or "").strip() or plan.get("verify_cmd", "").strip()
    board.post(
        "Phase 2: Architect Plan",
        "architect",
        json.dumps(plan, ensure_ascii=False, indent=2),
        meta={"shards": len(shards), "verify_cmd": verify_cmd or "none"},
    )

    # ------------------------------------------------------------------
    # PHASE 3: Parallel Coders (Optional Git Worktree Isolation OR Disjoint Waves)
    # ------------------------------------------------------------------
    use_worktree = bool(args.worktree) and len(shards) > 1 and _is_git_repo(cwd) and _git_is_clean(cwd)
    if args.worktree and len(shards) > 1 and not use_worktree:
        banner("[swarm/Phase 3] 注意: 当前目录非干净 Git 仓库，自动回退为无冲突分波并行模式（保护未提交更改）。")

    coder_sessions: dict[str, dict] = {}
    board_ctx = board.read_excerpt(max_chars=16000)

    def build_coder_prompt(shard: dict, in_worktree: bool) -> str:
        owned_str = ", ".join(shard["owned_files"]) if shard["owned_files"] else "(all files relevant to this shard)"
        wt_note = (
            "- You are working in an isolated git worktree branch. Stage and `git commit` your changes before finishing.\n"
            if in_worktree
            else "- Strictly modify ONLY your owned files so parallel teammates do not conflict.\n"
        )
        return (
            f"You are @{shard['id']} ({shard['title']}) in a collaborative GLM-5.4 Swarm.\n"
            f"Overall Goal:\n{goal}\n\n"
            f"Your Exclusive Owned Files: {owned_str}\n"
            f"Your Shard Instructions:\n{shard['instructions']}\n\n"
            f"Rules:\n"
            f"{wt_note}"
            f"- Run relevant unit tests/checks after editing and report exact results + changed files.\n\n"
            f"=== SHARED BLACKBOARD CONTEXT ===\n{board_ctx}"
        )

    if use_worktree:
        banner(f"[swarm/Phase 3] 启用 Git Worktree 隔离并行开发 ({len(shards)} 个独立分支)...")
        wt_root = out_dir / "worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        created_wts: list[tuple[dict, Path, str]] = []
        try:
            for sh in shards:
                branch = f"glm-swarm/{run_id}/{sh['id']}"
                wt_dir = wt_root / sh["id"]
                r_add = _git_run(cwd, "worktree", "add", "-b", branch, str(wt_dir), "HEAD")
                if r_add.returncode != 0:
                    raise RuntimeError(f"git worktree add 失败 ({sh['id']}): {r_add.stderr.strip()}")
                created_wts.append((sh, wt_dir, branch))

            def run_wt_coder(item: tuple[dict, Path, str], idx: int) -> tuple[str, dict]:
                sh, wt_dir, _ = item
                res = _swarm_call_agent(
                    role=sh["id"],
                    worker_index=idx,
                    prompt=build_coder_prompt(sh, in_worktree=True),
                    cwd=str(wt_dir),
                    mode="yolo",
                    model=model,
                    reasoning=coder_reasoning,
                    timeout=timeout,
                    runtime=runtime,
                    providers=providers,
                    failover_keywords=failover_keywords,
                    balance_keys=balance_keys,
                    show_progress=show_progress,
                    progress_file=args.progress_file,
                    heartbeat=args.heartbeat,
                    claimed_files=claimed_files,
                    claim_lock=claim_lock,
                    emit_lock=emit_lock,
                    workflow_mode=workflow_mode,
                )
                # Ensure any uncommitted changes inside worktree are committed for clean merge
                if _git_run(str(wt_dir), "status", "--porcelain").stdout.strip():
                    _git_run(str(wt_dir), "add", "-A")
                    _git_run(str(wt_dir), "commit", "-m", f"swarm({sh['id']}): {sh['title']}")
                board.post(
                    "Phase 3: Parallel Coder (Worktree)",
                    sh["id"],
                    res.get("response") or res.get("stderr") or "",
                    meta={"provider": res.get("provider"), "elapsed": f"{res.get('elapsed_sec')}s"},
                )
                return sh["id"], res

            with concurrent.futures.ThreadPoolExecutor(max_workers=len(created_wts)) as pool:
                for fut in [pool.submit(run_wt_coder, item, alloc_idx()) for item in created_wts]:
                    sid_name, res = fut.result()
                    coder_sessions[sid_name] = res
                    all_runs.append(res)

            # Merge worktree branches back into main working tree (no-commit squash merge so user sees clean diff)
            for sh, _, branch in created_wts:
                m_res = _git_run(cwd, "merge", "--squash", branch)
                if m_res.returncode != 0:
                    board.post("Phase 3: Merge Warning", "coordinator", f"Merge conflict on {branch}:\n{m_res.stdout}\n{m_res.stderr}")
                else:
                    _git_run(cwd, "reset", "HEAD")
        finally:
            for _, wt_dir, branch in created_wts:
                _git_run(cwd, "worktree", "remove", "--force", str(wt_dir))
                _git_run(cwd, "branch", "-D", branch)
    else:
        waves = resolve_non_overlapping_waves(shards)
        banner(f"[swarm/Phase 3] 启动分片并行编码 ({len(shards)} 个分片，分 {len(waves)} 波防冲突执行)...")
        for w_idx, wave in enumerate(waves, 1):
            def run_wave_coder(sh: dict, idx: int) -> tuple[str, dict]:
                res = _swarm_call_agent(
                    role=sh["id"],
                    worker_index=idx,
                    prompt=build_coder_prompt(sh, in_worktree=False),
                    cwd=cwd,
                    mode="yolo",
                    model=model,
                    reasoning=coder_reasoning,
                    timeout=timeout,
                    runtime=runtime,
                    providers=providers,
                    failover_keywords=failover_keywords,
                    balance_keys=balance_keys,
                    show_progress=show_progress,
                    progress_file=args.progress_file,
                    heartbeat=args.heartbeat,
                    claimed_files=claimed_files,
                    claim_lock=claim_lock,
                    emit_lock=emit_lock,
                    workflow_mode=workflow_mode,
                )
                board.post(
                    f"Phase 3: Coder Wave {w_idx}",
                    sh["id"],
                    res.get("response") or res.get("stderr") or "",
                    meta={"provider": res.get("provider"), "elapsed": f"{res.get('elapsed_sec')}s", "session": res.get("sessionId")},
                )
                return sh["id"], res

            with concurrent.futures.ThreadPoolExecutor(max_workers=len(wave)) as pool:
                for fut in [pool.submit(run_wave_coder, sh, alloc_idx()) for sh in wave]:
                    sid_name, res = fut.result()
                    coder_sessions[sid_name] = res
                    all_runs.append(res)

    # ------------------------------------------------------------------
    # PHASE 4: Verification + Independent GLM Reviewer + Self-Healing Fix Loop
    # ------------------------------------------------------------------
    verify_res = _run_verify_cmd(cwd, verify_cmd)
    diff_stat, diff_body = _git_diff_snapshot(cwd)
    if verify_res["ran"]:
        board.post(
            "Phase 4: Verification",
            "verifier",
            f"Command: `{verify_cmd}` -> rc={verify_res['rc']}\n```\n{verify_res['output']}\n```",
        )

    verdict = {"approved": verify_res["ok"], "verdict": "APPROVE" if verify_res["ok"] else "REQUEST_CHANGES", "blockers": [], "target_shards": [], "summary": ""}
    for rev_round in range(1, max_review_rounds + 1):
        banner(f"[swarm/Phase 4] 第 {rev_round}/{max_review_rounds} 轮独立 GLM-5.4 Reviewer 审查 diff 与测试结果...")
        rev_prompt = (
            f"You are @reviewer (Round {rev_round}/{max_review_rounds}) performing an independent code review.\n"
            f"Goal:\n{goal}\n\n"
            f"Verification Command: {verify_cmd or '(none)'} | Passed: {verify_res['ok']} (rc={verify_res['rc']})\n"
            f"Verification Output:\n{verify_res['output'][:3000]}\n\n"
            f"Git Diff Stat:\n{diff_stat}\n\n"
            f"Git Diff:\n{diff_body}\n\n"
            "Respond with a STRICT JSON block in ```json ... ```:\n"
            "```json\n"
            "{\n"
            '  "verdict": "APPROVE or REQUEST_CHANGES",\n'
            '  "summary": "Concise review summary (<= 250 words)",\n'
            '  "blockers": ["Only real bugs, failing tests, or missing requirements; empty list if APPROVE"],\n'
            '  "target_shards": ["coder-1"]\n'
            "}\n"
            "```\n"
            "Rules: READ-ONLY review. Do NOT nitpick style; only flag correctness, security, or test failures as blockers."
        )
        rev_res = _swarm_call_agent(
            role=f"reviewer-r{rev_round}",
            worker_index=alloc_idx(),
            prompt=rev_prompt,
            cwd=cwd,
            mode="plan",
            model=model,
            reasoning=scout_reasoning,
            timeout=timeout,
            runtime=runtime,
            providers=providers,
            failover_keywords=failover_keywords,
            balance_keys=balance_keys,
            show_progress=show_progress,
            progress_file=args.progress_file,
            heartbeat=args.heartbeat,
            claimed_files=claimed_files,
            claim_lock=claim_lock,
            emit_lock=emit_lock,
        )
        all_runs.append(rev_res)
        verdict = parse_review_verdict(rev_res.get("response") or "")
        if not verify_res["ok"]:
            verdict["approved"] = False
            verdict["verdict"] = "REQUEST_CHANGES"
            if not verdict["blockers"]:
                verdict["blockers"] = [f"Verification command `{verify_cmd}` failed (rc={verify_res['rc']}):\n{verify_res['output'][:1200]}"]
        board.post(
            f"Phase 4: Review Round {rev_round}",
            "reviewer",
            json.dumps(verdict, ensure_ascii=False, indent=2),
            meta={"verdict": verdict["verdict"], "provider": rev_res.get("provider")},
        )

        if verdict["approved"] or rev_round >= max_review_rounds:
            break

        # Dispatch targeted self-healing fix via --resume on the primary responsible coder
        target_id = (verdict.get("target_shards") or [shards[0]["id"]])[0]
        prev_coder = coder_sessions.get(target_id) or next(iter(coder_sessions.values()), {})
        resume_sid = prev_coder.get("sessionId") if not use_worktree else None
        banner(f"[swarm/Phase 4] Reviewer 提出 {len(verdict['blockers'])} 个 Blocker，打回 @{target_id} 自动修复...")
        fix_prompt = (
            f"Reviewer requested changes (Round {rev_round}). Fix ONLY these blockers and re-run verification:\n"
            + "\n".join(f"- {b}" for b in verdict["blockers"])
            + (f"\n\nVerification command to pass: `{verify_cmd}`" if verify_cmd else "")
        )
        fix_res = _swarm_call_agent(
            role=f"fixer-r{rev_round}",
            worker_index=alloc_idx(),
            prompt=fix_prompt,
            cwd=cwd,
            mode="yolo",
            model=model,
            reasoning=coder_reasoning,
            timeout=timeout,
            runtime=runtime,
            providers=providers,
            failover_keywords=failover_keywords,
            balance_keys=balance_keys,
            show_progress=show_progress,
            progress_file=args.progress_file,
            heartbeat=args.heartbeat,
            claimed_files=claimed_files,
            claim_lock=claim_lock,
            emit_lock=emit_lock,
            resume=resume_sid,
        )
        all_runs.append(fix_res)
        board.post(f"Phase 4: Auto-Fix Round {rev_round}", f"fixer-{target_id}", fix_res.get("response") or "")
        verify_res = _run_verify_cmd(cwd, verify_cmd)
        diff_stat, diff_body = _git_diff_snapshot(cwd)

    final_text = (
        f"## Swarm Executive Summary\n\n"
        f"- **Verdict**: `{verdict['verdict']}`\n"
        f"- **Architect Plan**: {plan.get('summary') or '(see board.md)'}\n"
        f"- **Reviewer Summary**: {verdict.get('summary') or '(no review)'}\n"
        + (f"- **Remaining Blockers**: {verdict['blockers']}\n" if verdict.get("blockers") else "")
        + f"\n### Changed Files (`git diff --stat`)\n```\n{diff_stat}\n```\n"
        + (f"\n### Verification (`{verify_cmd}` -> rc={verify_res['rc']})\n```\n{verify_res['output'][-1500:]}\n```\n" if verify_res["ran"] else "")
    )
    return _finish_swarm(
        args=args,
        out_dir=out_dir,
        board=board,
        topology=topology,
        cwd=cwd,
        all_runs=all_runs,
        started_at=t_all,
        verdict=verdict,
        verify_res=verify_res,
        diff_stat=diff_stat,
        final_text=final_text,
    )


def _finish_swarm(
    *,
    args: argparse.Namespace,
    out_dir: Path,
    board: SwarmBoard,
    topology: str,
    cwd: str,
    all_runs: list[dict],
    started_at: float,
    verdict: dict,
    verify_res: dict,
    diff_stat: str,
    final_text: str,
) -> int:
    provider_breakdown: dict[str, int] = {}
    for r in all_runs:
        pid = r.get("provider") or "unknown"
        provider_breakdown[pid] = provider_breakdown.get(pid, 0) + 1
    total_usage = aggregate_usages(all_runs)
    elapsed = round(time.time() - started_at, 2)
    ok = bool(verdict.get("approved")) and bool(verify_res.get("ok", True))

    report_path = out_dir / "final_report.md"
    report_path.write_text(final_text, encoding="utf-8")

    summary = {
        "ok": ok,
        "topology": topology,
        "host": socket.gethostname(),
        "platform": platform.system(),
        "cwd": cwd,
        "out_dir": str(out_dir),
        "board_path": str(board.path),
        "report_path": str(report_path),
        "verdict": verdict,
        "verification": verify_res,
        "diff_stat": diff_stat,
        "elapsed_sec": elapsed,
        "agent_runs": len(all_runs),
        "provider_breakdown": provider_breakdown,
        "total_usage": total_usage,
        "runs": [
            {
                "role": r.get("role"),
                "ok": r.get("ok"),
                "provider": r.get("provider"),
                "elapsed_sec": r.get("elapsed_sec"),
                "sessionId": r.get("sessionId"),
                "usage": r.get("usage"),
            }
            for r in all_runs
        ],
        "final_report": final_text,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"=== GLM-5.4 Swarm 完成 [{verdict.get('verdict')}] | topology={topology} "
            f"| {len(all_runs)} 个 Agent 轮次 | 耗时 {elapsed}s | 请求 {total_usage['modelRequestCount']} 次 "
            f"| total={format_tokens(total_usage['totalTokens'])} "
            f"(in={format_tokens(total_usage['inputTokens'])}, cache={format_tokens(total_usage['cacheReadTokens'])}, "
            f"out={format_tokens(total_usage['outputTokens'])}) ==="
        )
        print(f"Shared Board : {board.path}")
        print(f"Final Report : {report_path}")
        print(f"Providers    : {provider_breakdown}\n")
        print(final_text)

    return 0 if ok else 1


def cmd_watch_swarm(args: argparse.Namespace) -> int:
    if args.dir:
        sdir = Path(args.dir).expanduser().resolve()
    else:
        base = Path(tempfile.gettempdir()) / "glm-swarm"
        runs = sorted(base.glob("swarm-*"), key=lambda p: p.stat().st_mtime, reverse=True) if base.is_dir() else []
        if not runs:
            print(f"未找到任何 GLM Swarm 运行记录 ({base})。", file=sys.stderr)
            return 1
        sdir = runs[0]

    events_file = sdir / "events.jsonl"
    if not events_file.is_file():
        print(f"未找到事件流文件: {events_file}", file=sys.stderr)
        return 1

    print(f"=== GLM Swarm 实时消息流: {sdir.name} ===")
    print(f"直播看板 : {sdir / 'live_board.html'}")
    print(f"消息板   : {sdir / 'board.md'}")
    print(f"用户插话 : {sdir / 'human_inbox.md'}\n")

    seen = 0

    def dump() -> None:
        nonlocal seen
        lines = events_file.read_text(encoding="utf-8", errors="replace").splitlines()
        for raw in lines[seen:]:
            seen += 1
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            etype = ev.get("type")
            if etype == "post":
                m = ev.get("message") or {}
                mentions = m.get("mentions") or []
                to_s = (" -> " + ", ".join(f"@{x}" for x in mentions)) if mentions else ""
                body_lines = (m.get("body") or "").splitlines()
                preview = " ".join(body_lines)[:220]
                print(f"[{m.get('ts')}] #{m.get('id')} @{m.get('author')}{to_s}: {preview}", flush=True)
            elif etype == "status":
                print(f"[{ev.get('ts')}] === SWARM STATUS: {ev.get('status')} ===", flush=True)

    dump()
    if args.follow:
        print("(持续监听中，按 Ctrl+C 退出...)", flush=True)
        try:
            while True:
                time.sleep(1.5)
                dump()
        except KeyboardInterrupt:
            pass
    return 0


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
    p_run.add_argument(
        "--workflow-mode",
        choices=["disabled", "onDemand", "alwaysOn"],
        help="解锁 ZCode 原生动态多阶段工作流引擎（CreateWorkflow，推荐复杂任务传 alwaysOn）",
    )
    p_run.add_argument("--target", help="激活 ZCode 原生目标自检闭环（goal_verification 验收目标）")
    p_run.add_argument("--target-replace", action="store_true", help="替换已有会话的 --target 目标")
    p_run.add_argument(
        "--native-team",
        action="store_true",
        help="引导 GLM-5.4 主动调用 ZCode 原生并行 SubAgent（Agent/SendMessage/CreateWorkflow）",
    )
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

    p_sw = sub.add_parser(
        "swarm",
        help="类 /swarm 的多 GLM-5.4 协同蜂群：共享黑板 + 双 Key 并发 + 可选 Git Worktree 隔离 + 独立 Reviewer 自动修复闭环",
    )
    p_sw.add_argument("-p", "--prompt", help="任务目标指令文本")
    p_sw.add_argument("--prompt-file", help="从文件读取任务目标规格说明")
    p_sw.add_argument("--cwd", default=".", help="目标项目目录（默认当前目录）")
    p_sw.add_argument("--attach", action="append", help="附带设计文档/参考文件路径（可重复）")
    p_sw.add_argument(
        "--topology",
        choices=["dynamic", "full", "research-debate", "code-review"],
        default="dynamic",
        help="协同拓扑：dynamic（默认·Swarm 3.0 活 Coordinator + 动态招人 + @mention 网状协作 + 实时直播看板 + 内层原生工作流）、research-debate（并行调研→交叉辩论→共识简报）、full / code-review（固定流水线）",
    )
    p_sw.add_argument("--workers", type=int, default=6, help="最大并行 GLM-5.4 成员数（dynamic 默认 6 最高 12；固定流水线最高 4）")
    p_sw.add_argument("--max-events", type=int, default=16, help="dynamic 模式最大 Agent 唤醒总轮数防死循环护栏（默认 16）")
    p_sw.add_argument("--worktree", action="store_true", help="为并行 Coder 启用独立 Git Worktree 分支隔离并自动 squash 合并")
    p_sw.add_argument("--verify-cmd", help="可选：显式指定验收测试命令（覆盖 Architect 自动推断的 verify_cmd）")
    p_sw.add_argument("--max-review-rounds", type=int, default=2, help="独立 Reviewer 审查与打回修复的最大轮数（默认 2）")
    p_sw.add_argument("--model", help="覆盖模型 ID（默认 GLM-5.4）")
    p_sw.add_argument("--reasoning", choices=["low", "high", "max"], default="low", help="Architect/Coder 推理强度（默认 low）")
    p_sw.add_argument("--scout-reasoning", choices=["low", "high", "max"], default="low", help="Scout/Reviewer 推理强度（默认 low）")
    p_sw.add_argument(
        "--workflow-mode",
        choices=["disabled", "onDemand", "alwaysOn"],
        help="可选：在 Coder 内部同时解锁 ZCode 原生动态工作流（alwaysOn/onDemand）",
    )
    p_sw.add_argument("--no-balance-keys", action="store_true", help="关闭主备双 Key 轮询负载均衡")
    p_sw.add_argument("--timeout", type=int, help="单个 Agent 阶段超时秒数（默认 600）")
    p_sw.add_argument("--out-dir", help="共享黑板 board.md、final_report.md 与 summary.json 输出目录（默认系统临时目录）")
    p_sw.add_argument("--html", action="store_true", help="可选：额外生成自动刷新 HTML 看板 live_board.html（默认关闭，仅输出纯文本）")
    p_sw.add_argument("--no-progress", action="store_true", help="关闭 stderr 实时进度流")
    p_sw.add_argument("--progress-file", help="将蜂群各阶段实时进展写入日志文件")
    p_sw.add_argument("--heartbeat", type=int, default=20, help="长轮次心跳提示间隔（秒，默认 20）")
    p_sw.add_argument("--json", action="store_true", help="输出结构化 JSON 摘要")
    p_sw.set_defaults(func=cmd_swarm)

    p_wsw = sub.add_parser("watch-swarm", help="实时围观 GLM Swarm 3.0 内部成员的 @mention 交互消息流")
    p_wsw.add_argument("--dir", help="指定 Swarm 输出目录（默认自动定位最近一次运行的目录）")
    p_wsw.add_argument("-f", "--follow", action="store_true", help="持续跟踪新消息（类似 tail -f）")
    p_wsw.set_defaults(func=cmd_watch_swarm)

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
