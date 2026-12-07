#!/usr/bin/env python3
"""Auto-healing SSH reverse-proxy keeper for Antigravity remote hosts.

Solves the root cause of `context deadline exceeded` / `connection refused` after
laptop sleep or Wi-Fi disconnect/reconnect:
  1. Keeps dedicated `-R <remote_port>:127.0.0.1:<local_proxy_port>` tunnels alive
     for each configured SSH host (decoupled from IDE's own Remote-SSH session).
  2. Uses fast keepalives (`ServerAliveInterval=10`, `ServerAliveCountMax=2`) so
     half-open connections after Wi-Fi drops are detected within ~20 seconds.
  3. Before reconnecting, cleanly frees any stale zombie listener on `<remote_port>`
     without touching the IDE's own SSH session, then immediately rebinds.
  4. Periodically probes active tunnels so silent zombie forwards are auto-healed.

Usage:
  python proxy_keeper.py --hosts scnet-zzai autodl-18251
  python proxy_keeper.py --hosts scnet-zzai autodl-18251 --install-startup
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

DEFAULT_LOCAL_PROXY_PORT = 7897
DEFAULT_REMOTE_PROXY_PORT = 17897
CONFIG_PATH = Path.home() / ".gemini" / "proxy-keeper.json"
LOG_PATH = Path.home() / ".gemini" / "proxy-keeper.log"
PID_PATH = Path.home() / ".gemini" / "proxy-keeper.pid"


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Rotate if log exceeds 1 MB
        if LOG_PATH.is_file() and LOG_PATH.stat().st_size > 1_000_000:
            LOG_PATH.write_text("", encoding="utf-8")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def ssh_bin() -> str:
    if os.name == "nt":
        win_ssh = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
        if win_ssh.is_file():
            return str(win_ssh)
    return "ssh"


def no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def free_stale_remote_port(alias: str, remote_port: int) -> None:
    """Kill ONLY a stale listener bound to 127.0.0.1:<remote_port> on the remote host (pure /proc fallback)."""
    cleanup_cmd = (
        f"if command -v fuser >/dev/null 2>&1; then fuser -k {remote_port}/tcp >/dev/null 2>&1 || true; "
        f"elif command -v ss >/dev/null 2>&1; then "
        f"  PIDS=$(ss -tlnp 2>/dev/null | grep ':{remote_port} ' | grep -oE 'pid=[0-9]+' | cut -d= -f2 | sort -u); "
        f"  [ -n \"$PIDS\" ] && kill -9 $PIDS 2>/dev/null || true; "
        f"elif command -v netstat >/dev/null 2>&1; then "
        f"  PIDS=$(netstat -tlnp 2>/dev/null | grep ':{remote_port} ' | awk '{{print $7}}' | cut -d/ -f1 | grep -E '^[0-9]+$' | sort -u); "
        f"  [ -n \"$PIDS\" ] && kill -9 $PIDS 2>/dev/null || true; "
        f"else "
        f"  python3 -c \"import os,glob,signal; port_hex='{remote_port:04X}'; inodes=set(); "
        f"[inodes.add(p[9]) for fn in ('/proc/net/tcp','/proc/net/tcp6') if os.path.exists(fn) for l in open(fn).readlines()[1:] for p in [l.split()] if len(p)>9 and p[3]=='0A' and p[1].endswith(':'+port_hex)]; "
        f"[os.kill(int(pid), signal.SIGKILL) for pid in os.listdir('/proc') if pid.isdigit() and int(pid)!=os.getpid() and any(os.readlink(fd).startswith('socket:[') and os.readlink(fd)[8:-1] in inodes for fd in glob.glob(f'/proc/{{pid}}/fd/*') if os.path.islink(fd))]\" 2>/dev/null || true; "
        f"fi"
    )
    try:
        subprocess.run(
            [
                ssh_bin(),
                "-n",
                "-o", "BatchMode=yes",
                "-o", "ClearAllForwardings=yes",
                "-o", "ConnectTimeout=8",
                alias,
                cleanup_cmd,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=14,
            creationflags=no_window_flags(),
        )
    except Exception:
        pass


def probe_remote_proxy(alias: str, remote_port: int) -> bool:
    """Verify the remote proxy port actually responds (not a zombie listener)."""
    probe_cmd = (
        f"curl -sI --max-time 6 -x http://127.0.0.1:{remote_port} https://oauth2.googleapis.com/token "
        f"2>/dev/null | grep -qi 'Connection established\\|HTTP/'"
    )
    try:
        res = subprocess.run(
            [
                ssh_bin(),
                "-n",
                "-o", "BatchMode=yes",
                "-o", "ClearAllForwardings=yes",
                "-o", "ConnectTimeout=8",
                alias,
                probe_cmd,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            creationflags=no_window_flags(),
        )
        return res.returncode == 0
    except Exception:
        return False


def keep_host_tunnel(
    alias: str,
    local_proxy_port: int,
    remote_proxy_port: int,
    stop_event: threading.Event,
) -> None:
    """Worker loop for one SSH host: keep -R tunnel alive and self-heal after network drops."""
    backoff = 3
    while not stop_event.is_set():
        # Wait until local Clash/proxy is listening
        if not port_open("127.0.0.1", local_proxy_port, timeout=1.0):
            stop_event.wait(5)
            continue

        # Free any zombie listener from a previous Wi-Fi drop before binding
        free_stale_remote_port(alias, remote_proxy_port)
        if stop_event.is_set():
            break

        argv = [
            ssh_bin(),
            "-N",
            "-o", "BatchMode=yes",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=2",
            "-o", "TCPKeepAlive=yes",
            "-o", "ConnectTimeout=10",
            "-R", f"{remote_proxy_port}:127.0.0.1:{local_proxy_port}",
            alias,
        ]
        log(f"[{alias}] Starting reverse tunnel remote:{remote_proxy_port} -> local:{local_proxy_port}")
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=no_window_flags(),
            )
        except Exception as exc:
            log(f"[{alias}] Failed to launch ssh: {exc}")
            stop_event.wait(backoff)
            backoff = min(backoff * 2, 30)
            continue

        # Monitor process + periodic health probe every 60s to catch silent zombies
        last_probe = time.time()
        started_at = time.time()
        while not stop_event.is_set():
            if proc.poll() is not None:
                err = (proc.stderr.read() if proc.stderr else "").strip()
                log(f"[{alias}] Tunnel exited (rc={proc.returncode}): {err}")
                break
            if time.time() - started_at > 15:
                backoff = 3  # Reset backoff once stable
            if time.time() - last_probe >= 60:
                last_probe = time.time()
                if port_open("127.0.0.1", local_proxy_port, timeout=1.0):
                    if not probe_remote_proxy(alias, remote_proxy_port):
                        log(f"[{alias}] Health probe failed (stale/zombie forward); restarting tunnel...")
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                        break
            stop_event.wait(3)

        if stop_event.is_set() and proc.poll() is None:
            proc.terminate()
            break

        stop_event.wait(backoff)
        backoff = min(backoff * 2, 20)


def save_config(hosts: list[str], local_port: int, remote_port: int) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps(
            {
                "hosts": hosts,
                "local_proxy_port": local_port,
                "remote_proxy_port": remote_port,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def load_config() -> dict:
    if CONFIG_PATH.is_file():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def install_windows_startup() -> Path:
    """Create a silent VBS launcher in Windows Startup folder so proxy_keeper runs on login."""
    if os.name != "nt":
        raise RuntimeError("--install-startup 仅支持 Windows。")
    appdata = os.environ.get("APPDATA", "")
    startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    startup_dir.mkdir(parents=True, exist_ok=True)
    vbs_path = startup_dir / "Antigravity-ProxyKeeper.vbs"
    py_exe = Path(sys.executable)
    pythonw = py_exe.with_name("pythonw.exe")
    runner = str(pythonw if pythonw.is_file() else py_exe)
    script = str(Path(__file__).resolve())
    vbs = (
        'Set WshShell = CreateObject("WScript.Shell")\r\n'
        f'WshShell.Run """{runner}"" ""{script}""", 0, False\r\n'
    )
    vbs_path.write_text(vbs, encoding="utf-8")
    return vbs_path


def stop_existing_keeper() -> None:
    if not PID_PATH.is_file():
        return
    try:
        old_pid = int(PID_PATH.read_text(encoding="utf-8").strip())
        if old_pid and old_pid != os.getpid():
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(old_pid)],
                    capture_output=True,
                    creationflags=no_window_flags(),
                )
            else:
                os.kill(old_pid, 15)
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Antigravity 远程反向代理断网自愈守护进程")
    parser.add_argument("--hosts", nargs="+", help="要守护的 SSH 别名列表（例如 scnet-zzai autodl-18251）")
    parser.add_argument("--local-port", type=int, help=f"本机代理端口（默认 {DEFAULT_LOCAL_PROXY_PORT}）")
    parser.add_argument("--remote-port", type=int, help=f"远端监听端口（默认 {DEFAULT_REMOTE_PROXY_PORT}）")
    parser.add_argument("--install-startup", action="store_true", help="注册到 Windows 开机自启（无黑框后台静默运行）")
    parser.add_argument("--save-only", action="store_true", help="仅保存配置（及开机自启）而不阻塞运行")
    args = parser.parse_args()

    cfg = load_config()
    hosts = args.hosts or cfg.get("hosts") or []
    local_port = args.local_port or cfg.get("local_proxy_port") or DEFAULT_LOCAL_PROXY_PORT
    remote_port = args.remote_port or cfg.get("remote_proxy_port") or DEFAULT_REMOTE_PROXY_PORT

    if not hosts:
        print("请通过 --hosts 指定至少一个 SSH 别名，例如: python proxy_keeper.py --hosts scnet-zzai autodl-18251", file=sys.stderr)
        return 1

    save_config(hosts, local_port, remote_port)
    if args.install_startup:
        vbs = install_windows_startup()
        log(f"Installed Windows Startup launcher: {vbs}")
    if args.save_only:
        return 0

    stop_existing_keeper()
    PID_PATH.parent.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")

    log(f"ProxyKeeper started (PID={os.getpid()}): hosts={hosts}, remote:{remote_port} -> local:{local_port}")
    stop_event = threading.Event()
    threads = [
        threading.Thread(
            target=keep_host_tunnel,
            args=(h, local_port, remote_port, stop_event),
            daemon=True,
            name=f"keeper-{h}",
        )
        for h in hosts
    ]
    for t in threads:
        t.start()

    try:
        while True:
            time.sleep(2)
    except KeyboardInterrupt:
        log("ProxyKeeper stopping...")
        stop_event.set()
        for t in threads:
            t.join(timeout=5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
