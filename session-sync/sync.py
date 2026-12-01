#!/usr/bin/env python3
"""Cross-device Antigravity Conversation & Artifact Sync via Google Drive.

Syncs both Antigravity 2.0 Desktop App (~/.gemini/antigravity) and Antigravity IDE
(~/.gemini/antigravity-ide) conversations, Markdown/media artifacts (brain/<id>/),
annotations (pinned/starred/title/tags), and project metadata incrementally across
computers signed into the same account.

Commands:
  python sync.py status              # Compare local vs Google Drive conversations
  python sync.py push                # Incrementally upload new/updated local conversations
  python sync.py pull                # Incrementally download & merge newer cloud conversations
  python sync.py sync                # Bidirectional merge (pull newer -> push newer)
  python sync.py auth --client-secret client_secret.json   # One-time OAuth for headless API mode
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse

from gdrive_client import (
    DEFAULT_FOLDER_NAME,
    GoogleDriveApiBackend,
    LocalFolderBackend,
    StorageBackend,
    detect_gdrive_desktop_dir,
)

SURFACES = ("antigravity", "antigravity-ide")
DEFAULT_TOKEN_PATH = Path.home() / ".gemini" / "session-sync-gdrive-token.json"

SUMMARY_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS `conversation_summaries` (
    `conversation_id` text,
    `title` text NOT NULL DEFAULT "",
    `preview` text NOT NULL DEFAULT "",
    `step_count` integer NOT NULL DEFAULT 0,
    `last_modified_time` datetime NOT NULL,
    `workspace_uris` text NOT NULL,
    `status` text NOT NULL DEFAULT "",
    `source` text NOT NULL DEFAULT "",
    `project_id` text NOT NULL DEFAULT "",
    `agent_name` text NOT NULL DEFAULT "",
    `parent_conversation_id` text NOT NULL DEFAULT "",
    `nesting_depth` integer NOT NULL DEFAULT 0,
    `battle_id` text NOT NULL DEFAULT "",
    `winning_conversation_id` text NOT NULL DEFAULT "",
    `not_fully_idle` numeric NOT NULL DEFAULT false,
    `killed` numeric NOT NULL DEFAULT false,
    `last_user_input_time` datetime NOT NULL,
    `last_user_input_step_index` integer NOT NULL DEFAULT -1,
    `app_data_dir` text NOT NULL DEFAULT "",
    `raw_summary` blob,
    `group_id` text NOT NULL DEFAULT "",
    PRIMARY KEY (`conversation_id`)
);
CREATE TABLE IF NOT EXISTS `conversation_parents` (
    `conversation_id` TEXT PRIMARY KEY,
    `parent_id` TEXT NOT NULL
) WITHOUT ROWID;
"""


def home_file_uri(home: Path | None = None) -> str:
    h = (home or Path.home()).resolve()
    posix = h.as_posix()
    if re.match(r"^[A-Za-z]:/", posix):
        drive = posix[0].lower()
        rest = urllib.parse.quote(posix[2:], safe="/")
        return f"file:///{drive}%3A{rest}"
    return "file://" + urllib.parse.quote(posix, safe="/")


import re


def remap_uri_text(text: str, old_home_uri: str | None, new_home_uri: str | None, extra_maps: list[tuple[str, str]]) -> str:
    out = text
    if old_home_uri and new_home_uri and old_home_uri != new_home_uri:
        out = out.replace(old_home_uri, new_home_uri)
        # Also handle unencoded colon variant (file:///c:/Users/... vs file:///c%3A/Users/...)
        old_plain = old_home_uri.replace("%3A", ":").replace("%3a", ":")
        new_plain = new_home_uri
        if old_plain != old_home_uri:
            out = out.replace(old_plain, new_plain)
    for src, dst in extra_maps:
        if src and dst:
            out = out.replace(src, dst)
    return out


def is_antigravity_running() -> bool:
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=8,
            )
            low = r.stdout.lower()
            return '"antigravity.exe"' in low or "language_server_windows" in low
        except Exception:
            return False
    else:
        try:
            r = subprocess.run(["ps", "-ef"], capture_output=True, text=True, errors="ignore", timeout=8)
            low = r.stdout.lower()
            return "language_server_" in low and "antigravity" in low
        except Exception:
            return False


def sqlite_hot_backup_bytes(src_db: Path) -> bytes:
    """Create an atomic, WAL-consistent single-file SQLite snapshot in a temp file and return bytes."""
    fd, tmp_name = tempfile.mkstemp(prefix="agy-conv-bak-", suffix=".db")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        src_conn = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=15)
        dst_conn = sqlite3.connect(str(tmp_path), timeout=15)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return tmp_path.read_bytes()
    finally:
        tmp_path.unlink(missing_ok=True)


def scan_local_surface(gemini_root: Path, surface: str) -> dict[str, dict]:
    """Scan local conversations for a surface ('antigravity' or 'antigravity-ide')."""
    s_root = gemini_root / surface
    if not s_root.is_dir():
        return {}

    summaries: dict[str, dict] = {}
    parents: dict[str, str] = {}
    sum_db = s_root / "conversation_summaries.db"
    if sum_db.is_file() and sum_db.stat().st_size > 0:
        conn = sqlite3.connect(f"file:{sum_db}?mode=ro", uri=True, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT * FROM conversation_summaries").fetchall()
            for r in rows:
                d = dict(r)
                if isinstance(d.get("raw_summary"), (bytes, bytearray)):
                    d["raw_summary_b64"] = base64.b64encode(bytes(d.pop("raw_summary"))).decode("ascii")
                else:
                    d.pop("raw_summary", None)
                summaries[d["conversation_id"]] = d
            try:
                p_rows = conn.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall()
                for pr in p_rows:
                    parents[pr["conversation_id"]] = pr["parent_id"]
            except sqlite3.OperationalError:
                pass
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()

    conv_dir = s_root / "conversations"
    found_ids: set[str] = set(summaries.keys())
    if conv_dir.is_dir():
        for f in conv_dir.iterdir():
            if f.is_file() and f.suffix in (".db", ".pb") and not f.name.startswith("."):
                found_ids.add(f.stem)

    result: dict[str, dict] = {}
    for cid in sorted(found_ids):
        db_file = conv_dir / f"{cid}.db"
        pb_file = conv_dir / f"{cid}.pb"
        if not db_file.is_file() and not pb_file.is_file():
            continue

        row = summaries.get(cid, {})
        step_count = int(row.get("step_count", 0) or 0)
        last_mod = str(row.get("last_modified_time") or "")
        if not last_mod:
            target_f = db_file if db_file.is_file() else pb_file
            last_mod = time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(target_f.stat().st_mtime))

        result[cid] = {
            "surface": surface,
            "conversation_id": cid,
            "title": row.get("title") or row.get("preview", "")[:60] or cid[:8],
            "step_count": step_count,
            "last_modified_time": last_mod,
            "project_id": row.get("project_id") or "",
            "parent_id": parents.get(cid, ""),
            "summary_row": row,
        }
    return result


def should_include_brain_file(rel_parts: tuple[str, ...], full_brain: bool) -> bool:
    if full_brain:
        return True
    if not rel_parts:
        return False
    # Skip bulky transient browser screenshot/HUD dumps & background task stdout logs by default
    if rel_parts[0] == "browser_sandbox":
        return False
    if len(rel_parts) >= 2 and rel_parts[0] == ".system_generated" and rel_parts[1] == "tasks":
        return False
    return True


def pack_conversation_bundle(
    gemini_root: Path,
    surface: str,
    cid: str,
    conv_info: dict,
    exporter_home: str,
    full_brain: bool = False,
) -> bytes:
    """Pack a single conversation (.db/.pb + brain/ + annotations/ + summary row + project json) into tar.gz bytes."""
    s_root = gemini_root / surface
    conv_dir = s_root / "conversations"
    brain_dir = s_root / "brain" / cid
    ann_file = s_root / "annotations" / f"{cid}.pbtxt"

    summary_row = dict(conv_info.get("summary_row") or {})
    if summary_row:
        # Normalize live run status so target machine never shows stuck RUNNING state
        if summary_row.get("status") == "CASCADE_RUN_STATUS_RUNNING":
            summary_row["status"] = "CASCADE_RUN_STATUS_IDLE"
        summary_row["not_fully_idle"] = 0
        summary_row["app_data_dir"] = surface

    project_data = None
    proj_id = conv_info.get("project_id")
    if proj_id:
        proj_file = gemini_root / "config" / "projects" / f"{proj_id}.json"
        if proj_file.is_file():
            try:
                project_data = json.loads(proj_file.read_text(encoding="utf-8"))
            except ValueError:
                project_data = None

    bundle_meta = {
        "schema_version": 1,
        "surface": surface,
        "conversation_id": cid,
        "title": conv_info["title"],
        "step_count": conv_info["step_count"],
        "last_modified_time": conv_info["last_modified_time"],
        "parent_id": conv_info.get("parent_id", ""),
        "exporter_host": socket.gethostname(),
        "exporter_home_uri": exporter_home,
        "summary_row": summary_row,
        "project": project_data,
    }

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        def _add_bytes(arcname: str, payload: bytes) -> None:
            ti = tarfile.TarInfo(name=arcname)
            ti.size = len(payload)
            ti.mtime = int(time.time())
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(payload))

        _add_bytes("meta.json", (json.dumps(bundle_meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

        db_file = conv_dir / f"{cid}.db"
        if db_file.is_file():
            _add_bytes(f"conversations/{cid}.db", sqlite_hot_backup_bytes(db_file))

        for extra_name in (f"{cid}.pb", f".{cid}.done"):
            ef = conv_dir / extra_name
            if ef.is_file():
                _add_bytes(f"conversations/{extra_name}", ef.read_bytes())

        if ann_file.is_file():
            _add_bytes(f"annotations/{cid}.pbtxt", ann_file.read_bytes())

        if brain_dir.is_dir():
            for bf in sorted(brain_dir.rglob("*")):
                if not bf.is_file():
                    continue
                rel = bf.relative_to(brain_dir)
                if not should_include_brain_file(rel.parts, full_brain=full_brain):
                    continue
                _add_bytes(f"brain/{rel.as_posix()}", bf.read_bytes())

    return buf.getvalue()


def is_remote_newer(remote_entry: dict, local_entry: dict | None) -> bool:
    if local_entry is None:
        return True
    r_steps = int(remote_entry.get("step_count", 0) or 0)
    l_steps = int(local_entry.get("step_count", 0) or 0)
    if r_steps != l_steps:
        return r_steps > l_steps
    return str(remote_entry.get("last_modified_time", "")) > str(local_entry.get("last_modified_time", ""))


def is_local_newer(local_entry: dict, remote_entry: dict | None) -> bool:
    if remote_entry is None:
        return True
    l_steps = int(local_entry.get("step_count", 0) or 0)
    r_steps = int(remote_entry.get("step_count", 0) or 0)
    if l_steps != r_steps:
        return l_steps > r_steps
    return str(local_entry.get("last_modified_time", "")) > str(remote_entry.get("last_modified_time", ""))


def unpack_and_merge_conversation(
    gemini_root: Path,
    bundle_bytes: bytes,
    local_home_uri: str,
    remap_paths: bool = True,
    extra_maps: list[tuple[str, str]] | None = None,
) -> dict:
    """Extract a conversation archive into gemini_root and upsert its summary row into SQLite."""
    extra_maps = extra_maps or []
    with tarfile.open(fileobj=io.BytesIO(bundle_bytes), mode="r:gz") as tf:
        meta_member = tf.extractfile("meta.json")
        if meta_member is None:
            raise ValueError("会话归档损坏：缺少 meta.json")
        meta = json.loads(meta_member.read().decode("utf-8"))

        surface = meta["surface"]
        cid = meta["conversation_id"]
        exporter_home = meta.get("exporter_home_uri") if remap_paths else None
        s_root = gemini_root / surface
        (s_root / "conversations").mkdir(parents=True, exist_ok=True)

        for member in tf.getmembers():
            if not member.isfile() or member.name == "meta.json":
                continue
            parts = [p for p in member.name.split("/") if p and p not in (".", "..")]
            if not parts:
                continue
            src_stream = tf.extractfile(member)
            if src_stream is None:
                continue
            data = src_stream.read()

            if parts[0] == "conversations" and len(parts) == 2:
                dest = s_root / "conversations" / parts[1]
                # Remove stale WAL/SHM before replacing SQLite conversation DB
                if dest.suffix == ".db":
                    for suf in ("-wal", "-shm"):
                        Path(str(dest) + suf).unlink(missing_ok=True)
            elif parts[0] == "annotations" and len(parts) == 2:
                dest = s_root / "annotations" / parts[1]
            elif parts[0] == "brain" and len(parts) >= 2:
                dest = (s_root / "brain" / cid).joinpath(*parts[1:])
            else:
                continue

            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)

    # Merge project definition if missing on target machine
    proj = meta.get("project")
    if isinstance(proj, dict) and proj.get("id"):
        proj_path = gemini_root / "config" / "projects" / f"{proj['id']}.json"
        if not proj_path.is_file():
            proj_path.parent.mkdir(parents=True, exist_ok=True)
            raw_proj = json.dumps(proj, ensure_ascii=False, indent=2)
            raw_proj = remap_uri_text(raw_proj, exporter_home, local_home_uri, extra_maps)
            proj_path.write_text(raw_proj + "\n", encoding="utf-8")

    # Upsert summary row into conversation_summaries.db
    row = dict(meta.get("summary_row") or {})
    if row:
        sum_db = s_root / "conversation_summaries.db"
        if sum_db.is_file():
            bak = s_root / "conversation_summaries.db.sync-bak"
            if not bak.is_file():
                shutil.copy2(sum_db, bak)

        conn = sqlite3.connect(str(sum_db), timeout=20)
        try:
            conn.executescript(SUMMARY_TABLE_DDL)
            cols_info = conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
            valid_cols = [c[1] for c in cols_info]

            if "raw_summary_b64" in row:
                row["raw_summary"] = base64.b64decode(row.pop("raw_summary_b64"))
            if "workspace_uris" in row and isinstance(row["workspace_uris"], str):
                row["workspace_uris"] = remap_uri_text(
                    row["workspace_uris"], exporter_home, local_home_uri, extra_maps
                )
            row["app_data_dir"] = surface
            if row.get("status") == "CASCADE_RUN_STATUS_RUNNING":
                row["status"] = "CASCADE_RUN_STATUS_IDLE"
            row["not_fully_idle"] = 0

            insert_cols = [c for c in valid_cols if c in row]
            placeholders = ", ".join("?" for _ in insert_cols)
            col_sql = ", ".join(f"`{c}`" for c in insert_cols)
            conn.execute(
                f"INSERT OR REPLACE INTO `conversation_summaries` ({col_sql}) VALUES ({placeholders})",
                [row[c] for c in insert_cols],
            )
            if meta.get("parent_id"):
                conn.execute(
                    "INSERT OR REPLACE INTO `conversation_parents` (`conversation_id`, `parent_id`) VALUES (?, ?)",
                    (cid, meta["parent_id"]),
                )
            conn.commit()
        finally:
            conn.close()

        # Invalidate cached protobuf summary snapshot so Antigravity reloads fresh DB rows
        pb_cache = s_root / "agyhub_summaries_proto.pb"
        pb_cache.unlink(missing_ok=True)

    return meta


def resolve_backend(args: argparse.Namespace) -> StorageBackend:
    if getattr(args, "dir", None):
        return LocalFolderBackend(Path(args.dir))

    backend_choice = getattr(args, "backend", "auto")
    folder_name = getattr(args, "cloud_folder", DEFAULT_FOLDER_NAME)
    token_path = Path(args.token_file).expanduser() if getattr(args, "token_file", None) else DEFAULT_TOKEN_PATH
    secret_path = Path(args.client_secret).expanduser() if getattr(args, "client_secret", None) else None

    if backend_choice in ("auto", "folder"):
        desktop_dir = detect_gdrive_desktop_dir(folder_name)
        if desktop_dir is not None:
            return LocalFolderBackend(desktop_dir)
        if backend_choice == "folder":
            raise RuntimeError(
                "未检测到本机挂载的 Google 云端硬盘目录（如 G:\\我的云端硬盘 或 G:\\My Drive）。\n"
                "请安装登录『Google 云端硬盘桌面版』，或通过 `--dir <目录>` 指定同步路径，或使用 `--backend api` 直连云端 API。"
            )

    return GoogleDriveApiBackend(
        token_path=token_path,
        client_secret_path=secret_path,
        root_folder_name=folder_name,
        proxy_url=getattr(args, "proxy", None),
    )


def load_manifest(backend: StorageBackend) -> dict:
    data = backend.read_json("manifest.json")
    if not isinstance(data, dict):
        return {"schema_version": 1, "updated_at": "", "conversations": {}}
    data.setdefault("conversations", {})
    return data


def selected_surfaces(surface_arg: str) -> tuple[str, ...]:
    if surface_arg == "all":
        return SURFACES
    return (surface_arg,)


def parse_extra_maps(items: list[str] | None) -> list[tuple[str, str]]:
    out = []
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"--map-path 格式应为 OLD=NEW，收到: {item}")
        k, v = item.split("=", 1)
        out.append((k, v))
    return out


def do_push(
    backend: StorageBackend,
    gemini_root: Path,
    surfaces: tuple[str, ...],
    full_brain: bool = False,
    dry_run: bool = False,
) -> dict:
    manifest = load_manifest(backend)
    remote_map: dict[str, dict] = manifest["conversations"]
    exp_home = home_file_uri()
    pushed = 0
    skipped = 0
    remote_ahead = 0

    for surf in surfaces:
        local_convs = scan_local_surface(gemini_root, surf)
        for cid, info in local_convs.items():
            m_key = f"{surf}/{cid}"
            rem = remote_map.get(m_key)
            if not is_local_newer(info, rem):
                if rem and is_remote_newer(rem, info):
                    remote_ahead += 1
                else:
                    skipped += 1
                continue

            title = info["title"]
            if dry_run:
                print(f"  [待上传] [{surf}] {cid[:8]} ({info['step_count']} steps) {title}")
                pushed += 1
                continue

            blob = pack_conversation_bundle(
                gemini_root=gemini_root,
                surface=surf,
                cid=cid,
                conv_info=info,
                exporter_home=exp_home,
                full_brain=full_brain,
            )
            rel_key = f"{surf}/{cid}.tar.gz"
            backend.write_bytes(rel_key, blob)
            remote_map[m_key] = {
                "surface": surf,
                "conversation_id": cid,
                "title": title,
                "step_count": info["step_count"],
                "last_modified_time": info["last_modified_time"],
                "size_bytes": len(blob),
                "sha256": hashlib.sha256(blob).hexdigest(),
                "updated_by_host": socket.gethostname(),
                "exporter_home_uri": exp_home,
            }
            pushed += 1
            print(f"  [已上传] [{surf}] {cid[:8]} ({info['step_count']} steps, {len(blob) // 1024} KB) {title}")

    if pushed and not dry_run:
        manifest["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        backend.write_json("manifest.json", manifest)

    return {"pushed": pushed, "skipped": skipped, "remote_ahead": remote_ahead}


def do_pull(
    backend: StorageBackend,
    gemini_root: Path,
    surfaces: tuple[str, ...],
    remap_paths: bool = True,
    extra_maps: list[tuple[str, str]] | None = None,
    force_while_running: bool = False,
    dry_run: bool = False,
) -> dict:
    manifest = load_manifest(backend)
    remote_map: dict[str, dict] = manifest["conversations"]
    local_by_surf = {s: scan_local_surface(gemini_root, s) for s in surfaces}

    to_pull: list[tuple[str, dict]] = []
    skipped = 0
    for m_key, rem in sorted(remote_map.items()):
        surf = rem.get("surface", "")
        cid = rem.get("conversation_id", "")
        if surf not in surfaces or not cid:
            continue
        loc = local_by_surf[surf].get(cid)
        if is_remote_newer(rem, loc):
            to_pull.append((m_key, rem))
        else:
            skipped += 1

    if to_pull and not dry_run and not force_while_running and is_antigravity_running():
        raise RuntimeError(
            "检测到 Antigravity 正在运行中！\n"
            "  为防止运行中的 Language Server 内存缓存覆盖刚拉取的会话索引，请先关闭 Antigravity 再执行 pull/sync\n"
            "  （如果确定只需强制写入磁盘，可附加 `--force` 参数）。"
        )

    loc_home = home_file_uri()
    pulled = 0
    for _, rem in to_pull:
        surf = rem["surface"]
        cid = rem["conversation_id"]
        title = rem.get("title", cid[:8])
        if dry_run:
            print(f"  [待拉取] [{surf}] {cid[:8]} ({rem.get('step_count', 0)} steps) {title}")
            pulled += 1
            continue

        blob = backend.read_bytes(f"{surf}/{cid}.tar.gz")
        if blob is None:
            print(f"  [警告] 云端缺少归档文件 {surf}/{cid}.tar.gz，已跳过", file=sys.stderr)
            continue
        expected_sha = rem.get("sha256")
        if expected_sha and hashlib.sha256(blob).hexdigest() != expected_sha:
            raise RuntimeError(f"云端会话归档校验失败 (SHA256 mismatch): {surf}/{cid}.tar.gz")

        unpack_and_merge_conversation(
            gemini_root=gemini_root,
            bundle_bytes=blob,
            local_home_uri=loc_home,
            remap_paths=remap_paths,
            extra_maps=extra_maps,
        )
        pulled += 1
        print(f"  [已拉取] [{surf}] {cid[:8]} ({rem.get('step_count', 0)} steps) {title}")

    return {"pulled": pulled, "skipped": skipped}


def cmd_status(args: argparse.Namespace) -> int:
    gemini_root = Path(args.gemini_root).expanduser().resolve()
    surfaces = selected_surfaces(args.surface)
    backend = resolve_backend(args)
    manifest = load_manifest(backend)
    remote_map = manifest["conversations"]

    print(f"=== Antigravity 跨设备会话状态 ===")
    print(f"存储后端 : {backend.description}")
    print(f"本机目录 : {gemini_root}")

    only_local = only_remote = local_newer = remote_newer = synced = 0
    for surf in surfaces:
        loc_map = scan_local_surface(gemini_root, surf)
        all_cids = sorted(
            set(loc_map.keys())
            | {v["conversation_id"] for v in remote_map.values() if v.get("surface") == surf}
        )
        print(f"\n[{surf}] 共发现 {len(all_cids)} 个会话:")
        for cid in all_cids:
            loc = loc_map.get(cid)
            rem = remote_map.get(f"{surf}/{cid}")
            if loc and not rem:
                only_local += 1
                state = "仅本机 (待 push)"
                steps = f"{loc['step_count']} steps"
                title = loc["title"]
            elif rem and not loc:
                only_remote += 1
                state = "仅云端 (待 pull)"
                steps = f"{rem.get('step_count', 0)} steps"
                title = rem.get("title", cid[:8])
            elif is_local_newer(loc, rem):
                local_newer += 1
                state = f"本机较新 ({loc['step_count']} vs {rem.get('step_count', 0)})"
                steps = f"{loc['step_count']} steps"
                title = loc["title"]
            elif is_remote_newer(rem, loc):
                remote_newer += 1
                state = f"云端较新 ({rem.get('step_count', 0)} vs {loc['step_count']})"
                steps = f"{rem.get('step_count', 0)} steps"
                title = rem.get("title", cid[:8])
            else:
                synced += 1
                state = "已同步"
                steps = f"{loc['step_count']} steps"
                title = loc["title"]
            print(f"  - {cid[:8]} | {state:<22} | {steps:<10} | {title[:45]}")

    print(
        f"\n汇总: 已同步={synced} | 待上传(push)={only_local + local_newer} "
        f"| 待拉取(pull)={only_remote + remote_newer}"
    )
    return 0


def cmd_auth(args: argparse.Namespace) -> int:
    token_path = Path(args.token_file).expanduser() if args.token_file else DEFAULT_TOKEN_PATH
    secret_path = Path(args.client_secret).expanduser() if args.client_secret else None
    api = GoogleDriveApiBackend(
        token_path=token_path,
        client_secret_path=secret_path,
        root_folder_name=args.cloud_folder,
        proxy_url=args.proxy,
    )
    api.authorize_interactive()
    print(f"[OK] Google Drive OAuth 授权成功！令牌已安全保存至: {token_path}")
    return 0


def cmd_push(args: argparse.Namespace) -> int:
    gemini_root = Path(args.gemini_root).expanduser().resolve()
    backend = resolve_backend(args)
    print(f"[Push] 目标后端: {backend.description}")
    stats = do_push(
        backend=backend,
        gemini_root=gemini_root,
        surfaces=selected_surfaces(args.surface),
        full_brain=args.full_brain,
        dry_run=args.dry_run,
    )
    print(
        f"[完成] 上传={stats['pushed']} | 已是最新跳过={stats['skipped']} "
        f"| 云端更新跳过={stats['remote_ahead']}"
    )
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    gemini_root = Path(args.gemini_root).expanduser().resolve()
    backend = resolve_backend(args)
    print(f"[Pull] 来源后端: {backend.description}")
    stats = do_pull(
        backend=backend,
        gemini_root=gemini_root,
        surfaces=selected_surfaces(args.surface),
        remap_paths=not args.no_remap_paths,
        extra_maps=parse_extra_maps(args.map_path),
        force_while_running=args.force,
        dry_run=args.dry_run,
    )
    print(f"[完成] 拉取合并={stats['pulled']} | 本机已是最新跳过={stats['skipped']}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    gemini_root = Path(args.gemini_root).expanduser().resolve()
    backend = resolve_backend(args)
    surfaces = selected_surfaces(args.surface)
    print(f"[Sync] 双向增量同步 <-> {backend.description}")

    pull_stats = do_pull(
        backend=backend,
        gemini_root=gemini_root,
        surfaces=surfaces,
        remap_paths=not args.no_remap_paths,
        extra_maps=parse_extra_maps(args.map_path),
        force_while_running=args.force,
        dry_run=args.dry_run,
    )
    push_stats = do_push(
        backend=backend,
        gemini_root=gemini_root,
        surfaces=surfaces,
        full_brain=args.full_brain,
        dry_run=args.dry_run,
    )
    print(
        f"[完成] 拉取={pull_stats['pulled']} | 上传={push_stats['pushed']} "
        f"| 无需变动={push_stats['skipped']}"
    )
    return 0


def add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--backend",
        choices=["auto", "folder", "api"],
        default="auto",
        help="同步后端：auto（默认，优先识别 Google 云端硬盘挂载盘，否则走 Google Drive API）、folder、api",
    )
    p.add_argument("--dir", help="直接指定本地同步文件夹路径（例如 G:\\我的云端硬盘\\AntigravitySessionSync）")
    p.add_argument("--cloud-folder", default=DEFAULT_FOLDER_NAME, help=f"Google Drive 中的同步目录名（默认 {DEFAULT_FOLDER_NAME}）")
    p.add_argument("--gemini-root", default=str(Path.home() / ".gemini"), help="本机 ~/.gemini 根目录")
    p.add_argument(
        "--surface",
        choices=["all", "antigravity", "antigravity-ide"],
        default="all",
        help="同步范围：all（默认，同时同步桌面端 2.0 与 IDE）、antigravity、antigravity-ide",
    )
    p.add_argument("--token-file", help=f"Google Drive API OAuth token 路径（默认 {DEFAULT_TOKEN_PATH}）")
    p.add_argument("--client-secret", help="Google Cloud Desktop OAuth client_secret.json 路径")
    p.add_argument("--proxy", help="HTTP 代理地址（默认自动检测本机 Clash Verge 7897 / Clash 7890 等）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sync.py",
        description="Antigravity 同账号跨设备会话与 Artifacts 增量同步工具（基于 Google Drive）",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_st = sub.add_parser("status", help="对比本机与 Google Drive 云端的会话状态")
    add_common_args(p_st)
    p_st.set_defaults(func=cmd_status)

    p_push = sub.add_parser("push", help="将本机新增或更新的会话增量上传到 Google Drive")
    add_common_args(p_push)
    p_push.add_argument("--full-brain", action="store_true", help="包含浏览器沙盒截图缓存等全部临时文件")
    p_push.add_argument("--dry-run", action="store_true", help="仅预览将上传的会话，不实际写入")
    p_push.set_defaults(func=cmd_push)

    p_pull = sub.add_parser("pull", help="从 Google Drive 增量拉取更新的会话并合并到本机")
    add_common_args(p_pull)
    p_pull.add_argument("--no-remap-paths", action="store_true", help="关闭跨电脑用户主目录 URI 自动映射")
    p_pull.add_argument("--map-path", action="append", help="自定义工作区路径替换 OLD=NEW（可重复）")
    p_pull.add_argument("--force", action="store_true", help="即使检测到 Antigravity 正在运行也强制写入")
    p_pull.add_argument("--dry-run", action="store_true", help="仅预览将拉取的会话，不实际修改本机")
    p_pull.set_defaults(func=cmd_pull)

    p_sync = sub.add_parser("sync", help="双向增量同步（先拉取云端更新，再上传本机新增/更新）")
    add_common_args(p_sync)
    p_sync.add_argument("--full-brain", action="store_true", help="包含浏览器沙盒截图缓存等全部临时文件")
    p_sync.add_argument("--no-remap-paths", action="store_true", help="关闭跨电脑用户主目录 URI 自动映射")
    p_sync.add_argument("--map-path", action="append", help="自定义工作区路径替换 OLD=NEW（可重复）")
    p_sync.add_argument("--force", action="store_true", help="即使检测到 Antigravity 正在运行也强制写入")
    p_sync.add_argument("--dry-run", action="store_true", help="仅预览同步操作")
    p_sync.set_defaults(func=cmd_sync)

    p_auth = sub.add_parser("auth", help="使用浏览器完成一次 Google Drive API OAuth 授权（无客户端电脑适用）")
    p_auth.add_argument("--client-secret", help="Google Cloud Desktop OAuth client_secret.json 路径")
    p_auth.add_argument("--token-file", help=f"Token 保存路径（默认 {DEFAULT_TOKEN_PATH}）")
    p_auth.add_argument("--cloud-folder", default=DEFAULT_FOLDER_NAME, help="云端同步目录名")
    p_auth.add_argument("--proxy", help="HTTP 代理地址（默认自动检测 7897/7890）")
    p_auth.set_defaults(func=cmd_auth)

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
        print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
