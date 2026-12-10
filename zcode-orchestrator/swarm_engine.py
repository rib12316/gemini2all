#!/usr/bin/env python3
"""GLM Swarm 3.0 — Event-driven @mention collaborative multi-agent engine + live visual board.

Combines:
  - Outer layer (Antigravity /swarm style):
      * Live GLM-5.4 @coordinator driving an event loop over a shared message board (board.md)
      * Dynamic worker spawning (arbitrary specialist roles & count up to max_workers)
      * True peer-to-peer @mention wakeup (sleeping workers cost 0 tokens; woken via --resume w/ KV cache)
      * Dual-Key BigModel load balancing + automatic failover
      * Optional git worktree branch isolation per writer + coordinator-controlled merge
      * Collective problem solving: blocked workers @mention peers / @coordinator instead of giving up
      * Human-in-the-loop interjection via `human_inbox.md`
  - Inner layer (ZCode 0.17.1 native multi-agent capabilities):
      * Heavy workers marked `deep=true` automatically enable `--workflow-mode alwaysOn` + native subagents
      * Critical workers can carry `--target` for ZCode native goal_verification
      * Bundled `.zcode/agents/*.md` specialist definitions
  - Full transparency (Zero Black Box):
      * Real-time Markdown `board.md`
      * Structured append-only `events.jsonl`
      * Auto-refreshing interactive chat-style `live_board.html` (roster status lights, @mention bubbles,
        tool activity, provider key badges, token/cache stats)
      * Honest Actual Execution Report (`final_report.md`) for 1-turn Gemini verification
"""
from __future__ import annotations

import concurrent.futures
import html as html_lib
import json
import os
from pathlib import Path
import platform
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable


# ---------------------------------------------------------------------------
# Bundled ZCode Native Specialist Agent Definitions (.zcode/agents/*.md)
# ---------------------------------------------------------------------------
BUILTIN_ZCODE_AGENTS: dict[str, str] = {
    "swarm-explorer.md": (
        "---\n"
        "name: swarm-explorer\n"
        "description: Deep read-only codebase investigator for parallel architecture, symbol, and dependency discovery.\n"
        "---\n"
        "You are a fast, read-only codebase investigator. Trace call chains, config keys, edge cases, and "
        "exact file:line references. Never edit files. Return concise structured evidence.\n"
    ),
    "swarm-debugger.md": (
        "---\n"
        "name: swarm-debugger\n"
        "description: Root-cause specialist for diagnosing failing tests, runtime errors, and environment/build issues.\n"
        "---\n"
        "You are a root-cause debugging specialist. Reproduce failures, inspect stack traces and logs, isolate "
        "minimal hypotheses, and propose or apply surgical fixes verified by exact test commands.\n"
    ),
    "swarm-reviewer.md": (
        "---\n"
        "name: swarm-reviewer\n"
        "description: Independent critical code reviewer checking correctness, regressions, edge cases, and security.\n"
        "---\n"
        "You are an independent read-only code reviewer. Audit git diffs and test evidence for correctness bugs, "
        "security leaks, race conditions, and missing requirements. Ignore style nitpicks.\n"
    ),
    "swarm-verifier.md": (
        "---\n"
        "name: swarm-verifier\n"
        "description: Independent verification engineer executing real tests, smoke checks, and regression gates.\n"
        "---\n"
        "You are an independent verification engineer. Run real tests, builds, and smoke commands to confirm "
        "every acceptance criterion passes with raw command output evidence.\n"
    ),
}


def ensure_zcode_agent_presets(target_dir: Path) -> list[Path]:
    """Install default `.zcode/agents/*.md` specialist templates (idempotent; never overwrites user edits)."""
    agents_dir = target_dir / ".zcode" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for fname, content in BUILTIN_ZCODE_AGENTS.items():
        p = agents_dir / fname
        if not p.exists():
            p.write_text(content, encoding="utf-8")
            written.append(p)
    return written


# ---------------------------------------------------------------------------
# Live Visual Swarm Board + Event Stream + Human Interjection Inbox
# ---------------------------------------------------------------------------
class LiveSwarmBoard:
    """Thread-safe shared board with Markdown log, JSONL event stream, live_board.html, and human_inbox.md."""

    def __init__(self, out_dir: Path, goal: str, topology: str, cwd: str, enable_html: bool = False) -> None:
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.board_path = out_dir / "board.md"
        self.events_path = out_dir / "events.jsonl"
        self.enable_html = enable_html
        self.html_path: Path | None = (out_dir / "live_board.html") if enable_html else None
        self.inbox_path = out_dir / "human_inbox.md"
        self.goal = goal
        self.topology = topology
        self.cwd = cwd
        self.started_at = time.time()
        self._lock = threading.Lock()
        self.messages: list[dict[str, Any]] = []
        self.roster: dict[str, dict[str, Any]] = {}
        self.stats: dict[str, Any] = {
            "status": "running",
            "events_processed": 0,
            "total_requests": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "providers": {},
        }
        self._inbox_consumed_len = 0

        self.board_path.write_text(
            f"# GLM-5.4 Swarm 3.0 实时协作消息板\n\n"
            f"- **Topology**: `{topology}`\n"
            f"- **Workspace**: `{cwd}`\n"
            f"- **Started**: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            + (f"- **Live Viewer**: `{self.html_path}`\n" if self.html_path else "")
            + f"- **Human Interjection**: 在 `{self.inbox_path}` 写入一行指示，下一轮事件循环会自动置顶唤醒 `@coordinator` 纠偏。\n\n"
            f"## Goal\n\n{goal.strip()}\n\n---\n",
            encoding="utf-8",
        )
        self.inbox_path.write_text("", encoding="utf-8")
        self.events_path.write_text("", encoding="utf-8")
        self._render_html_locked()

    def set_member(self, name: str, **fields: Any) -> None:
        with self._lock:
            cur = self.roster.get(name, {"name": name, "role": "", "state": "waiting", "provider": "", "worktree": False, "deep": False, "turns": 0})
            cur.update(fields)
            self.roster[name] = cur
            self._append_event_locked({"type": "roster", "member": cur})
            self._render_html_locked()

    def record_usage(self, provider: str, usage: dict | None) -> None:
        with self._lock:
            self.stats["events_processed"] += 1
            if provider:
                p_map = self.stats["providers"]
                p_map[provider] = p_map.get(provider, 0) + 1
            if isinstance(usage, dict):
                self.stats["total_requests"] += int(usage.get("modelRequestCount", 0) or 0)
                self.stats["input_tokens"] += int(usage.get("inputTokens", 0) or 0)
                self.stats["cache_read_tokens"] += int(usage.get("cacheReadTokens", 0) or 0)
                self.stats["output_tokens"] += int(usage.get("outputTokens", 0) or 0)
                self.stats["total_tokens"] += int(usage.get("totalTokens", 0) or 0)
            self._render_html_locked()

    def set_status(self, status: str) -> None:
        with self._lock:
            self.stats["status"] = status
            self._append_event_locked({"type": "status", "status": status})
            self._render_html_locked()

    def post(
        self,
        author: str,
        body: str,
        *,
        kind: str = "chat",
        mentions: list[str] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = time.strftime("%H:%M:%S")
        m_list = [m.lstrip("@").strip() for m in (mentions or []) if m.strip()]
        msg = {
            "id": len(self.messages) + 1,
            "ts": ts,
            "author": author,
            "kind": kind,
            "mentions": m_list,
            "meta": meta or {},
            "body": (body or "").strip() or "(empty)",
        }
        to_str = (" -> " + ", ".join(f"@{m}" for m in m_list)) if m_list else ""
        meta_parts = [f"{k}={v}" for k, v in (meta or {}).items() if v is not None and v != ""]
        meta_str = f" ({', '.join(meta_parts)})" if meta_parts else ""
        md = f"\n### [{ts}] #{msg['id']} @{author}{to_str}{meta_str}\n\n{msg['body']}\n\n---\n"
        with self._lock:
            self.messages.append(msg)
            with open(self.board_path, "a", encoding="utf-8") as fh:
                fh.write(md)
            self._append_event_locked({"type": "post", "message": msg})
            self._render_html_locked()
        return msg

    def poll_human_inbox(self) -> str | None:
        """Read any new user interjection appended to human_inbox.md."""
        try:
            raw = self.inbox_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        if len(raw) <= self._inbox_consumed_len:
            return None
        new_chunk = raw[self._inbox_consumed_len :].strip()
        self._inbox_consumed_len = len(raw)
        if not new_chunk:
            return None
        self.post("human", new_chunk, kind="human", mentions=["coordinator"], meta={"priority": "HIGH"})
        return new_chunk

    def read_excerpt(self, max_chars: int = 24000) -> str:
        with self._lock:
            text = self.board_path.read_text(encoding="utf-8", errors="replace")
        if len(text) <= max_chars:
            return text
        head = min(3200, max_chars // 4)
        tail = max_chars - head - 80
        return text[:head] + "\n\n... [earlier board messages truncated] ...\n\n" + text[-tail:]

    def _append_event_locked(self, event: dict[str, Any]) -> None:
        payload = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), **event}
        try:
            with open(self.events_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _render_html_locked(self) -> None:
        """Write a self-contained auto-refreshing chat-style live dashboard when --html is enabled."""
        if not self.enable_html or self.html_path is None:
            return
        elapsed = int(time.time() - self.started_at)
        is_running = self.stats["status"] == "running"
        refresh_meta = '<meta http-equiv="refresh" content="3">' if is_running else ""
        status_badge = (
            '<span class="badge running">LIVE · 运行中 (每3秒自动刷新)</span>'
            if is_running
            else f'<span class="badge done">{html_lib.escape(str(self.stats["status"]).upper())}</span>'
        )

        roster_cards = []
        state_icon = {"working": "🟢", "waiting": "💤", "done": "✅", "failed": "🔴"}
        for name, m in self.roster.items():
            icon = state_icon.get(m.get("state", "waiting"), "⚪")
            tags = []
            if m.get("provider"):
                tags.append(f'<span class="tag key">🔑 {html_lib.escape(str(m["provider"]))}</span>')
            if m.get("worktree"):
                tags.append('<span class="tag wt">🌿 worktree</span>')
            if m.get("deep"):
                tags.append('<span class="tag deep">⚡ native-workflow</span>')
            if m.get("mode"):
                tags.append(f'<span class="tag mode">{html_lib.escape(str(m["mode"]))}</span>')
            roster_cards.append(
                f'<div class="member state-{html_lib.escape(str(m.get("state", "waiting")))}">'
                f'<div class="m-head">{icon} <b>@{html_lib.escape(name)}</b> '
                f'<span class="m-state">{html_lib.escape(str(m.get("state", "")))}</span></div>'
                f'<div class="m-role">{html_lib.escape(str(m.get("role") or ""))}</div>'
                f'<div class="m-tags">{"".join(tags)}</div>'
                f'</div>'
            )

        msg_blocks = []
        for msg in self.messages:
            author = msg["author"]
            kind = msg["kind"]
            cls = "msg"
            if author == "coordinator":
                cls += " msg-coord"
            elif author == "human":
                cls += " msg-human"
            elif kind in ("verify", "system"):
                cls += " msg-sys"
            to_html = ""
            if msg["mentions"]:
                pills = " ".join(f'<span class="mention">@{html_lib.escape(x)}</span>' for x in msg["mentions"])
                to_html = f' <span class="arrow">→</span> {pills}'
            meta_html = " · ".join(f"{html_lib.escape(str(k))}: {html_lib.escape(str(v))}" for k, v in msg["meta"].items())
            body_html = html_lib.escape(msg["body"]).replace("\n", "<br>")
            msg_blocks.append(
                f'<div class="{cls}">'
                f'<div class="msg-head"><span class="author">@{html_lib.escape(author)}</span>{to_html}'
                f'<span class="ts">#{msg["id"]} · {html_lib.escape(msg["ts"])}'
                f'{(" · " + meta_html) if meta_html else ""}</span></div>'
                f'<div class="msg-body">{body_html}</div>'
                f'</div>'
            )

        in_k = self.stats["input_tokens"] / 1000.0
        cache_k = self.stats["cache_read_tokens"] / 1000.0
        out_k = self.stats["output_tokens"] / 1000.0
        cache_pct = (100.0 * self.stats["cache_read_tokens"] / self.stats["input_tokens"]) if self.stats["input_tokens"] else 0.0

        doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
{refresh_meta}
<title>GLM-5.4 Swarm 3.0 直播室</title>
<style>
  :root {{ --bg:#0f172a; --card:#1e293b; --border:#334155; --text:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --green:#22c55e; --amber:#f59e0b; --purple:#a855f7; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); display:flex; flex-direction:column; min-height:100vh; }}
  header {{ padding:14px 20px; border-bottom:1px solid var(--border); background:#0b1220; display:flex; flex-wrap:wrap; gap:12px; align-items:center; justify-content:space-between; }}
  .title {{ font-size:18px; font-weight:700; display:flex; align-items:center; gap:10px; }}
  .badge {{ font-size:12px; padding:3px 9px; border-radius:999px; font-weight:600; }}
  .badge.running {{ background:rgba(34,197,94,.2); color:#4ade80; border:1px solid #22c55e; }}
  .badge.done {{ background:rgba(56,189,248,.2); color:#7dd3fc; border:1px solid #38bdf8; }}
  .stats {{ font-size:13px; color:var(--muted); display:flex; gap:14px; flex-wrap:wrap; }}
  .stats b {{ color:var(--text); }}
  .layout {{ display:grid; grid-template-columns:280px 1fr; flex:1; }}
  @media (max-width:860px) {{ .layout {{ grid-template-columns:1fr; }} }}
  aside {{ border-right:1px solid var(--border); padding:14px; background:#111827; }}
  aside h3 {{ margin:0 0 10px; font-size:13px; text-transform:uppercase; color:var(--muted); letter-spacing:.05em; }}
  .member {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:10px; margin-bottom:10px; }}
  .member.state-working {{ border-color:var(--green); box-shadow:0 0 0 1px rgba(34,197,94,.3); }}
  .m-head {{ display:flex; align-items:center; gap:6px; font-size:14px; }}
  .m-state {{ margin-left:auto; font-size:11px; color:var(--muted); }}
  .m-role {{ font-size:12px; color:var(--muted); margin-top:4px; }}
  .m-tags {{ display:flex; flex-wrap:wrap; gap:4px; margin-top:6px; }}
  .tag {{ font-size:11px; padding:1px 6px; border-radius:4px; background:#0f172a; border:1px solid var(--border); color:var(--muted); }}
  .tag.wt {{ color:#4ade80; border-color:#166534; }}
  .tag.deep {{ color:#facc15; border-color:#854d0e; }}
  main {{ padding:16px 20px; overflow-y:auto; max-width:1040px; }}
  .goal-box {{ background:var(--card); border-left:3px solid var(--accent); padding:10px 14px; border-radius:6px; margin-bottom:16px; font-size:13px; }}
  .msg {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:12px 14px; margin-bottom:12px; }}
  .msg-coord {{ border-left:4px solid var(--accent); }}
  .msg-human {{ border-left:4px solid var(--amber); background:#272013; }}
  .msg-sys {{ border-left:4px solid var(--purple); background:#1d162b; }}
  .msg-head {{ display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin-bottom:8px; font-size:13px; }}
  .author {{ font-weight:700; color:#7dd3fc; }}
  .msg-human .author {{ color:#fbbf24; }}
  .mention {{ background:rgba(56,189,248,.16); color:#bae6fd; padding:1px 6px; border-radius:4px; font-size:12px; font-weight:600; }}
  .arrow {{ color:var(--muted); }}
  .ts {{ margin-left:auto; font-size:11px; color:var(--muted); }}
  .msg-body {{ font-size:13.5px; line-height:1.55; white-space:normal; word-break:break-word; }}
  .tip {{ margin-top:12px; font-size:12px; color:var(--muted); }}
</style>
</head>
<body>
<header>
  <div class="title">🐝 GLM-5.4 Swarm 3.0 直播室 {status_badge}</div>
  <div class="stats">
    <span>耗时 <b>{elapsed}s</b></span>
    <span>事件 <b>{self.stats['events_processed']}</b></span>
    <span>请求 <b>{self.stats['total_requests']}</b></span>
    <span>Tokens <b>in={in_k:.1f}k (cache {cache_k:.1f}k / {cache_pct:.0f}%) · out={out_k:.1f}k</b></span>
  </div>
</header>
<div class="layout">
  <aside>
    <h3>成员花名册 ({len(self.roster)})</h3>
    {"".join(roster_cards) or '<div class="m-role">等待 @coordinator 招募成员...</div>'}
    <div class="tip">💡 <b>中途插话纠偏</b>：随时往 <code>human_inbox.md</code> 写入一行指示，下一轮事件循环自动唤醒 @coordinator 按你的方向调整。</div>
  </aside>
  <main>
    <div class="goal-box"><b>任务目标：</b>{html_lib.escape(self.goal)}</div>
    {"".join(msg_blocks) or '<div class="m-role">正在初始化蜂群...</div>'}
  </main>
</div>
<script>window.scrollTo(0, document.body.scrollHeight);</script>
</body>
</html>
"""
        try:
            tmp = self.html_path.with_suffix(".html.tmp")
            tmp.write_text(doc, encoding="utf-8")
            tmp.replace(self.html_path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Protocol Parsers for Coordinator Actions & Worker @mentions
# ---------------------------------------------------------------------------
def parse_coordinator_actions(text: str, extract_json_fn: Callable[[str], dict | None]) -> dict[str, Any]:
    """Parse Coordinator JSON action block safely."""
    obj = extract_json_fn(text or "")
    if not obj:
        return {
            "thought": (text or "").strip()[:500],
            "actions": [],
            "finish": False,
            "final_report": "",
        }
    actions = obj.get("actions") if isinstance(obj.get("actions"), list) else []
    finish = bool(obj.get("finish")) or any(
        isinstance(a, dict) and str(a.get("type", "")).lower() == "finish" for a in actions
    )
    final_report = str(obj.get("final_report") or obj.get("report") or "").strip()
    if not final_report:
        for a in actions:
            if isinstance(a, dict) and str(a.get("type", "")).lower() == "finish":
                final_report = str(a.get("report") or a.get("summary") or "").strip()
    return {
        "thought": str(obj.get("thought") or obj.get("summary") or "").strip(),
        "actions": [a for a in actions if isinstance(a, dict)],
        "finish": finish,
        "final_report": final_report,
    }


def parse_worker_response(text: str, extract_json_fn: Callable[[str], dict | None], valid_names: set[str]) -> dict[str, Any]:
    """Extract worker's board post, structured mentions, and done/blocked status."""
    obj = extract_json_fn(text or "")
    mentions: list[dict[str, str]] = []
    status = "done"
    message = (text or "").strip()

    if obj and ("message" in obj or "mentions" in obj or "status" in obj):
        if obj.get("message"):
            message = str(obj["message"]).strip()
        if obj.get("status"):
            status = str(obj["status"]).strip().lower()
        raw_mentions = obj.get("mentions") or []
        if isinstance(raw_mentions, list):
            for item in raw_mentions:
                if isinstance(item, dict) and item.get("to"):
                    to = str(item["to"]).lstrip("@").strip()
                    m_txt = str(item.get("message") or item.get("msg") or message[:600]).strip()
                    if to:
                        mentions.append({"to": to, "message": m_txt})
                elif isinstance(item, str) and item.strip():
                    mentions.append({"to": item.lstrip("@").strip(), "message": message[:600]})

    # Also detect inline `@name` tokens targeting known active roster members (excluding self checked by caller)
    known_targets = {m["to"] for m in mentions}
    for hit in re.findall(r"@([a-zA-Z0-9][a-zA-Z0-9_-]{1,31})", message):
        if hit in valid_names and hit not in known_targets:
            mentions.append({"to": hit, "message": message[:800]})
            known_targets.add(hit)

    return {"status": status, "message": message, "mentions": mentions}


# ---------------------------------------------------------------------------
# Dynamic Event-Driven Swarm 3.0 Runner (Two-Level Hierarchical Swarm)
# ---------------------------------------------------------------------------
def run_dynamic_swarm(
    *,
    goal: str,
    cwd: str,
    out_dir: Path,
    model: str,
    reasoning: str,
    scout_reasoning: str,
    max_workers: int,
    max_events: int,
    timeout: int,
    allow_worktree: bool,
    default_workflow_mode: str | None,
    verify_cmd: str,
    attachments: list[str],
    show_progress: bool,
    progress_file: str | None,
    heartbeat: int,
    balance_keys: bool,
    providers: list[dict],
    failover_keywords: list[str],
    runtime: dict,
    enable_html: bool = False,
    # Dependency injection of runner helpers for clean modularity & unit testing
    call_agent_fn: Callable[..., dict],
    extract_json_fn: Callable[[str], dict | None],
    safe_name_fn: Callable[[str], str],
    git_run_fn: Callable[..., subprocess.CompletedProcess],
    is_git_repo_fn: Callable[[str], bool],
    git_is_clean_fn: Callable[[str], bool],
    git_diff_snapshot_fn: Callable[[str], tuple[str, str]],
    run_verify_fn: Callable[[str, str], dict],
    aggregate_usages_fn: Callable[[list[dict]], dict],
    format_tokens_fn: Callable[[int], str],
) -> dict[str, Any]:
    """Execute Swarm 3.0: live @coordinator + dynamic workers + @mention wakeups + inner ZCode workflows."""
    board = LiveSwarmBoard(out_dir=out_dir, goal=goal, topology="dynamic", cwd=cwd, enable_html=enable_html)
    # Install specialist presets in ~/.zcode/agents/ so every ZCode session sees them without dirtying git status
    try:
        ensure_zcode_agent_presets(Path.home())
    except OSError:
        pass

    emit_lock = threading.Lock()
    claimed_files: set[str] = set()
    claim_lock = threading.Lock()
    all_runs: list[dict] = []
    t_all = time.time()
    next_idx = 0

    def alloc_idx() -> int:
        nonlocal next_idx
        i = next_idx
        next_idx += 1
        return i

    def live_log(msg: str) -> None:
        if show_progress:
            with emit_lock:
                print(msg, file=sys.stderr, flush=True)

    git_available = is_git_repo_fn(cwd)
    git_clean_start = git_available and git_is_clean_fn(cwd)
    run_id = time.strftime("%Y%m%d-%H%M%S")

    # Worker state table: name -> {role, mode, cwd, worktree, branch, deep, target, sessionId, state, owned_files}
    workers: dict[str, dict[str, Any]] = {}
    created_worktrees: list[tuple[str, Path, str]] = []
    coord_session_id: str | None = None
    event_count = 0
    final_report = ""
    verify_res = {"ran": False, "ok": True, "rc": 0, "output": ""}
    finished_cleanly = False

    board.set_member("coordinator", role="Swarm Lead & Dynamic Orchestrator", state="working", mode="plan")
    live_log(
        f"[swarm-3.0] 启动双层自由蜂群 (max_workers={max_workers}, max_events={max_events}, "
        f"worktree={'READY' if (allow_worktree and git_clean_start) else 'OFF'}, "
        f"board={board.board_path}"
        + (f", html={board.html_path}" if board.html_path else "")
        + ")"
    )

    def spawn_worker(spec: dict[str, Any]) -> tuple[str, str] | None:
        raw_name = str(spec.get("name") or f"worker-{len(workers) + 1}").lstrip("@").strip().lower()
        name = safe_name_fn(raw_name)[:24]
        if not name or name in ("coordinator", "human", "all"):
            name = f"worker-{len(workers) + 1}"
        if name in workers:
            return None
        if len(workers) >= max_workers:
            board.post("system", f"已达最大成员上限 ({max_workers})，跳过招募 @{name}。", kind="system")
            return None

        role = str(spec.get("role") or "Specialist Worker").strip()
        mode = str(spec.get("mode") or "plan").strip().lower()
        if mode not in ("plan", "yolo", "build", "edit", "guarded"):
            mode = "plan"
        brief = str(spec.get("brief") or spec.get("instructions") or "").strip()
        if not brief:
            return None

        want_wt = bool(spec.get("worktree")) and mode != "plan" and allow_worktree and git_available and git_clean_start
        worker_cwd = cwd
        branch = ""
        if want_wt:
            wt_dir = out_dir / "worktrees" / name
            wt_dir.parent.mkdir(parents=True, exist_ok=True)
            branch = f"glm-swarm/{run_id}/{name}"
            r_add = git_run_fn(cwd, "worktree", "add", "-b", branch, str(wt_dir), "HEAD")
            if r_add.returncode == 0:
                worker_cwd = str(wt_dir)
                created_worktrees.append((name, wt_dir, branch))
            else:
                want_wt = False
                branch = ""
                board.post("system", f"为 @{name} 创建 worktree 失败，回退至主目录: {r_add.stderr.strip()}", kind="system")

        deep = bool(spec.get("deep"))
        worker_target = str(spec.get("target") or "").strip() or None
        owned_files = spec.get("owned_files") or []
        if isinstance(owned_files, str):
            owned_files = [owned_files]

        workers[name] = {
            "name": name,
            "role": role,
            "mode": mode,
            "cwd": worker_cwd,
            "worktree": want_wt,
            "branch": branch,
            "deep": deep,
            "target": worker_target,
            "owned_files": [str(f).strip() for f in owned_files if str(f).strip()],
            "sessionId": None,
            "state": "waiting",
        }
        board.set_member(name, role=role, state="waiting", mode=mode, worktree=want_wt, deep=deep)
        board.post(
            "coordinator",
            f"招募 **@{name}**（{role} | mode=`{mode}`"
            + (f" | worktree=`{branch}`" if want_wt else "")
            + (" | ⚡ inner native-workflow" if deep else "")
            + (f" | owned={owned_files}" if owned_files else "")
            + f"）\n\n{brief}",
            mentions=[name],
        )
        live_log(f"[swarm-3.0] 📋 @coordinator 招募 @{name} ({role}, mode={mode}, wt={want_wt}, deep={deep})")
        return name, brief

    def wake_workers_parallel(wake_batch: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
        """Wake one or more workers concurrently (coalescing duplicate targets so one sessionId never races)."""
        nonlocal event_count
        if not wake_batch:
            return []

        # Coalesce multiple messages to the same worker into a single wake turn
        merged: dict[str, list[tuple[str, str]]] = {}
        for target_name, sender, msg_text in wake_batch:
            merged.setdefault(target_name, []).append((sender, msg_text))
        dedup_batch: list[tuple[str, str, str]] = []
        for target_name, items in merged.items():
            if len(items) == 1:
                dedup_batch.append((target_name, items[0][0], items[0][1]))
            else:
                combined_sender = ", ".join(dict.fromkeys(s for s, _ in items))
                combined_msg = "\n\n".join(f"From @{s}:\n{m}" for s, m in items)
                dedup_batch.append((target_name, combined_sender, combined_msg))
        wake_batch = dedup_batch

        valid_names = set(workers.keys()) | {"coordinator"}
        roster_summary = "\n".join(
            f"- @{n}: {w['role']} (mode={w['mode']}, state={w['state']}"
            + (f", owned={w['owned_files']}" if w["owned_files"] else "")
            + ")"
            for n, w in workers.items()
        )
        board_snapshot = board.read_excerpt(max_chars=18000)
        next_peer_wakes: list[tuple[str, str, str]] = []
        peer_lock = threading.Lock()

        def run_one(item: tuple[str, str, str], idx: int) -> None:
            nonlocal event_count
            name, sender, incoming_msg = item
            w = workers.get(name)
            if not w:
                return
            board.set_member(name, state="working")
            is_first = not bool(w["sessionId"])
            wt_note = (
                "You are in an isolated git worktree branch. Commit your changes (`git add -A && git commit -m ...`) when ready.\n"
                if w["worktree"]
                else (
                    f"Strictly stay within your owned files: {', '.join(w['owned_files'])}.\n"
                    if w["owned_files"] and w["mode"] != "plan"
                    else ""
                )
            )
            deep_note = (
                "You have ZCode native parallel subagents (`Agent` with `run_in_background=true`, `CreateWorkflow`) enabled — use them for deep parallel exploration or multi-step work.\n"
                if w["deep"]
                else ""
            )
            prompt = (
                f"You are @{name} ({w['role']}) in a collaborative GLM-5.4 Swarm 3.0.\n"
                f"Current Swarm Roster:\n{roster_summary}\n\n"
                f"Trigger message from @{sender}:\n{incoming_msg}\n\n"
                f"{wt_note}{deep_note}"
                "COLLABORATION RULES:\n"
                "- Be autonomous and solve problems collaboratively. If you hit a blocker, unexpected error, or interface question, "
                "do NOT give up — `@mention` a teammate (or `@coordinator` to spawn a specialist like @debugger) in `mentions`.\n"
                "- Reply with a STRICT JSON block in ```json ... ```:\n"
                "```json\n"
                "{\n"
                '  "status": "done | working | blocked",\n'
                '  "message": "Concise board update: concrete findings, actual files changed, commands run + results, or exact blocker",\n'
                '  "mentions": [\n'
                '    {"to": "peer_or_coordinator", "message": "Targeted question, handoff, or status report"}\n'
                "  ]\n"
                "}\n"
                "```\n"
                "- Always mention `coordinator` when your assignment is finished or blocked; mention teammates directly when you need peer coordination.\n\n"
                + (f"=== SHARED BOARD CONTEXT ===\n{board_snapshot}" if is_first else f"=== LATEST BOARD UPDATES ===\n{board.read_excerpt(max_chars=10000)}")
            )
            wf_mode = "alwaysOn" if w["deep"] else (default_workflow_mode if w["mode"] != "plan" else None)
            w_reasoning = scout_reasoning if w["mode"] == "plan" else reasoning
            res = call_agent_fn(
                role=name,
                worker_index=idx,
                prompt=prompt,
                cwd=w["cwd"],
                mode=w["mode"],
                model=model,
                reasoning=w_reasoning,
                timeout=timeout,
                runtime=runtime,
                providers=providers,
                failover_keywords=failover_keywords,
                balance_keys=balance_keys,
                show_progress=show_progress,
                progress_file=progress_file,
                heartbeat=heartbeat,
                claimed_files=claimed_files,
                claim_lock=claim_lock,
                emit_lock=emit_lock,
                resume=w["sessionId"],
                attachments=attachments if is_first else [],
                workflow_mode=wf_mode,
                target=w["target"] if is_first else None,
            )
            # Auto-commit worktree changes if worker forgot
            if w["worktree"] and git_run_fn(w["cwd"], "status", "--porcelain").stdout.strip():
                git_run_fn(w["cwd"], "add", "-A")
                git_run_fn(w["cwd"], "commit", "-m", f"swarm({name}): update")

            if res.get("sessionId"):
                w["sessionId"] = res["sessionId"]
            parsed_w = parse_worker_response(res.get("response") or res.get("stderr") or "", extract_json_fn, valid_names)
            new_state = "failed" if not res.get("ok") else ("done" if parsed_w["status"] == "done" else "waiting")
            w["state"] = new_state

            targets = [m["to"] for m in parsed_w["mentions"] if m["to"] != name]
            board.record_usage(res.get("provider") or "", res.get("usage"))
            board.set_member(name, state=new_state, provider=res.get("provider") or "", turns=board.roster[name].get("turns", 0) + 1)
            board.post(
                name,
                parsed_w["message"],
                mentions=targets,
                meta={"status": parsed_w["status"], "provider": res.get("provider"), "elapsed": f"{res.get('elapsed_sec')}s"},
            )
            all_runs.append(res)
            with peer_lock:
                event_count += 1
                preview = parsed_w["message"].replace("\n", " ")[:120]
                to_label = (" -> " + ",".join(f"@{t}" for t in targets)) if targets else ""
                live_log(f"[swarm-3.0] 💬 @{name}{to_label} [{parsed_w['status']}]: {preview}")
                for m in parsed_w["mentions"]:
                    t = m["to"]
                    if t in workers and t != name:
                        next_peer_wakes.append((t, name, m["message"]))

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(wake_batch))) as pool:
            futs = [pool.submit(run_one, item, alloc_idx()) for item in wake_batch]
            for f in futs:
                f.result()
        return next_peer_wakes

    def merge_worktree_branch(name: str) -> str:
        w = workers.get(name)
        if not w or not w.get("worktree") or not w.get("branch"):
            return f"@{name} 没有独立的 worktree 分支。"
        branch = w["branch"]
        m_res = git_run_fn(cwd, "merge", "--squash", branch)
        if m_res.returncode != 0:
            return f"MERGE_CONFLICT on {branch}:\n{m_res.stdout}\n{m_res.stderr}"
        git_run_fn(cwd, "reset", "HEAD")
        return f"MERGED {branch} into main working tree cleanly."

    try:
        pending_wakes: list[tuple[str, str, str]] = []
        coord_round = 0
        while event_count < max_events:
            coord_round += 1
            human_msg = board.poll_human_inbox()
            if human_msg:
                live_log(f"[swarm-3.0] 🙋 收到用户中途插话: {human_msg[:120]}")

            # First drain any direct peer-to-peer @mentions (only if we still leave budget for coordinator wrap-up!)
            if pending_wakes and (max_events - event_count) > 1:
                # Coalesce duplicates and cap to leave at least 1 event for coordinator
                uniq_targets = list(dict.fromkeys(x[0] for x in pending_wakes))
                allowed_targets = set(uniq_targets[: max(1, min(max_workers, max_events - event_count - 1))])
                batch = [x for x in pending_wakes if x[0] in allowed_targets]
                pending_wakes = []
                live_log(f"[swarm-3.0] ⚡ 同伴 @mention 自动并行唤醒: {list(allowed_targets)}")
                wake_workers_parallel(batch)
                if event_count >= max_events:
                    break
            elif pending_wakes:
                pending_wakes = []

            board.set_member("coordinator", state="working")
            remaining = max(0, max_events - event_count)
            roster_json = json.dumps(
                {n: {"role": w["role"], "mode": w["mode"], "state": w["state"], "worktree": w["worktree"], "deep": w["deep"]} for n, w in workers.items()},
                ensure_ascii=False,
            )
            diff_stat, _ = git_diff_snapshot_fn(cwd)
            must_wrap = remaining <= 2
            coord_prompt = (
                "You are @coordinator, the autonomous lead of a GLM-5.4 Swarm 3.0.\n"
                f"Goal:\n{goal}\n\n"
                f"Budget: round={coord_round}, remaining_worker_events={remaining}, max_workers={max_workers}, "
                f"worktree_available={allow_worktree and git_clean_start}, verify_cmd={verify_cmd or '(auto)'}.\n"
                f"Current Roster: {roster_json}\n"
                f"Current Git Diff Stat:\n{diff_stat}\n\n"
                + ("BUDGET NEAR LIMIT: Wrap up now — merge any remaining worktrees, verify, and emit `finish`.\n\n" if must_wrap else "")
                + "AVAILABLE ACTIONS (output a STRICT JSON block in ```json ... ```):\n"
                "```json\n"
                "{\n"
                '  "thought": "Your concise reasoning posted to the board (what you observe and why you choose the next actions)",\n'
                '  "actions": [\n'
                '    {"type": "spawn", "name": "short-id", "role": "Specialist Role", "mode": "plan|yolo", "worktree": false, "deep": false, "owned_files": ["..."], "target": "", "brief": "Clear autonomous assignment"},\n'
                '    {"type": "mention", "to": "existing-worker-name", "message": "Follow-up instruction, peer feedback, or fix request"},\n'
                '    {"type": "merge", "name": "worktree-worker-name"},\n'
                '    {"type": "verify", "cmd": "exact shell test/check command"},\n'
                '    {"type": "finish", "report": "Honest Actual Execution Report for Gemini verification"}\n'
                "  ]\n"
                "}\n"
                "```\n"
                "AUTONOMY & QUALITY RULES:\n"
                "- NEVER do deep file audits or spawn internal tools yourself — you are the outer Swarm Lead. Immediately emit `spawn` actions in JSON so specialists run in parallel across dual API keys and appear on the live board!\n"
                "- You own the HOW. Dynamically recruit the exact specialists needed (e.g., explorers, coders, debugger, independent reviewer, verifier).\n"
                "- Set `deep: true` ONLY for heavy multi-file exploration/implementation workers (unlocks ZCode native CreateWorkflow & background subagents).\n"
                "- Set `worktree: true` when spawning multiple parallel writers (`mode: yolo`) if `worktree_available=true`.\n"
                "- When a worker hits a blocker or test fails, use collective intelligence: spawn `@debugger` or `@mention` relevant workers to solve it together!\n"
                "- Before `finish`, ensure changes are merged, verification ran, and an independent reviewer/verifier checked the result.\n"
                "- In `finish.report`, be 100% HONEST: list (1) actual files changed & decisions made, (2) obstacles hit & how the swarm resolved them, (3) exact verification commands & raw pass/fail results, (4) any open items for Gemini.\n\n"
                f"=== SHARED MESSAGE BOARD ===\n{board.read_excerpt(max_chars=22000)}"
            )
            c_res = call_agent_fn(
                role="coordinator",
                worker_index=alloc_idx(),
                prompt=coord_prompt,
                cwd=cwd,
                mode="plan",
                model=model,
                reasoning=reasoning,
                timeout=timeout,
                runtime=runtime,
                providers=providers,
                failover_keywords=failover_keywords,
                balance_keys=balance_keys,
                show_progress=show_progress,
                progress_file=progress_file,
                heartbeat=heartbeat,
                claimed_files=claimed_files,
                claim_lock=claim_lock,
                emit_lock=emit_lock,
                resume=coord_session_id,
                attachments=attachments if coord_session_id is None else [],
                disallowed_tools=["Agent", "Task", "CreateWorkflow"],
            )
            all_runs.append(c_res)
            event_count += 1
            if not c_res.get("ok"):
                board.post("coordinator", f"Coordinator turn failed: {c_res.get('stderr') or '(error)'}", kind="system")
                live_log(f"[swarm-3.0] ⚠️ @coordinator (Round {coord_round}) 失败: {c_res.get('stderr')}")
                break
            if c_res.get("sessionId"):
                coord_session_id = c_res["sessionId"]
            board.record_usage(c_res.get("provider") or "", c_res.get("usage"))
            board.set_member("coordinator", state="waiting", provider=c_res.get("provider") or "", turns=board.roster["coordinator"].get("turns", 0) + 1)

            parsed_c = parse_coordinator_actions(c_res.get("response") or c_res.get("stderr") or "", extract_json_fn)
            if parsed_c["thought"]:
                board.post("coordinator", parsed_c["thought"], meta={"round": coord_round, "provider": c_res.get("provider")})
                live_log(f"[swarm-3.0] 🧠 @coordinator (Round {coord_round}): {parsed_c['thought'][:140]}")

            wakes_this_round: list[tuple[str, str, str]] = []
            for act in parsed_c["actions"]:
                atype = str(act.get("type") or "").lower().strip()
                if atype == "spawn":
                    spawned = spawn_worker(act)
                    if spawned:
                        wakes_this_round.append((spawned[0], "coordinator", spawned[1]))
                elif atype == "mention":
                    t_name = str(act.get("to") or "").lstrip("@").strip().lower()
                    t_msg = str(act.get("message") or "").strip()
                    if t_name == "all":
                        for wn in workers:
                            wakes_this_round.append((wn, "coordinator", t_msg))
                        board.post("coordinator", t_msg, mentions=list(workers.keys()))
                    elif t_name in workers and t_msg:
                        wakes_this_round.append((t_name, "coordinator", t_msg))
                        board.post("coordinator", t_msg, mentions=[t_name])
                elif atype == "merge":
                    t_name = str(act.get("name") or "").lstrip("@").strip().lower()
                    msg = merge_worktree_branch(t_name)
                    board.post("system", msg, kind="system")
                    live_log(f"[swarm-3.0] 🔀 {msg}")
                elif atype == "verify":
                    cmd_str = str(act.get("cmd") or verify_cmd or "").strip()
                    if cmd_str:
                        live_log(f"[swarm-3.0] 🧪 运行验收命令: {cmd_str}")
                        verify_res = run_verify_fn(cwd, cmd_str)
                        board.post(
                            "verifier-shell",
                            f"Command: `{cmd_str}` -> rc={verify_res['rc']}\n```\n{verify_res['output']}\n```",
                            kind="verify",
                            mentions=["coordinator"],
                        )

            if wakes_this_round:
                peer_followups = wake_workers_parallel(wakes_this_round)
                pending_wakes.extend(peer_followups)

            if parsed_c["finish"]:
                final_report = parsed_c["final_report"] or parsed_c["thought"]
                finished_cleanly = True
                break

            if not wakes_this_round and not any(str(a.get("type", "")).lower() in ("verify", "merge") for a in parsed_c["actions"]):
                # Coordinator emitted no actionable work — treat as finished cleanly
                final_report = parsed_c["final_report"] or parsed_c["thought"] or (c_res.get("response") or "")
                finished_cleanly = True
                break

        # Auto-merge any unmerged worktrees if loop ended due to budget cap
        if created_worktrees and not finished_cleanly:
            for w_name, _, _ in created_worktrees:
                board.post("system", merge_worktree_branch(w_name), kind="system")

        if verify_cmd and not verify_res["ran"]:
            verify_res = run_verify_fn(cwd, verify_cmd)

        # If budget ran out right after workers replied, give @coordinator 1 final wrap-up turn to synthesize
        if not finished_cleanly and workers:
            live_log("[swarm-3.0] 🏁 唤醒预算已满，正在请 @coordinator 做最终汇总收口...")
            wrap_prompt = (
                "Event budget reached. Do NOT spawn or mention any more workers. "
                "Output ONLY a ```json {\"thought\":\"...\",\"actions\":[{\"type\":\"finish\",\"report\":\"...\"}]} ``` block "
                "synthesizing an honest execution report from the shared board below.\n\n"
                f"=== SHARED MESSAGE BOARD ===\n{board.read_excerpt(max_chars=24000)}"
            )
            w_res = call_agent_fn(
                role="coordinator-wrapup",
                worker_index=alloc_idx(),
                prompt=wrap_prompt,
                cwd=cwd,
                mode="plan",
                model=model,
                reasoning=reasoning,
                timeout=timeout,
                runtime=runtime,
                providers=providers,
                failover_keywords=failover_keywords,
                balance_keys=balance_keys,
                show_progress=show_progress,
                progress_file=progress_file,
                heartbeat=heartbeat,
                claimed_files=claimed_files,
                claim_lock=claim_lock,
                emit_lock=emit_lock,
                resume=coord_session_id,
                disallowed_tools=["Agent", "Task", "CreateWorkflow"],
            )
            all_runs.append(w_res)
            board.record_usage(w_res.get("provider") or "", w_res.get("usage"))
            if w_res.get("ok"):
                parsed_w = parse_coordinator_actions(w_res.get("response") or "", extract_json_fn)
                final_report = parsed_w["final_report"] or parsed_w["thought"] or (w_res.get("response") or "")
                board.post("coordinator", final_report, meta={"round": "final-wrapup", "provider": w_res.get("provider")})
                finished_cleanly = True

        if not final_report:
            final_report = (
                "Swarm 3.0 reached event budget and auto-finalized.\n\n"
                f"See full collaborative transcript in `{board.board_path}` and live dashboard `{board.html_path}`."
            )
    finally:
        for _, wt_dir, branch in created_worktrees:
            git_run_fn(cwd, "worktree", "remove", "--force", str(wt_dir))
            git_run_fn(cwd, "branch", "-D", branch)

    diff_stat, _ = git_diff_snapshot_fn(cwd)
    board.set_status("completed" if verify_res["ok"] else "completed_with_warnings")
    board.set_member("coordinator", state="done")

    report_md = (
        f"# GLM-5.4 Swarm 3.0 诚实执行交付报告\n\n"
        f"- **状态**: `{'PASS' if (finished_cleanly and verify_res['ok']) else 'NEEDS_REVIEW'}`\n"
        f"- **参与成员 ({len(workers) + 1})**: `@coordinator`"
        + (", " + ", ".join(f"`@{n}` ({w['role']})" for n, w in workers.items()) if workers else "")
        + (f"\n- **HTML 看板**: `{board.html_path}`" if board.html_path else "")
        + f"\n- **完整消息板**: `{board.board_path}`\n\n"
        f"## Coordinator 交付总结\n\n{final_report.strip()}\n\n"
        f"## 实际代码变更 (`git diff --stat`)\n```\n{diff_stat}\n```\n"
        + (f"\n## 验收测试输出 (rc={verify_res['rc']})\n```\n{verify_res['output'][-2000:]}\n```\n" if verify_res["ran"] else "")
    )
    report_path = out_dir / "final_report.md"
    report_path.write_text(report_md, encoding="utf-8")

    provider_breakdown: dict[str, int] = {}
    for r in all_runs:
        pid = r.get("provider") or "unknown"
        provider_breakdown[pid] = provider_breakdown.get(pid, 0) + 1
    total_usage = aggregate_usages_fn(all_runs)
    elapsed = round(time.time() - t_all, 2)

    summary = {
        "ok": bool(finished_cleanly and verify_res.get("ok", True)),
        "topology": "dynamic",
        "host": socket.gethostname(),
        "platform": platform.system(),
        "cwd": cwd,
        "out_dir": str(out_dir),
        "board_path": str(board.board_path),
        "html_path": str(board.html_path) if board.html_path else None,
        "events_path": str(board.events_path),
        "inbox_path": str(board.inbox_path),
        "report_path": str(report_path),
        "roster": list(board.roster.values()),
        "verification": verify_res,
        "diff_stat": diff_stat,
        "elapsed_sec": elapsed,
        "agent_runs": len(all_runs),
        "provider_breakdown": provider_breakdown,
        "total_usage": total_usage,
        "final_report": report_md,
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
