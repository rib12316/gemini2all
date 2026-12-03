"""Persistent SSH tunnel launcher for Antigravity IDE + local Clash Verge reverse proxy.

Uses ONE temporary `ssh -J ...` command to create a long-lived master tunnel:
  - Local forward:  127.0.0.1:22222 -> remote 127.0.0.1:<remote_ssh_port>
  - Remote forward: remote 127.0.0.1:7897 -> local 127.0.0.1:7897 (Clash Verge)

Once established, Antigravity IDE connects to `dev-remote` (127.0.0.1:22222)
using ~/.ssh/id_rsa without needing the temporary jump token again, as long as
this tunnel stays alive.

Usage (all forms work):
  python tunnel.py                      # interactive: paste the platform's temporary `ssh -J ...`
  python tunnel.py ssh -J user:TOKEN@jump.example.com:12345 -p 36000 user@host.example.com
  python tunnel.py --alias dev-remote --local-port 22222 --proxy-port 7897 \
                   --remote-proxy-port 7897 ssh -J user:TOKEN@jump.example.com:12345 ...
"""
import argparse
from dataclasses import dataclass
import getpass
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import sys
import time

LOCAL_SSH_PORT = 22222
LOCAL_PROXY_PORT = 7897
REMOTE_PROXY_PORT = 7897
DEFAULT_ALIAS = "dev-remote"
ALIAS_ENV = "DEV_TUNNEL_ALIAS"


@dataclass
class SshSpec:
    user: str
    host: str
    port: int
    jump: str = ""
    identity: str = ""


def parse_host_port(address: str, default: int = 22):
    if address.startswith("["):
        m = re.fullmatch(r"\[([^]]+)](?::(\d+))?", address)
        if not m:
            raise ValueError(f"IPv6 地址格式错误: {address}")
        return m.group(1), int(m.group(2) or default)
    if address.count(":") == 1:
        host, port_s = address.rsplit(":", 1)
        return host, int(port_s)
    return address, default


def parse_ssh_command(command: str) -> SshSpec:
    command = command.strip()
    # Accept Markdown-escaped underscores/at-signs copied from web/chat
    command = re.sub(r"\\([_@])", r"\1", command)
    tokens = shlex.split(command.replace("\\", "\\\\"))
    if not tokens or tokens.pop(0).lower() not in ("ssh", "ssh.exe"):
        raise ValueError("请粘贴以 ssh 开头的完整平台连接命令")

    jump, dest, user, port, identity = "", None, None, 22, ""
    i = 0
    while i < len(tokens):
        opt = tokens[i]
        if opt in ("-J", "-p", "-l", "-i"):
            i += 1
            if i >= len(tokens):
                raise ValueError(f"选项 {opt} 缺少参数")
            val = tokens[i]
        elif opt[:2] in ("-J", "-p", "-l", "-i") and len(opt) > 2:
            opt, val = opt[:2], opt[2:]
        elif opt == "-o":
            i += 2
            continue
        elif opt.startswith("-"):
            i += 1
            continue
        else:
            if dest is not None:
                raise ValueError("请只粘贴 SSH 连接命令，不要附加远端执行命令")
            dest = opt
            i += 1
            continue

        if opt == "-J":
            jump = val
        elif opt == "-p":
            port = int(val)
        elif opt == "-l":
            user = val
        elif opt == "-i":
            identity = str(Path(val).expanduser().resolve())
        i += 1

    if not dest:
        raise ValueError("SSH 命令中缺少目标主机地址")
    if "@" in dest:
        user, dest = dest.rsplit("@", 1)
    host, port = parse_host_port(dest, port)
    user = user or getpass.getuser()
    return SshSpec(user=user, host=host, port=port, jump=jump, identity=identity)


def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def build_tunnel_argv(
    spec: SshSpec,
    local_port: int = LOCAL_SSH_PORT,
    proxy_port: int = LOCAL_PROXY_PORT,
    remote_proxy_port: int = REMOTE_PROXY_PORT,
) -> list[str]:
    ssh_dir = Path.home() / ".ssh"
    default_key = next(
        (p for p in (ssh_dir / "id_ed25519", ssh_dir / "id_rsa") if p.is_file()),
        None,
    )
    key_path = spec.identity or (str(default_key) if default_key else "")

    argv = [
        "ssh",
        "-N",
        "-L", f"127.0.0.1:{local_port}:127.0.0.1:{spec.port}",
        "-R", f"127.0.0.1:{remote_proxy_port}:127.0.0.1:{proxy_port}",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ServerAliveInterval=20",
        "-o", "ServerAliveCountMax=3",
        "-o", "TCPKeepAlive=yes",
        "-o", "ConnectTimeout=20",
        "-o", "ControlMaster=no",
        "-o", "ControlPath=none",
    ]
    if key_path:
        argv += ["-i", key_path, "-o", "IdentitiesOnly=yes"]
    if spec.jump:
        argv += ["-J", spec.jump]
    argv += ["-p", str(spec.port), f"{spec.user}@{spec.host}"]
    return argv


def build_parser() -> argparse.ArgumentParser:
    """Options of the launcher itself; every other token is kept as part of the pasted ssh command."""
    parser = argparse.ArgumentParser(
        prog="tunnel.py",
        description="Antigravity IDE 持久 SSH 隧道 + 本地代理反代启动器",
        epilog=(
            "示例:\n"
            "  python tunnel.py ssh -J user:TOKEN@jump.example.com:12345 -p 36000 user@host.example.com\n"
            "  python tunnel.py --alias dev-remote --local-port 22222 ssh -J ...\n"
            "不带任何参数时进入交互模式，粘贴平台临时 SSH 命令即可。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument(
        "--alias",
        default=os.environ.get(ALIAS_ENV) or DEFAULT_ALIAS,
        help=f"IDE 连接别名，即 ~/.ssh/config 中的 Host 名（默认 {DEFAULT_ALIAS}，可用环境变量 {ALIAS_ENV} 覆盖）",
    )
    parser.add_argument(
        "--local-port", type=int, default=LOCAL_SSH_PORT,
        help=f"本地 SSH 入口端口 127.0.0.1:<port>（默认 {LOCAL_SSH_PORT}）",
    )
    parser.add_argument(
        "--proxy-port", type=int, default=LOCAL_PROXY_PORT,
        help=f"本地代理端口，即 Clash Verge mixed-port（默认 {LOCAL_PROXY_PORT}）",
    )
    parser.add_argument(
        "--remote-proxy-port", type=int, default=REMOTE_PROXY_PORT,
        help=f"远端反向代理监听端口 127.0.0.1:<port>（默认 {REMOTE_PROXY_PORT}）",
    )
    return parser


def pause(message: str = "\n按回车退出...") -> None:
    """Keep the console window open for the user; no-op when stdin is not interactive."""
    if getattr(sys.stdin, "isatty", lambda: False)():
        try:
            input(message)
        except (EOFError, RuntimeError, KeyboardInterrupt):
            pass


def verify_tunnel(alias: str = DEFAULT_ALIAS, proxy_port: int = LOCAL_PROXY_PORT):
    print("\n[检测] 正在通过持久隧道验证免密登录和本地代理反代...")
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", alias, "hostname"],
        capture_output=True, text=True, timeout=15,
    )
    if res.returncode == 0:
        print(f"[OK] 免密登录成功，远端主机名: {res.stdout.strip()}")
    else:
        print(f"[警告] 免密登录测试未通过: {res.stderr.strip()}")
        return

    proxy_res = subprocess.run(
        [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", alias,
            "curl -sI --max-time 8 https://www.google.com | head -n 1",
        ],
        capture_output=True, text=True, timeout=15,
    )
    line = proxy_res.stdout.strip()
    if proxy_res.returncode == 0 and line:
        print(f"[OK] 本地代理反代生效 ({proxy_port}): {line}")
    else:
        print(f"[提示] 代理测试未返回 200（请确认本地 Clash Verge 正在运行且监听 {proxy_port}）")
        if proxy_res.stderr.strip():
            print(f"       详情: {proxy_res.stderr.strip()}")


def main() -> int:
    # Options of this launcher are consumed; the pasted `ssh -J ...` command is left untouched.
    args, ssh_tokens = build_parser().parse_known_args()

    print("=" * 68)
    print("  Antigravity IDE 持久 SSH 隧道 + 本地代理反代启动器")
    print("=" * 68)

    if not port_open("127.0.0.1", args.proxy_port):
        print(f"[警告] 未检测到本机 127.0.0.1:{args.proxy_port} 监听，请先启动 Clash Verge！")
    else:
        print(f"[OK] 已检测到本地代理端口 127.0.0.1:{args.proxy_port}")

    if port_open("127.0.0.1", args.local_port):
        print(f"\n[提示] 本地隧道端口 127.0.0.1:{args.local_port} 已经在运行中。")
        verify_tunnel(args.alias, args.proxy_port)
        print(f"\n直接回 Antigravity IDE 连接 {args.alias} 即可。")
        pause("\n按回车退出本窗口...")
        return 0

    if ssh_tokens:
        raw_cmd = " ".join(ssh_tokens)
    else:
        print("\n请从云平台复制最新的临时 SSH 命令（ssh -J ...），粘贴后按回车：")
        try:
            raw_cmd = input("> ").strip()
        except (EOFError, RuntimeError):
            print("\n[错误] 未提供 SSH 连接命令。")
            return 1

    try:
        spec = parse_ssh_command(raw_cmd)
    except Exception as exc:
        print(f"\n[错误] {exc}")
        pause("\n按回车退出...")
        return 1

    argv = build_tunnel_argv(
        spec,
        local_port=args.local_port,
        proxy_port=args.proxy_port,
        remote_proxy_port=args.remote_proxy_port,
    )
    print(f"\n[启动] 正在建立持久隧道 -> {spec.user}@{spec.host}:{spec.port}")
    print(f"       本地 SSH 入口 : 127.0.0.1:{args.local_port} (Antigravity 连接别名: {args.alias})")
    print(f"       远端代理反代  : 远端 127.0.0.1:{args.remote_proxy_port} -> 本地 127.0.0.1:{args.proxy_port}")
    print("       (如目标机尚未配置公钥，可能会提示输入一次目标机密码)\n")

    proc = subprocess.Popen(argv)

    deadline = time.time() + 45
    ready = False
    while time.time() < deadline:
        if proc.poll() is not None:
            print(f"\n[失败] SSH 隧道进程提前退出（exit code={proc.returncode}）。")
            print(f"       常见原因：临时跳板 Token 已过期、密码输入错误，或远端端口 {args.remote_proxy_port} 已被占用。")
            pause("\n按回车退出...")
            return proc.returncode or 1
        if port_open("127.0.0.1", args.local_port, timeout=0.3):
            ready = True
            break
        time.sleep(0.5)

    if not ready:
        print("\n[失败] 等待本地隧道端口就绪超时，请检查上方输出。")
        proc.terminate()
        pause("\n按回车退出...")
        return 1

    print(f"[在线] 持久隧道已建立！本地端口 127.0.0.1:{args.local_port} 已就绪。")
    verify_tunnel(args.alias, args.proxy_port)
    print("\n" + "=" * 68)
    print(f"  现在可以在 Antigravity IDE 中直接连接: {args.alias}")
    print("  只要不关闭此窗口且不断网，即使平台临时 Token 过期也能随时免密重连！")
    print("  按 Ctrl+C 可安全关闭隧道。")
    print("=" * 68 + "\n")

    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                print(f"\n[已断开] {time.strftime('%H:%M:%S')} 持久隧道已退出 (exit code={rc})。")
                print("         请从平台复制新的临时 SSH 命令重新运行本脚本。")
                break
            time.sleep(5)
    except KeyboardInterrupt:
        print("\n[退出] 正在关闭持久隧道...")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        print("[完成] 隧道已关闭。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
