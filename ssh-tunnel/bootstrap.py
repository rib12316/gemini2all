#!/usr/bin/env python3
"""Universal one-stop SSH passwordless + local reverse-proxy bootstrapper for Antigravity.

Designed for freshly installed machines & brand-new remote servers (root or non-root):
  1. Auto-ensures a local SSH keypair (~/.ssh/id_ed25519 or ~/.ssh/id_rsa).
  2. Auto-detects the local proxy port on Windows/macOS/Linux (Clash Verge 7897, Clash 7890,
     v2rayN 10809/10808, Windows system proxy, or env vars).
  3. Accepts ANY `ssh ...` command + one-time password (fed non-interactively via SSH_ASKPASS,
     never written to disk) and automatically chooses the right connection architecture:
       - `direct` mode (AutoDL, SeetaCloud, VPS, FRP/UUNAT, fixed jump hosts):
         Installs your public key + remote proxy configs (~/.curlrc, ~/.wgetrc, ~/.local-proxy.sh,
         ~/.bashrc, and /etc/environment if root), writes `Host <alias>` with `RemoteForward` into
         ~/.ssh/config, and exits cleanly. No background tunnel window needed!
       - `tunnel` mode (HiDevLab / expiring `jt_...` or `user:TOKEN@...` jump hosts):
         Opens ONE persistent `-L` + `-R` tunnel (consuming the one-time token only once), pushes
         your public key + remote proxy configs through the tunnel, writes `Host <alias>` ->
         127.0.0.1:<local_port> into ~/.ssh/config, and keeps the tunnel alive!

Both modes configure non-interactive proxy rules (~/.curlrc, ~/.wgetrc, line-1 ~/.bashrc,
/etc/environment) so Antigravity IDE's very first remote backend download runs at full local-proxy speed.
"""
from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

from tunnel import (
    LOCAL_PROXY_PORT,
    LOCAL_SSH_PORT,
    REMOTE_PROXY_PORT,
    SshSpec,
    build_tunnel_argv,
    parse_ssh_command,
    pause,
    port_open,
)

COMMON_PROXY_PORTS = (7897, 7890, 10809, 10808, 7891, 2080, 1080)


def detect_local_proxy_port(default: int = LOCAL_PROXY_PORT) -> tuple[int, bool]:
    """Return (port, is_listening) by checking env, Windows registry/Clash Verge, and common ports."""
    candidates: list[int] = []

    # 1. Environment variables
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(key, "")
        m = re.search(r":(\d{2,5})\b", val)
        if m:
            candidates.append(int(m.group(1)))

    # 2. Windows system proxy & Clash Verge config
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as k:
                enabled, _ = winreg.QueryValueEx(k, "ProxyEnable")
                server, _ = winreg.QueryValueEx(k, "ProxyServer")
                if enabled and server:
                    m = re.search(r":(\d{2,5})\b", str(server))
                    if m:
                        candidates.append(int(m.group(1)))
        except Exception:
            pass

        appdata = os.environ.get("APPDATA", "")
        if appdata:
            verge_cfg = Path(appdata) / "io.github.clash-verge-rev.clash-verge-rev" / "verge.yaml"
            if verge_cfg.is_file():
                try:
                    txt = verge_cfg.read_text(encoding="utf-8", errors="ignore")
                    m = re.search(r"verge_mixed_port:\s*(\d+)", txt)
                    if m:
                        candidates.append(int(m.group(1)))
                except OSError:
                    pass

    candidates.extend(COMMON_PROXY_PORTS)
    seen: set[int] = set()
    for port in candidates:
        if port in seen or not (1 <= port <= 65535):
            continue
        seen.add(port)
        if port_open("127.0.0.1", port, timeout=0.25):
            return port, True

    first = candidates[0] if candidates else default
    return first, port_open("127.0.0.1", first, timeout=0.25)


def ensure_local_ssh_key(preferred_identity: str = "") -> tuple[Path, str]:
    """Ensure a local SSH keypair exists; generate ~/.ssh/id_ed25519 if none exists."""
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(ssh_dir, 0o700)
        except OSError:
            pass

    candidates: list[Path] = []
    if preferred_identity:
        candidates.append(Path(preferred_identity).expanduser())
    candidates += [
        ssh_dir / "id_ed25519",
        ssh_dir / "id_rsa",
    ]

    for priv in candidates:
        pub = Path(str(priv) + ".pub")
        if priv.is_file() and pub.is_file():
            pub_text = pub.read_text(encoding="utf-8").strip()
            if pub_text:
                return priv.resolve(), pub_text

    target_priv = ssh_dir / "id_ed25519"
    print(f"[密钥] 本机尚未检测到 SSH 密钥对，正在自动生成免口令密钥: {target_priv}")
    res = subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(target_priv), "-N", "", "-q"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"ssh-keygen 生成密钥失败: {res.stderr.strip()}")
    pub_path = Path(str(target_priv) + ".pub")
    return target_priv.resolve(), pub_path.read_text(encoding="utf-8").strip()


def is_ephemeral_jump(jump: str) -> bool:
    """Detect short-lived / token-based jump hosts (e.g., jt_xxx:TOKEN@host:port)."""
    if not jump:
        return False
    for hop in jump.split(","):
        if "@" not in hop:
            continue
        user_part = hop.rsplit("@", 1)[0]
        if user_part.startswith("jt_") or ":" in user_part or len(user_part) >= 36:
            return True
    return False


def suggest_alias(spec: SshSpec, is_tunnel: bool) -> str:
    if is_tunnel:
        last_octet = spec.host.split(".")[-1] if re.fullmatch(r"[\d.]+", spec.host) else ""
        return f"dev-tunnel-{last_octet}" if last_octet else "dev-remote"
    host_clean = re.sub(r"[^A-Za-z0-9.-]+", "-", spec.host).strip("-")
    parts = host_clean.split(".")
    short = parts[0] if parts[0] not in ("connect", "ssh", "www") or len(parts) < 2 else f"{parts[0]}-{parts[1]}"
    if spec.port != 22:
        return f"{short}-{spec.port}"
    return short or "dev-server"


def build_remote_setup_script(pub_key: str, remote_proxy_port: int | None) -> str:
    """Build an idempotent POSIX shell script (safe for both root and non-root users)."""
    lines = [
        "set -e",
        "umask 077",
        "mkdir -p ~/.ssh && chmod 700 ~/.ssh",
        "touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys",
        f"PUB_KEY={_sh_single_quote(pub_key)}",
        'grep -qxF "$PUB_KEY" ~/.ssh/authorized_keys 2>/dev/null || printf "%s\\n" "$PUB_KEY" >> ~/.ssh/authorized_keys',
    ]

    if remote_proxy_port:
        proxy_url = f"http://127.0.0.1:{remote_proxy_port}"
        no_proxy = "localhost,127.0.0.1,::1"
        lines += [
            # 1. curl & wget (unconditionally used by non-interactive Antigravity / IDE server downloads!)
            "cat <<'EOF' > ~/.curlrc",
            f"proxy = {proxy_url}",
            f"noproxy = {no_proxy}",
            "EOF",
            "cat <<'EOF' > ~/.wgetrc",
            "use_proxy = on",
            f"http_proxy = {proxy_url}",
            f"https_proxy = {proxy_url}",
            f"no_proxy = {no_proxy}",
            "EOF",
            # 2. User-level ~/.local-proxy.sh + line-1 ~/.bashrc & ~/.zshenv (works for non-root & non-PAM containers!)
            "cat <<'EOF' > ~/.local-proxy.sh",
            "proxy_on() {",
            f"  export http_proxy={proxy_url} https_proxy={proxy_url}",
            f"  export HTTP_PROXY={proxy_url} HTTPS_PROXY={proxy_url} ALL_PROXY={proxy_url}",
            f"  export no_proxy={no_proxy} NO_PROXY={no_proxy}",
            "}",
            "proxy_off() {",
            "  unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY",
            "}",
            "proxy_on",
            "EOF",
            "chmod 600 ~/.local-proxy.sh",
            '[ -s ~/.bashrc ] || printf "\\n" > ~/.bashrc',
            "grep -qF '.local-proxy.sh' ~/.bashrc 2>/dev/null || "
            "(tmp=$(mktemp) && printf '[ -f ~/.local-proxy.sh ] && . ~/.local-proxy.sh\\n' > \"$tmp\" && cat ~/.bashrc >> \"$tmp\" && mv \"$tmp\" ~/.bashrc)",
            "if [ -f ~/.zshenv ] || command -v zsh >/dev/null 2>&1; then "
            "touch ~/.zshenv && (grep -qF '.local-proxy.sh' ~/.zshenv 2>/dev/null || printf '[ -f ~/.local-proxy.sh ] && . ~/.local-proxy.sh\\n' >> ~/.zshenv); "
            "fi",
            # 3. System-level /etc/environment & /etc/profile.d if root (or passwordless sudo)
            "if [ \"$(id -u)\" = \"0\" ] && [ -w /etc ]; then",
            "  sed -i '/_proxy=\\|_PROXY=/d' /etc/environment 2>/dev/null || true",
            "  cat <<'EOF' >> /etc/environment",
            f"http_proxy={proxy_url}",
            f"https_proxy={proxy_url}",
            f"HTTP_PROXY={proxy_url}",
            f"HTTPS_PROXY={proxy_url}",
            f"ALL_PROXY={proxy_url}",
            f"no_proxy={no_proxy}",
            f"NO_PROXY={no_proxy}",
            "EOF",
            "  cp ~/.local-proxy.sh /etc/profile.d/local-proxy.sh 2>/dev/null && chmod 644 /etc/profile.d/local-proxy.sh || true",
            "fi",
        ]

    lines.append('echo "BOOTSTRAP_OK host=$(hostname) user=$(whoami)"')
    return "\n".join(lines) + "\n"


def _sh_single_quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


class AskPassContext:
    """Temporary cross-platform SSH_ASKPASS helper so the user never types a password twice."""

    def __init__(self, password: str):
        self.password = password
        self._tmpdir: str | None = None
        self.helper_path: str | None = None

    def __enter__(self) -> dict[str, str]:
        env = os.environ.copy()
        if not self.password:
            return env

        self._tmpdir = tempfile.mkdtemp(prefix="agy-askpass-")
        tdir = Path(self._tmpdir)

        if os.name == "nt":
            helper = self._build_windows_helper(tdir)
        else:
            helper = tdir / "askpass.sh"
            helper.write_text('#!/bin/sh\nprintf "%s\\n" "$AGY_SSH_PASS"\n', encoding="utf-8")
            os.chmod(helper, stat.S_IRWXU)

        self.helper_path = str(helper)
        env["AGY_SSH_PASS"] = self.password
        env["SSH_ASKPASS"] = self.helper_path
        env["SSH_ASKPASS_REQUIRE"] = "force"
        env.setdefault("DISPLAY", "127.0.0.1:0")
        return env

    def _build_windows_helper(self, tdir: Path) -> Path:
        csc = Path(os.environ.get("WINDIR", r"C:\Windows")) / r"Microsoft.NET\Framework64\v4.0.30319\csc.exe"
        if csc.is_file():
            cs_file = tdir / "askpass.cs"
            exe_file = tdir / "askpass.exe"
            cs_file.write_text(
                "using System;\n"
                "class P { static int Main() { "
                'Console.WriteLine(Environment.GetEnvironmentVariable("AGY_SSH_PASS") ?? ""); '
                "return 0; } }\n",
                encoding="utf-8",
            )
            res = subprocess.run(
                [str(csc), "/nologo", "/target:exe", f"/out:{exe_file}", str(cs_file)],
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0 and exe_file.is_file():
                return exe_file

        # Fallback .cmd wrapper if csc.exe is unavailable (delayed expansion protects &, %, ^, |, <, >)
        cmd_file = tdir / "askpass.cmd"
        cmd_file.write_text(
            "@echo off\r\nsetlocal EnableDelayedExpansion\r\necho(!AGY_SSH_PASS!\r\n",
            encoding="utf-8",
        )
        return cmd_file

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)


def format_ssh_config_block(
    alias: str,
    spec: SshSpec,
    identity_file: Path,
    mode: str,
    local_port: int,
    local_proxy_port: int | None,
    remote_proxy_port: int | None,
) -> str:
    key_str = str(identity_file).replace("\\", "/")
    home_str = str(Path.home()).replace("\\", "/")
    if key_str.startswith(home_str + "/"):
        key_str = "~" + key_str[len(home_str):]

    lines = [f"# BEGIN gemini2all:{alias}"]
    if mode == "tunnel":
        lines += [
            f"Host {alias}",
            "    HostName 127.0.0.1",
            f"    Port {local_port}",
            f"    User {spec.user}",
            f"    IdentityFile {key_str}",
            "    IdentitiesOnly yes",
            "    StrictHostKeyChecking no",
            "    UserKnownHostsFile /dev/null",
            "    ServerAliveInterval 20",
            "    ServerAliveCountMax 3",
        ]
    else:
        jump_alias = f"{alias}-jump"
        if spec.jump:
            # Support fixed static jump host cleanly in ~/.ssh/config
            hop = spec.jump.split(",")[0]
            j_user, j_addr = hop.rsplit("@", 1)
            j_host, j_port = (j_addr.rsplit(":", 1) if ":" in j_addr else (j_addr, "22"))
            lines += [
                f"Host {jump_alias}",
                f"    HostName {j_host}",
                f"    Port {j_port}",
                f"    User {j_user}",
                "    StrictHostKeyChecking accept-new",
                "    ServerAliveInterval 30",
                "    ServerAliveCountMax 3",
                "",
            ]
        lines += [
            f"Host {alias}",
            f"    HostName {spec.host}",
            f"    Port {spec.port}",
            f"    User {spec.user}",
            f"    IdentityFile {key_str}",
            "    IdentitiesOnly yes",
            "    StrictHostKeyChecking accept-new",
            "    ServerAliveInterval 30",
            "    ServerAliveCountMax 3",
        ]
        if spec.jump:
            lines.append(f"    ProxyJump {jump_alias}")
        if local_proxy_port and remote_proxy_port:
            lines.append(f"    RemoteForward {remote_proxy_port} 127.0.0.1:{local_proxy_port}")
    lines.append(f"# END gemini2all:{alias}")
    return "\n".join(lines)


def upsert_ssh_config(config_path: Path, alias: str, block: str) -> None:
    """Idempotently insert or replace an alias block in ~/.ssh/config."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    existing = config_path.read_text(encoding="utf-8") if config_path.is_file() else ""
    newline = "\r\n" if "\r\n" in existing else ("\r\n" if os.name == "nt" and not existing else "\n")
    norm = existing.replace("\r\n", "\n")

    # 1. Replace managed `# BEGIN gemini2all:<alias>` ... `# END gemini2all:<alias>` block if present
    managed_pat = re.compile(
        rf"^# BEGIN gemini2all:{re.escape(alias)}\n.*?^# END gemini2all:{re.escape(alias)}\n?",
        flags=re.MULTILINE | re.DOTALL,
    )
    if managed_pat.search(norm):
        updated = managed_pat.sub(block + "\n", norm, count=1)
    else:
        # 2. Otherwise replace an unmanaged `Host <alias>` stanza if exact match exists
        host_pat = re.compile(
            rf"^[ \t]*Host[ \t]+{re.escape(alias)}[ \t]*\n(?:[ \t]+[^\n]+\n|\n)*(?=^[ \t]*Host[ \t]+|\Z)",
            flags=re.MULTILINE,
        )
        if host_pat.search(norm):
            updated = host_pat.sub(block + "\n\n", norm, count=1)
        else:
            sep = "" if (not norm or norm.endswith("\n\n")) else ("\n" if norm.endswith("\n") else "\n\n")
            updated = norm + sep + block + "\n"

    config_path.write_text(updated.replace("\n", newline), encoding="utf-8", newline="")
    if os.name != "nt":
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass


def run_remote_bootstrap_over_ssh(
    target_argv: list[str],
    setup_script: str,
    password: str,
    timeout: int = 45,
) -> subprocess.CompletedProcess:
    with AskPassContext(password) as env:
        return subprocess.run(
            target_argv + ["tr -d '\\r' | sh -s"],
            input=setup_script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )


def add_windows_proxy_bypass(entries: list[str]) -> tuple[list[str], str]:
    """Add host/CIDR wildcards (e.g. `12.8.*`) to Windows ProxyOverride and refresh WinINet."""
    if os.name != "nt":
        raise RuntimeError("--bypass-proxy 仅支持 Windows 系统代理注册表。")
    import ctypes
    import winreg

    reg_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
        try:
            cur_override, reg_type = winreg.QueryValueEx(key, "ProxyOverride")
        except FileNotFoundError:
            cur_override, reg_type = "<local>", winreg.REG_SZ
        parts = [p.strip() for p in str(cur_override).split(";") if p.strip()]
        added: list[str] = []
        for raw in entries:
            item = raw.strip()
            if not item or item in parts:
                continue
            if "<local>" in parts:
                parts.insert(parts.index("<local>"), item)
            else:
                parts.append(item)
            added.append(item)
        new_override = ";".join(parts)
        if added:
            winreg.SetValueEx(key, "ProxyOverride", 0, reg_type, new_override)

    wininet = ctypes.windll.wininet
    wininet.InternetSetOptionW(0, 39, 0, 0)  # INTERNET_OPTION_SETTINGS_CHANGED
    wininet.InternetSetOptionW(0, 37, 0, 0)  # INTERNET_OPTION_REFRESH
    return added, new_override


def detect_containerssh_gateway(alias: str) -> bool:
    """Detect ContainerSSH / platform-managed SSH gateways that ignore container authorized_keys."""
    try:
        res = subprocess.run(
            ["ssh", "-v", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", alias, "true"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        return "containerssh" in (res.stderr or "").lower()
    except Exception:
        return False


def build_container_reverse_tunnel_script(
    pub_key: str,
    jump_user: str,
    jump_internal_ip: str,
    reverse_port: int = 23405,
    container_ssh_port: int = 2222,
    proxy_port: int = REMOTE_PROXY_PORT,
    persist_dir: str = "/private/xx",
) -> str:
    """Generate a self-healing container startup script for isolated K8s/HPC clusters (e.g. Muxi/Aofei)."""
    key_dir = f"{persist_dir.rstrip('/')}/.ssh_muxi"
    proxy_url = f"http://127.0.0.1:{proxy_port}"
    no_proxy = f"localhost,127.0.0.1,::1,{jump_internal_ip}"
    return (
        "#!/usr/bin/env bash\n"
        "set -e\n"
        "which sshd >/dev/null 2>&1 || (apt-get update && apt-get install -y openssh-server)\n"
        "mkdir -p /run/sshd ~/.ssh && chmod 700 ~/.ssh\n"
        f"grep -q '^Port {container_ssh_port}' /etc/ssh/sshd_config || echo 'Port {container_ssh_port}' >> /etc/ssh/sshd_config\n"
        "grep -q '^PermitRootLogin yes' /etc/ssh/sshd_config || echo 'PermitRootLogin yes' >> /etc/ssh/sshd_config\n"
        "grep -q '^PubkeyAuthentication yes' /etc/ssh/sshd_config || echo 'PubkeyAuthentication yes' >> /etc/ssh/sshd_config\n"
        "grep -q '^AllowTcpForwarding yes' /etc/ssh/sshd_config || echo 'AllowTcpForwarding yes' >> /etc/ssh/sshd_config\n"
        "ssh-keygen -A >/dev/null 2>&1 || true\n"
        f"PUB_KEY={_sh_single_quote(pub_key)}\n"
        'grep -qxF "$PUB_KEY" ~/.ssh/authorized_keys 2>/dev/null || printf "%s\\n" "$PUB_KEY" >> ~/.ssh/authorized_keys\n'
        "chmod 600 ~/.ssh/authorized_keys\n"
        "pgrep -x sshd >/dev/null 2>&1 || /usr/sbin/sshd\n\n"
        "cat <<'EOF' > ~/.curlrc\n"
        f"proxy = {proxy_url}\n"
        f"noproxy = {no_proxy}\n"
        "EOF\n"
        "cat <<'EOF' > ~/.wgetrc\n"
        "use_proxy = on\n"
        f"http_proxy = {proxy_url}\n"
        f"https_proxy = {proxy_url}\n"
        f"no_proxy = {no_proxy}\n"
        "EOF\n"
        "cat <<'EOF' > ~/.local-proxy.sh\n"
        f"export http_proxy={proxy_url} https_proxy={proxy_url} all_proxy=socks5h://127.0.0.1:{proxy_port}\n"
        f"export HTTP_PROXY={proxy_url} HTTPS_PROXY={proxy_url} ALL_PROXY=socks5h://127.0.0.1:{proxy_port}\n"
        f"export no_proxy={no_proxy} NO_PROXY={no_proxy}\n"
        "EOF\n"
        "grep -qF '.local-proxy.sh' ~/.bashrc 2>/dev/null || sed -i '1i [ -f ~/.local-proxy.sh ] && . ~/.local-proxy.sh' ~/.bashrc\n\n"
        f"mkdir -p {key_dir} && chmod 700 {key_dir}\n"
        f'if [ ! -f "{key_dir}/id_ed25519" ]; then\n'
        f'  ssh-keygen -t ed25519 -N "" -C "container-reverse-tunnel" -f "{key_dir}/id_ed25519" >/dev/null\n'
        "fi\n"
        f'chmod 600 "{key_dir}/id_ed25519"\n'
        f"if ! pgrep -f '{reverse_port}:127.0.0.1:{container_ssh_port}' >/dev/null 2>&1; then\n"
        f"  nohup bash -c 'while true; do ssh -N -i {key_dir}/id_ed25519 -o StrictHostKeyChecking=no "
        f"-o ServerAliveInterval=30 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes "
        f"-R {reverse_port}:127.0.0.1:{container_ssh_port} {jump_user}@{jump_internal_ip}; sleep 5; done' >/tmp/ssh_reverse_tunnel.log 2>&1 &\n"
        "fi\n"
        'echo "CONTAINER_SSH_AND_TUNNEL_READY"\n'
    )


def install_antigravity_skill(skill_root: Path | None = None) -> Path:
    """Install ssh-tunnel/skill/SKILL.md into the user's global Antigravity skills directory."""
    src = Path(__file__).resolve().parent / "skill" / "SKILL.md"
    if not src.is_file():
        raise FileNotFoundError(f"未找到 Skill 源文件: {src}")
    dest_dir = (skill_root or (Path.home() / ".gemini" / "antigravity" / "skills")) / "ssh-bootstrap"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "SKILL.md"
    shutil.copy2(src, dest)
    return dest


def verify_alias(
    alias: str,
    check_proxy: bool,
    proxy_port: int | None,
    pub_key: str = "",
    password: str = "",
) -> bool:
    print(f"\n[验收] 正在测试 `ssh {alias}` 免密登录...")
    res = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", alias, "hostname"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    is_containerssh = False
    if res.returncode != 0:
        if detect_containerssh_gateway(alias):
            is_containerssh = True
            print("[提示] 检测到目标为 ContainerSSH 平台网关（如超算互联网 SCNet），网关在进入容器前校验平台端公钥，")
            print("       不会读取容器内的 ~/.ssh/authorized_keys。请将下方本机公钥粘贴到平台网页端「SSH 密钥管理」即可免密：")
            if pub_key:
                print(f"\n{pub_key}\n")
        else:
            print(f"[失败] 免密登录未通过: {res.stderr.strip()}", file=sys.stderr)
            return False
    else:
        print(f"[OK] 免密登录成功！远端主机: {res.stdout.strip()}")

    if check_proxy:
        proxy_cmd = ["ssh", "-o", "ConnectTimeout=12", alias, "curl -sI --max-time 8 https://github.com | head -n 1"]
        if not is_containerssh:
            proxy_cmd.insert(1, "-o")
            proxy_cmd.insert(2, "BatchMode=yes")
            p_res = subprocess.run(
                proxy_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
        elif password:
            with AskPassContext(password) as env:
                p_res = subprocess.run(
                    [
                        "ssh",
                        "-o",
                        "PreferredAuthentications=password,keyboard-interactive",
                        "-o",
                        "PubkeyAuthentication=no",
                        "-o",
                        "ConnectTimeout=12",
                        alias,
                        "curl -sI --max-time 8 https://github.com | head -n 1",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    env=env,
                )
        else:
            p_res = None

        if p_res is not None:
            first = p_res.stdout.strip()
            if p_res.returncode == 0 and first:
                print(f"[OK] 远端反代下载加速已生效 (本地端口 {proxy_port}): {first}")
            else:
                print(
                    f"[提示] 远端 curl 测试未返回 HTTP 200（请确认本机代理软件已启动并监听 127.0.0.1:{proxy_port}）"
                )
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bootstrap.py",
        description="新机器/新服务器一键免密 + Antigravity 后端反代加速配置工具（自动适配普通直连、ContainerSSH 与临时跳板）",
        allow_abbrev=False,
    )
    parser.add_argument("--alias", help="写入 ~/.ssh/config 的主机别名（默认根据地址自动生成）")
    parser.add_argument(
        "--mode",
        choices=["auto", "direct", "tunnel"],
        default="auto",
        help="连接模式：auto（默认，自动识别普通主机 vs 临时跳板）、direct（直连写 RemoteForward）、tunnel（持久本地隧道）",
    )
    parser.add_argument("--password", help="目标机器密码（可选；未传且交互运行时会安全隐式询问）")
    parser.add_argument("--local-port", type=int, default=LOCAL_SSH_PORT, help=f"tunnel 模式本地端口（默认 {LOCAL_SSH_PORT}）")
    parser.add_argument("--proxy-port", type=int, help="本机代理端口（默认自动检测 Clash Verge 7897 / Clash 7890 / v2rayN 等）")
    parser.add_argument("--remote-proxy-port", type=int, default=REMOTE_PROXY_PORT, help=f"远端反代监听端口（默认 {REMOTE_PROXY_PORT}）")
    parser.add_argument("--no-proxy", action="store_true", help="仅配置免密登录，不配置反向代理")
    parser.add_argument("--ssh-config", help="自定义 ~/.ssh/config 路径（默认 ~/.ssh/config）")
    parser.add_argument(
        "--bypass-proxy",
        help="Windows 快捷工具：将分号分隔的内网网段加入系统代理绕过列表（如 \"12.8.*;60.28.74.250\"）并立即刷新生效",
    )
    parser.add_argument(
        "--install-skill",
        action="store_true",
        help="将 ssh-bootstrap Skill 安装到本机全局 ~/.gemini/antigravity/skills/ 目录，供所有新会话自动调用",
    )
    return parser


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    args, ssh_tokens = build_parser().parse_known_args()

    if args.install_skill:
        dest = install_antigravity_skill()
        print(f"[OK] 已安装全局 Antigravity Skill: {dest}")
        if not ssh_tokens and not args.bypass_proxy:
            return 0

    if args.bypass_proxy:
        entries = [x.strip() for x in re.split(r"[;,]+", args.bypass_proxy) if x.strip()]
        added, new_override = add_windows_proxy_bypass(entries)
        print(f"[OK] 已更新 Windows 系统代理绕过列表 (新增: {added or '无，均已存在'})")
        print(f"     ProxyOverride = {new_override}")
        if not ssh_tokens:
            return 0

    print("=" * 70)
    print("  Antigravity 远程免密 + 本地代理反代 一键初始化工具")
    print("=" * 70)

    # 1. Local SSH keypair
    key_path, pub_key = ensure_local_ssh_key()
    print(f"[OK] 本机公钥就绪: {key_path}.pub")

    # 2. Local proxy detection
    if args.no_proxy:
        local_proxy_port, remote_proxy_port, proxy_listening = None, None, False
        print("[代理] 已指定 --no-proxy，跳过反向代理配置。")
    else:
        if args.proxy_port:
            local_proxy_port = args.proxy_port
            proxy_listening = port_open("127.0.0.1", local_proxy_port)
        else:
            local_proxy_port, proxy_listening = detect_local_proxy_port()
        remote_proxy_port = args.remote_proxy_port
        state_str = "运行中" if proxy_listening else "当前未监听（请记得打开代理软件）"
        print(f"[代理] 本机代理端口: 127.0.0.1:{local_proxy_port} ({state_str}) -> 远端 127.0.0.1:{remote_proxy_port}")

    # 3. Read SSH command
    if ssh_tokens:
        raw_cmd = " ".join(ssh_tokens)
    else:
        print("\n请粘贴完整的 SSH 连接命令（如 `ssh -p 10021 root@xxx` 或 `ssh -J ... root@xxx`）：")
        try:
            raw_cmd = input("> ").strip()
        except (EOFError, RuntimeError):
            print("[错误] 未输入 SSH 命令。", file=sys.stderr)
            return 1

    try:
        spec = parse_ssh_command(raw_cmd)
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        pause()
        return 1

    if spec.identity:
        key_path, pub_key = ensure_local_ssh_key(spec.identity)

    resolved_mode = args.mode
    if resolved_mode == "auto":
        resolved_mode = "tunnel" if is_ephemeral_jump(spec.jump) else "direct"

    alias = args.alias or suggest_alias(spec, is_tunnel=(resolved_mode == "tunnel"))
    if getattr(sys.stdin, "isatty", lambda: False)() and not args.alias and not ssh_tokens:
        custom = input(f"请输入连接别名 [回车默认: {alias}]: ").strip()
        if custom:
            alias = custom

    password = args.password if args.password is not None else ""
    if args.password is None and getattr(sys.stdin, "isatty", lambda: False)():
        password = getpass.getpass(f"请输入 {spec.user}@{spec.host} 的密码（如已免密直接回车）: ")

    ssh_cfg_path = Path(args.ssh_config).expanduser() if args.ssh_config else (Path.home() / ".ssh" / "config")
    setup_script = build_remote_setup_script(pub_key, remote_proxy_port)

    print(f"\n[模式] {'持久隧道模式 (适配临时跳板 Token)' if resolved_mode == 'tunnel' else '直连模式 (固定写入 ~/.ssh/config，无需常驻窗口)'}")
    print(f"[别名] {alias} -> {spec.user}@{spec.host}:{spec.port}")

    if resolved_mode == "direct":
        direct_argv = [
            "ssh",
            "-T",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "ConnectTimeout=20",
        ]
        if not password:
            direct_argv += ["-i", str(key_path), "-o", "BatchMode=yes"]
        if spec.jump:
            direct_argv += ["-J", spec.jump]
        direct_argv += ["-p", str(spec.port), f"{spec.user}@{spec.host}"]

        print("[初始化] 正在连接远端写入免密公钥与反代下载加速配置...")
        boot = run_remote_bootstrap_over_ssh(direct_argv, setup_script, password)
        if boot.returncode != 0:
            print(f"[失败] 远端初始化失败 (rc={boot.returncode}):\n{boot.stderr.strip()}", file=sys.stderr)
            pause()
            return boot.returncode or 1
        print(f"[OK] {boot.stdout.strip()}")

        block = format_ssh_config_block(
            alias=alias,
            spec=spec,
            identity_file=key_path,
            mode="direct",
            local_port=args.local_port,
            local_proxy_port=local_proxy_port,
            remote_proxy_port=remote_proxy_port,
        )
        upsert_ssh_config(ssh_cfg_path, alias, block)
        print(f"[OK] 已更新本机配置: {ssh_cfg_path} (Host {alias})")

        ok = verify_alias(alias, check_proxy=not args.no_proxy, proxy_port=local_proxy_port, pub_key=pub_key, password=password)
        print("\n" + "=" * 70)
        print(f"  配置完成！现在直接打开 Antigravity / IDE 连接 `{alias}` 即可：")
        print("  - 免密直连（无需再输密码，也无需保持本窗口运行）")
        if not args.no_proxy:
            print("  - Antigravity 远端后端下载与 Agent 出网已自动走本机代理加速")
        print("=" * 70)
        pause()
        return 0 if ok else 1

    # Tunnel mode (consumes temporary jump token ONLY ONCE!)
    block = format_ssh_config_block(
        alias=alias,
        spec=spec,
        identity_file=key_path,
        mode="tunnel",
        local_port=args.local_port,
        local_proxy_port=local_proxy_port,
        remote_proxy_port=remote_proxy_port,
    )
    upsert_ssh_config(ssh_cfg_path, alias, block)
    print(f"[OK] 已更新本机配置: {ssh_cfg_path} (Host {alias} -> 127.0.0.1:{args.local_port})")

    if port_open("127.0.0.1", args.local_port):
        print(f"[提示] 本地隧道端口 127.0.0.1:{args.local_port} 已在线，直接通过现有隧道同步公钥与反代配置...")
        boot = run_remote_bootstrap_over_ssh(
            [
                "ssh",
                "-T",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-p",
                str(args.local_port),
                f"{spec.user}@127.0.0.1",
            ],
            setup_script,
            password,
        )
        if boot.returncode == 0:
            print(f"[OK] {boot.stdout.strip()}")
        verify_alias(alias, check_proxy=not args.no_proxy, proxy_port=local_proxy_port)
        pause()
        return 0

    tunnel_spec = SshSpec(
        user=spec.user,
        host=spec.host,
        port=spec.port,
        jump=spec.jump,
        identity="" if password else str(key_path),
    )
    argv = build_tunnel_argv(
        tunnel_spec,
        local_port=args.local_port,
        proxy_port=local_proxy_port or LOCAL_PROXY_PORT,
        remote_proxy_port=remote_proxy_port or REMOTE_PROXY_PORT,
    )
    if args.no_proxy:
        # Strip `-R ...` pair when --no-proxy is requested
        r_idx = argv.index("-R")
        del argv[r_idx : r_idx + 2]

    print(f"[隧道] 正在用临时命令建立持久主隧道 (仅消耗 1 次跳板连接)...")
    with AskPassContext(password) as env:
        proc = subprocess.Popen(argv, env=env)
        deadline = time.time() + 45
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                print(f"\n[失败] 持久隧道进程提前退出 (rc={proc.returncode})，请检查跳板命令是否过期或密码是否正确。", file=sys.stderr)
                pause()
                return proc.returncode or 1
            if port_open("127.0.0.1", args.local_port, timeout=0.3):
                ready = True
                break
            time.sleep(0.5)

    if not ready:
        proc.terminate()
        print("[失败] 等待本地隧道端口超时。", file=sys.stderr)
        pause()
        return 1

    print("[初始化] 隧道已打通！正在通过本地隧道向远端写入免密公钥与反代加速配置...")
    inner_argv = [
        "ssh",
        "-T",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-p",
        str(args.local_port),
        f"{spec.user}@127.0.0.1",
    ]
    if not password:
        inner_argv += ["-i", str(key_path), "-o", "BatchMode=yes"]
    boot = run_remote_bootstrap_over_ssh(inner_argv, setup_script, password)
    if boot.returncode != 0:
        print(f"[警告] 远端初始化脚本返回非零 (rc={boot.returncode}): {boot.stderr.strip()}", file=sys.stderr)
    else:
        print(f"[OK] {boot.stdout.strip()}")

    verify_alias(alias, check_proxy=not args.no_proxy, proxy_port=local_proxy_port)
    print("\n" + "=" * 70)
    print(f"  持久隧道在线！现在在 Antigravity / IDE 中直接连接 `{alias}` 即可。")
    print("  保持此窗口不关且不断网，即使平台跳板 Token 过期也能随时免密重连 + 高速下载后端！")
    print("  按 Ctrl+C 关闭隧道。")
    print("=" * 70 + "\n")

    try:
        while True:
            rc = proc.poll()
            if rc is not None:
                print(f"\n[已断开] {time.strftime('%H:%M:%S')} 隧道退出 (rc={rc})，重连请粘贴新临时命令再跑一次。")
                break
            time.sleep(5)
    except KeyboardInterrupt:
        print("\n[退出] 正在关闭持久隧道...")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
