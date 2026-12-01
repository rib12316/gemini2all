#!/usr/bin/env python3
"""Storage backends for Antigravity Session Sync (Google Drive Desktop mount & Google Drive REST API v3).

Pure Python standard library only — zero third-party pip dependencies.
"""
from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

DEFAULT_FOLDER_NAME = "AntigravitySessionSync"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
COMMON_PROXY_PORTS = (7897, 7890, 10809, 10808, 7891, 2080)


def detect_gdrive_desktop_dir(folder_name: str = DEFAULT_FOLDER_NAME) -> Path | None:
    """Auto-detect mounted Google Drive for Desktop directory on Windows / macOS / Linux."""
    env_dir = os.environ.get("AGY_SYNC_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()

    home = Path.home()
    candidates: list[Path] = []

    if os.name == "nt":
        for letter in "GHIJKLMNOPQRSTUVWXYZDEF":
            drive = Path(f"{letter}:/")
            if not drive.exists():
                continue
            for sub in ("我的云端硬盘", "My Drive"):
                cand = drive / sub
                if cand.is_dir():
                    candidates.append(cand / folder_name)
        candidates += [
            home / "Google Drive" / "My Drive" / folder_name,
            home / "Google Drive" / "我的云端硬盘" / folder_name,
            home / "GoogleDrive" / folder_name,
        ]
    elif os.uname().sysname == "Darwin":
        cloud_storage = home / "Library" / "CloudStorage"
        if cloud_storage.is_dir():
            for child in sorted(cloud_storage.glob("GoogleDrive-*")):
                for sub in ("My Drive", "我的云端硬盘"):
                    if (child / sub).is_dir():
                        candidates.append(child / sub / folder_name)
        candidates.append(home / "Google Drive" / "My Drive" / folder_name)
    else:
        candidates += [
            home / "GoogleDrive" / folder_name,
            home / "google-drive" / folder_name,
        ]

    for c in candidates:
        if c.parent.is_dir():
            return c
    return None


def _build_urllib_opener(proxy_url: str | None = None) -> urllib.request.OpenerDirector:
    if not proxy_url:
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            if os.environ.get(k):
                proxy_url = os.environ[k]
                break
    if not proxy_url:
        for port in COMMON_PROXY_PORTS:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                    proxy_url = f"http://127.0.0.1:{port}"
                    break
            except OSError:
                continue

    if proxy_url:
        handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        return urllib.request.build_opener(handler)
    return urllib.request.build_opener()


class StorageBackend:
    """Abstract key-value blob store with slash-delimited relative keys (e.g. 'manifest.json', 'antigravity/<id>.tar.gz')."""

    description: str = "abstract"

    def read_bytes(self, rel_key: str) -> bytes | None:
        raise NotImplementedError

    def write_bytes(self, rel_key: str, data: bytes) -> None:
        raise NotImplementedError

    def read_json(self, rel_key: str) -> dict | None:
        raw = self.read_bytes(rel_key)
        if raw is None:
            return None
        return json.loads(raw.decode("utf-8"))

    def write_json(self, rel_key: str, payload: dict) -> None:
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.write_bytes(rel_key, raw)


class LocalFolderBackend(StorageBackend):
    """Stores sync archives inside a local directory (such as Google Drive for Desktop mount)."""

    def __init__(self, root_dir: Path):
        self.root = root_dir.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.description = f"本地/挂载云盘目录 ({self.root})"

    def _resolve(self, rel_key: str) -> Path:
        parts = [p for p in rel_key.strip("/").split("/") if p and p not in (".", "..")]
        return self.root.joinpath(*parts)

    def read_bytes(self, rel_key: str) -> bytes | None:
        p = self._resolve(rel_key)
        if not p.is_file():
            return None
        return p.read_bytes()

    def write_bytes(self, rel_key: str, data: bytes) -> None:
        p = self._resolve(rel_key)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{secrets.token_hex(4)}.tmp")
        try:
            tmp.write_bytes(data)
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)


class GoogleDriveApiBackend(StorageBackend):
    """Direct Google Drive REST API v3 client using OAuth 2.0 Desktop Loopback + PKCE (zero third-party deps)."""

    TOKEN_URL = "https://oauth2.googleapis.com/token"
    AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
    FILES_URL = "https://www.googleapis.com/drive/v3/files"
    UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"

    def __init__(
        self,
        token_path: Path,
        client_secret_path: Path | None = None,
        root_folder_name: str = DEFAULT_FOLDER_NAME,
        proxy_url: str | None = None,
    ):
        self.token_path = token_path.expanduser().resolve()
        self.client_secret_path = client_secret_path.expanduser().resolve() if client_secret_path else None
        self.root_folder_name = root_folder_name
        self.opener = _build_urllib_opener(proxy_url)
        self._folder_cache: dict[str, str] = {}
        self._token_data: dict | None = None
        self.description = f"Google Drive Cloud API (云端目录: {root_folder_name})"

    def _load_client_credentials(self) -> tuple[str, str]:
        env_id = os.environ.get("GDRIVE_CLIENT_ID")
        env_sec = os.environ.get("GDRIVE_CLIENT_SECRET")
        if env_id and env_sec:
            return env_id, env_sec

        if self.token_path.is_file():
            saved = json.loads(self.token_path.read_text(encoding="utf-8"))
            if saved.get("client_id") and saved.get("client_secret"):
                return saved["client_id"], saved["client_secret"]

        candidates = []
        if self.client_secret_path:
            candidates.append(self.client_secret_path)
        candidates += [
            self.token_path.parent / "gdrive_client_secret.json",
            Path(__file__).resolve().parent / "client_secret.json",
        ]
        for c in candidates:
            if c.is_file():
                raw = json.loads(c.read_text(encoding="utf-8"))
                cfg = raw.get("installed") or raw.get("web") or raw
                cid = cfg.get("client_id")
                csec = cfg.get("client_secret", "")
                if cid:
                    return cid, csec

        raise RuntimeError(
            "未找到 Google Drive OAuth 客户端配置。\n"
            "  方式 1（最简单，免 API 配置）：安装『Google 云端硬盘桌面版』登录账号，脚本会自动识别挂载盘（如 G:\\我的云端硬盘）。\n"
            "  方式 2（纯脚本直连 API）：在 Google Cloud Console 创建一个 Desktop OAuth Client JSON，运行：\n"
            "         python sync.py auth --client-secret path/to/client_secret.json"
        )

    def authorize_interactive(self) -> dict:
        client_id, client_secret = self._load_client_credentials()
        verifier = secrets.token_urlsafe(48)
        import base64

        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        state_expected = secrets.token_urlsafe(16)
        captured: dict[str, str] = {}

        class CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                captured["code"] = (qs.get("code") or [""])[0]
                captured["state"] = (qs.get("state") or [""])[0]
                captured["error"] = (qs.get("error") or [""])[0]
                body = (
                    "<html><meta charset='utf-8'><body style='font-family:sans-serif;padding:2rem'>"
                    "<h2>Antigravity Session Sync 授权已完成！</h2><p>可以关闭此浏览器标签页返回终端。</p></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), CallbackHandler)
        port = server.server_port
        redirect_uri = f"http://127.0.0.1:{port}/callback"
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": DRIVE_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state_expected,
        }
        url = f"{self.AUTH_URL}?{urllib.parse.urlencode(params)}"
        print(f"\n请在浏览器中完成 Google 账号授权（如未自动弹出，请手动复制打开）：\n  {url}\n")
        try:
            webbrowser.open(url)
        except Exception:
            pass

        server.timeout = 180
        server.handle_request()
        server.server_close()

        if captured.get("error"):
            raise RuntimeError(f"Google OAuth 授权失败: {captured['error']}")
        if not captured.get("code") or captured.get("state") != state_expected:
            raise RuntimeError("未收到有效的 Google OAuth 授权回调（超时或 state 不匹配）")

        form = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "code": captured["code"],
                "code_verifier": verifier,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self.TOKEN_URL,
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with self.opener.open(req, timeout=30) as resp:
            tok = json.loads(resp.read().decode("utf-8"))

        saved = {
            "client_id": client_id,
            "client_secret": client_secret,
            "access_token": tok["access_token"],
            "refresh_token": tok.get("refresh_token", ""),
            "expires_at": time.time() + int(tok.get("expires_in", 3600)) - 60,
        }
        self._save_token(saved)
        self._token_data = saved
        return saved

    def _save_token(self, data: dict) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(self.token_path, 0o600)
            except OSError:
                pass

    def _access_token(self) -> str:
        if self._token_data is None:
            if not self.token_path.is_file():
                raise RuntimeError(
                    f"尚未完成 Google Drive API 登录授权（未找到 {self.token_path}）。\n"
                    "请先运行 `python sync.py auth --client-secret client_secret.json`，或安装 Google 云端硬盘桌面版自动使用挂载盘模式。"
                )
            self._token_data = json.loads(self.token_path.read_text(encoding="utf-8"))

        if time.time() >= float(self._token_data.get("expires_at", 0)):
            refresh_token = self._token_data.get("refresh_token")
            if not refresh_token:
                raise RuntimeError("Google OAuth access_token 已过期且缺少 refresh_token，请重新运行 `python sync.py auth`。")
            form = urllib.parse.urlencode(
                {
                    "client_id": self._token_data["client_id"],
                    "client_secret": self._token_data.get("client_secret", ""),
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                self.TOKEN_URL,
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with self.opener.open(req, timeout=30) as resp:
                tok = json.loads(resp.read().decode("utf-8"))
            self._token_data["access_token"] = tok["access_token"]
            self._token_data["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 60
            self._save_token(self._token_data)
        return self._token_data["access_token"]

    def _api_json(self, url: str, method: str = "GET", body: bytes | None = None, content_type: str = "application/json") -> dict:
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        if body is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with self.opener.open(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _find_child(self, parent_id: str, name: str, mime_type: str | None = None) -> str | None:
        safe_name = name.replace("\\", "\\\\").replace("'", "\\'")
        q = f"'{parent_id}' in parents and name = '{safe_name}' and trashed = false"
        if mime_type:
            q += f" and mimeType = '{mime_type}'"
        url = f"{self.FILES_URL}?{urllib.parse.urlencode({'q': q, 'fields': 'files(id,name)', 'pageSize': 5})}"
        res = self._api_json(url)
        files = res.get("files") or []
        return files[0]["id"] if files else None

    def _ensure_folder_chain(self, parts: list[str]) -> str:
        full_parts = [self.root_folder_name] + parts
        cur_parent = "root"
        prefix = ""
        folder_mime = "application/vnd.google-apps.folder"
        for seg in full_parts:
            prefix = f"{prefix}/{seg}"
            if prefix in self._folder_cache:
                cur_parent = self._folder_cache[prefix]
                continue
            found = self._find_child(cur_parent, seg, mime_type=folder_mime)
            if not found:
                meta = {"name": seg, "mimeType": folder_mime, "parents": [cur_parent]}
                created = self._api_json(
                    self.FILES_URL,
                    method="POST",
                    body=json.dumps(meta).encode("utf-8"),
                )
                found = created["id"]
            self._folder_cache[prefix] = found
            cur_parent = found
        return cur_parent

    def read_bytes(self, rel_key: str) -> bytes | None:
        parts = [p for p in rel_key.strip("/").split("/") if p]
        parent_id = self._ensure_folder_chain(parts[:-1])
        file_id = self._find_child(parent_id, parts[-1])
        if not file_id:
            return None
        url = f"{self.FILES_URL}/{file_id}?alt=media"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._access_token()}"})
        with self.opener.open(req, timeout=120) as resp:
            return resp.read()

    def write_bytes(self, rel_key: str, data: bytes) -> None:
        parts = [p for p in rel_key.strip("/").split("/") if p]
        parent_id = self._ensure_folder_chain(parts[:-1])
        fname = parts[-1]
        existing_id = self._find_child(parent_id, fname)

        boundary = "===============agy_sync_" + secrets.token_hex(12) + "=="
        meta = {"name": fname}
        if not existing_id:
            meta["parents"] = [parent_id]
        meta_bytes = json.dumps(meta).encode("utf-8")
        mime = "application/json" if fname.endswith(".json") else "application/gzip"

        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("utf-8")
            + meta_bytes
            + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode("utf-8")
            + data
            + f"\r\n--{boundary}--\r\n".encode("utf-8")
        )
        if existing_id:
            url = f"{self.UPLOAD_URL}/{existing_id}?uploadType=multipart"
            method = "PATCH"
        else:
            url = f"{self.UPLOAD_URL}?uploadType=multipart"
            method = "POST"
        self._api_json(url, method=method, body=body, content_type=f"multipart/related; boundary={boundary}")
