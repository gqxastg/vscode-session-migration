#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VS Code Agent Host 会话迁移工具（Windows）

用途
----
把 VS Code 中「Local Agent Host / Copilot CLI」类型的某个对话会话，
从旧工作区目录迁移到新工作区目录（例如工作区文件夹被重命名/移动之后）。

涉及的全部数据位置（均在当前用户目录下，不涉及网络）：
  1. %APPDATA%\\Code\\User\\globalStorage\\agent-host.db
       Agent Host 会话目录（sessions_v2 / session_state_values / session_folder_state / metadata）
  2. %APPDATA%\\Code\\User\\globalStorage\\state.vscdb
       localAgentHost.cachedSessions.v5（会话摘要缓存）
  3. %APPDATA%\\Code\\agentSessionData\\<会话ID>\\session.db
       会话内容（turns / assistant_response_parts / file_edits / session_metadata / catalog_sync_snapshot）
  4. %APPDATA%\\Code\\agentSessionData\\default-<base64>\\session.db
       会话 -> Copilot SDK 会话ID（sdkSessionId）的映射（不含路径，不需要修改）
  5. %APPDATA%\\Code\\User\\workspaceStorage\\<目标工作区哈希>\\state.vscdb
       chat.ChatSessionStore.index / agentSessions.model.cache（把会话登记到目标工作区）
  6. %APPDATA%\\Code\\User\\workspaceStorage\\<无 workspace.json 的目录>\\state.vscdb
       空窗口的 agentSessions.model.cache 缓存
  7. %USERPROFILE%\\.copilot\\session-state\\<sdkSessionId>\\workspace.yaml 与 events.jsonl
       Copilot SDK/CLI 的会话状态与完整事件流（包含用户输入）
  8. %USERPROFILE%\\.copilot\\session-store.db
       Copilot CLI 会话库（sessions / turns / session_files / search_index）

安全设计
--------
* 默认是「预演」(plan)，只读取和打印将要做的修改，不写任何文件。
* --apply 时：
    - 先检查 VS Code / copilot-runtime 是否仍在运行，运行中则拒绝执行（可用 --force 跳过检查，不推荐）。
    - 逐文件完整备份（含 -wal/-shm 等附属文件）到 backups/<时间戳>_<会话>/，并写 manifest.json。
    - 所有修改都在事务内完成，并在结束时做一致性校验（失败会明确报错，可用 --restore 回滚）。
* --verify 只读校验迁移后的状态。
* --restore <备份目录> 按 manifest 还原所有被修改的文件。
* 只在「会话自身的数据」中把旧路径替换为新路径，不修改旧工作区的 workspaceStorage 存档。

用法示例
--------
  # 查看旧工作区里有哪些会话（只读）
  python migrate_vscode_session.py --list-sessions ^
      --from "C:\\Users\\Administrator\\.vscode\\extensions\\local.disk-sync-status-1.0.0" ^
      --to   "C:\\Users\\Administrator\\.vscode\\extensions\\gqxastg.disk-sync-status-1.0.0"

  # 预演（不修改任何文件）
  python migrate_vscode_session.py ^
      --from "C:\\Users\\Administrator\\.vscode\\extensions\\local.disk-sync-status-1.0.0" ^
      --to   "C:\\Users\\Administrator\\.vscode\\extensions\\gqxastg.disk-sync-status-1.0.0" ^
      --session 3dd84383-ea47-45ed-b5dd-257b48f6881e

  # 关闭 VS Code 后，在外部 PowerShell / cmd 中执行迁移
  python migrate_vscode_session.py ... --apply

  # 校验
  python migrate_vscode_session.py ... --verify

  # 回滚（如需要）
  python migrate_vscode_session.py --restore "C:\\...\\vscode-session-migration\\backups\\<时间戳>_<会话>"

说明
----
* --session 既可以传 VS Code 会话 ID（如 3dd84383-...），也可以传 Copilot SDK 会话 ID（如 0a3cb716-...），
  脚本会自动互相解析；加 --all-sessions 则自动发现旧工作区下的全部会话。
* 修改后的历史文本（events.jsonl、turns、助手回复 parts 等）中的旧目录名会替换为新目录名，
  这样恢复对话后文件链接/工具记录指向真实存在的新路径。
* 不修改 file_edits 中的 before_content / after_content（被编辑文件的原始快照内容保持原样）。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

SCRIPT_VERSION = "1.0"

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
PROVIDER_URI_PREFIX = "copilotcli:/"
CHAT_SESSION_PREFIX = "agent-host-copilotcli:/"
CACHED_SESSIONS_KEY = "localAgentHost.cachedSessions.v5"
CHAT_INDEX_KEY = "chat.ChatSessionStore.index"
MODEL_CACHE_KEY = "agentSessions.model.cache"

try:  # 避免控制台代码页导致的输出问题
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_str(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def win_norm(path_str: str) -> str:
    p = os.path.expanduser(os.path.expandvars(path_str.strip().strip('"')))
    p = os.path.normpath(os.path.abspath(p))
    if len(p) > 3:
        p = p.rstrip("\\/")
    return p


def parse_folder_arg(value: str) -> str:
    s = value.strip().strip('"')
    if s.lower().startswith("file:///"):
        raw = urllib.parse.unquote(s[len("file:///"):])
        if re.match(r"^[A-Za-z]:/", raw):
            raw = raw[0] + ":" + raw[2:].replace("/", "\\")
        return win_norm(raw)
    return win_norm(s)


def folder_to_uri(folder: str, lower_path: bool = False) -> str:
    """把 Windows 文件夹路径转成 VS Code 风格的 file URI（如 file:///c%3A/Users/...）。"""
    p = Path(win_norm(folder))
    drive = p.drive  # 例如 "C:"
    rest = p.as_posix()[len(drive):]  # 例如 "/Users/..."
    if lower_path:
        rest = rest.lower()
    return f"file:///{drive[0].lower()}%3A" + urllib.parse.quote(rest, safe="/")


def comparison_key_of_uri(uri: str) -> str:
    """VS Code URI 比较键：file URI 的 path 部分小写（Windows 大小写不敏感），编码保持 %3A 大写。"""
    if uri.lower().startswith("file:///"):
        rest = urllib.parse.unquote(uri[len("file:///"):])
        return "file:///" + urllib.parse.quote(rest.lower(), safe="/")
    return uri.lower()


def scope_id_for_uris(uris) -> str:
    """复现 VS Code hct()/Cn() 的 workingDirectoryScopeIds 哈希：sha1(JSON.stringify(sorted(keys)))。"""
    keys = sorted({comparison_key_of_uri(u) for u in uris if isinstance(u, str)})
    payload = json.dumps(keys, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def fs_path_lower_drive(folder: str) -> str:
    p = win_norm(folder)
    return p[0].lower() + p[1:] if p else p


def b64_session_uri(session_id: str) -> str:
    """copilotcli:/<id> 的 base64（agentSessionData 中 default-* 目录名使用它）。"""
    return base64.b64encode((PROVIDER_URI_PREFIX + session_id).encode("utf-8")).decode("ascii")


def ro_connect(path: Path) -> sqlite3.Connection:
    uri = "file:" + Path(path).as_posix() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def finish_db(con: sqlite3.Connection):
    """提交事务并尽量把 WAL 合并回主库（失败不影响已提交的数据）。"""
    try:
        con.commit()
    except Exception:
        pass
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def describe_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


class Reporter:
    def __init__(self, verbose: bool = False):
        self.verbose = verbose
        self.notes: list[str] = []

    def note(self, msg: str):
        self.notes.append(msg)
        print("  " + msg)

    def detail(self, msg: str):
        if self.verbose:
            print("    " + msg)


# ---------------------------------------------------------------------------
# 路径替换器
# ---------------------------------------------------------------------------

class PathMapper:
    """把旧工作区路径替换为新工作区路径。

    当只是同一父目录下的文件夹改名（本工具最常见场景，例如
    ...\\extensions\\local.disk-sync-status-1.0.0 -> ...\\extensions\\gqxastg.disk-sync-status-1.0.0）时，
    直接替换文件夹名即可自动覆盖：
      原生反斜杠路径、JSON 双重转义路径、正斜杠路径、file:/// 百分号编码 URI、大小写差异路径。
    其它情况（父目录也变化）则枚举常见路径写法分别替换。
    """

    def __init__(self, old_folder: str, new_folder: str):
        self.old_folder = win_norm(old_folder)
        self.new_folder = win_norm(new_folder)
        if self.old_folder.lower() == self.new_folder.lower():
            raise ValueError("源工作区与目标工作区是同一个路径")
        self.old_name = os.path.basename(self.old_folder)
        self.new_name = os.path.basename(self.new_folder)
        same_parent = os.path.dirname(self.old_folder).lower() == os.path.dirname(self.new_folder).lower()
        self.rename_mode = same_parent and self.old_name.lower() != self.new_name.lower()

        pairs: list[tuple[str, str]] = []
        if self.rename_mode:
            pairs.append((self.old_name, self.new_name))
            if self.old_name.lower() != self.old_name or self.new_name.lower() != self.new_name:
                pairs.append((self.old_name.lower(), self.new_name.lower()))
        else:
            def esc(x: str) -> str:
                return x.replace("\\", "\\\\")

            def lowdrive(x: str) -> str:
                return (x[0].lower() + x[1:]) if x else x

            candidates = [
                (esc(self.old_folder), esc(self.new_folder)),
                (esc(lowdrive(self.old_folder)), esc(lowdrive(self.new_folder))),
                (self.old_folder, self.new_folder),
                (lowdrive(self.old_folder), lowdrive(self.new_folder)),
                (self.old_folder.replace("\\", "/"), self.new_folder.replace("\\", "/")),
                (lowdrive(self.old_folder).replace("\\", "/"), lowdrive(self.new_folder).replace("\\", "/")),
                (folder_to_uri(self.old_folder), folder_to_uri(self.new_folder)),
                (folder_to_uri(self.old_folder, lower_path=True), folder_to_uri(self.new_folder, lower_path=True)),
            ]
            pairs.extend(candidates)

        seen: set[str] = set()
        uniq: list[tuple[str, str]] = []
        for old, new in pairs:
            if old and old not in seen and old != new:
                seen.add(old)
                uniq.append((old, new))
        uniq.sort(key=lambda item: len(item[0]), reverse=True)
        self._pairs = uniq

    def replace(self, text: str) -> str:
        if not text:
            return text
        for old, new in self._pairs:
            if old in text:
                text = text.replace(old, new)
        return text

    def count(self, text: str) -> int:
        if not text:
            return 0
        return sum(text.count(old) for old, _ in self._pairs)

    def matches_old_folder(self, value: str) -> bool:
        """判断一个路径/URI 字符串是否指向旧工作区。"""
        if not value:
            return False
        low = value.lower()
        if self.old_folder.lower() in low:
            return True
        if folder_to_uri(self.old_folder).lower() in low:
            return True
        if folder_to_uri(self.old_folder, lower_path=True).lower() in low:
            return True
        return False


def replace_in_obj(obj, fn):
    """递归替换对象中所有字符串（包括 dict 的键）。"""
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [replace_in_obj(x, fn) for x in obj]
    if isinstance(obj, dict):
        return {(fn(k) if isinstance(k, str) else k): replace_in_obj(v, fn) for k, v in obj.items()}
    return obj


# ---------------------------------------------------------------------------
# 运行环境
# ---------------------------------------------------------------------------

class Env:
    def __init__(self, code_user_dir: Path | None, agent_session_data_dir: Path | None,
                 copilot_home: Path | None, backup_root: Path | None, script_dir: Path):
        if code_user_dir is None:
            appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
            code_user_dir = Path(appdata) / "Code" / "User"
            self.code_user_dir_source = "default(%APPDATA%\\Code\\User)"
        else:
            self.code_user_dir_source = "argument"
        self.code_user_dir = Path(code_user_dir)
        self.global_storage = self.code_user_dir / "globalStorage"
        self.workspace_storage = self.code_user_dir / "workspaceStorage"
        self.agent_session_data_dir = Path(agent_session_data_dir) if agent_session_data_dir else (
            self.code_user_dir.parent / "agentSessionData")
        self.agent_host_db = self.global_storage / "agent-host.db"
        self.global_state_db = self.global_storage / "state.vscdb"
        if copilot_home is None:
            copilot_home = Path(os.environ.get("COPILOT_HOME") or (Path.home() / ".copilot"))
        self.copilot_home = Path(copilot_home)
        self.copilot_session_store = self.copilot_home / "session-store.db"
        self.copilot_session_state = self.copilot_home / "session-state"
        self.backup_root = Path(backup_root) if backup_root else (script_dir / "backups")


# ---------------------------------------------------------------------------
# VS Code 进程检测
# ---------------------------------------------------------------------------

def running_vscode_processes() -> list[str]:
    """返回仍在运行的 VS Code / Copilot 运行时进程名（仅 Windows 实现）。"""
    if os.name != "nt":
        return []
    found: list[str] = []
    try:
        out = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=20,
            encoding="mbcs", errors="replace",
        ).stdout
    except Exception:
        return found
    watch = {"code.exe", "copilot-runtime.exe", "code - insiders.exe"}
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        name = line.split('","', 1)[0].strip('"').lower()
        if name in watch and name not in found:
            found.append(name)
    return found


def ensure_vscode_closed(force: bool):
    procs = running_vscode_processes()
    if not procs or force:
        if procs and force:
            print(f"[警告] 检测到进程仍在运行（{', '.join(procs)}），因 --force 继续执行；结果可能被运行中的进程覆盖。")
        return
    raise SystemExit(
        "检测到以下进程仍在运行：" + ", ".join(procs) + "\n"
        "请完全关闭 VS Code（包括所有窗口与托盘中的后台进程）后，在外部 PowerShell/cmd 中重新运行本脚本。\n"
        "（如果确认要在运行中强制执行，可加 --force，但不推荐。）"
    )


# ---------------------------------------------------------------------------
# 会话发现 / 解析
# ---------------------------------------------------------------------------

def read_session_db_metadata(db_path: Path) -> dict[str, str]:
    if not db_path.exists():
        return {}
    con = ro_connect(db_path)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "session_metadata" not in tables:
            return {}
        cols = [r[1] for r in con.execute("PRAGMA table_info(session_metadata)")]
        if "turn_id" in cols:
            rows = con.execute("SELECT key, value FROM session_metadata WHERE turn_id IS NULL").fetchall()
        else:
            rows = con.execute("SELECT key, value FROM session_metadata").fetchall()
        return {k: v for k, v in rows if isinstance(k, str)}
    finally:
        con.close()


def read_agent_host_sessions_v2(env: Env) -> list[dict]:
    if not env.agent_host_db.exists():
        return []
    con = ro_connect(env.agent_host_db)
    try:
        rows = con.execute("SELECT session_uri, start_time, modified_time, session_generation, source_revision, "
                           "payload_version, payload_hash, payload FROM sessions_v2").fetchall()
    finally:
        con.close()
    result = []
    for row in rows:
        try:
            payload = json.loads(row[7]) if row[7] else {}
        except Exception:
            payload = {}
        result.append({
            "session_uri": row[0], "start_time": row[1], "modified_time": row[2],
            "session_generation": row[3], "source_revision": row[4], "payload_version": row[5],
            "payload_hash": row[6], "payload": payload,
        })
    return result


def read_chats_v2(env: Env) -> list[dict]:
    if not env.agent_host_db.exists():
        return []
    con = ro_connect(env.agent_host_db)
    try:
        rows = con.execute("SELECT chat_uri, owner_session_uri, provider_data FROM chats_v2").fetchall()
    finally:
        con.close()
    out = []
    for chat_uri, owner, provider_data in rows:
        sdk = None
        if provider_data:
            try:
                sdk = json.loads(provider_data).get("sdkSessionId")
            except Exception:
                sdk = None
        out.append({"chat_uri": chat_uri, "owner_session_uri": owner, "sdk_session_id": sdk})
    return out


def resolve_sdk_session_id(env: Env, session_id: str) -> str | None:
    # 1) agent-host.db chats_v2.provider_data
    for chat in read_chats_v2(env):
        if chat["owner_session_uri"] == PROVIDER_URI_PREFIX + session_id and chat["sdk_session_id"]:
            return chat["sdk_session_id"]
    # 2) agentSessionData/<session>/session.db -> defaultChatProviderData
    meta = read_session_db_metadata(env.agent_session_data_dir / session_id / "session.db")
    raw = meta.get("defaultChatProviderData")
    if raw:
        try:
            sdk = json.loads(raw).get("sdkSessionId")
            if sdk:
                return sdk
        except Exception:
            pass
    # 3) agentSessionData/default-<base64>/session.db -> agentHost.chatProviderData
    default_dir = env.agent_session_data_dir / ("default-" + b64_session_uri(session_id))
    meta2 = read_session_db_metadata(default_dir / "session.db")
    raw2 = meta2.get("agentHost.chatProviderData")
    if raw2:
        try:
            sdk = json.loads(raw2).get("sdkSessionId")
            if sdk:
                return sdk
        except Exception:
            pass
    # 4) session-state 目录：workspace.yaml 中 cwd 命中？无法在无路径信息时直接判断，跳过。
    return None


def resolve_vscode_session_from_sdk(env: Env, sdk_id: str) -> str | None:
    # chats_v2
    for chat in read_chats_v2(env):
        if chat["sdk_session_id"] == sdk_id and chat["owner_session_uri"].startswith(PROVIDER_URI_PREFIX):
            return chat["owner_session_uri"][len(PROVIDER_URI_PREFIX):]
    # agentSessionData/*/session.db
    if env.agent_session_data_dir.is_dir():
        for child in env.agent_session_data_dir.iterdir():
            if not child.is_dir() or not UUID_RE.match(child.name):
                continue
            meta = read_session_db_metadata(child / "session.db")
            raw = meta.get("defaultChatProviderData")
            if raw:
                try:
                    if json.loads(raw).get("sdkSessionId") == sdk_id:
                        return child.name
                except Exception:
                    pass
            # default-<base64> 目录
            default_dir = env.agent_session_data_dir / ("default-" + b64_session_uri(child.name))
            meta2 = read_session_db_metadata(default_dir / "session.db")
            raw2 = meta2.get("agentHost.chatProviderData")
            if raw2:
                try:
                    if json.loads(raw2).get("sdkSessionId") == sdk_id:
                        return child.name
                except Exception:
                    pass
    return None


def discover_sessions(env: Env, mapper: PathMapper) -> dict[str, dict]:
    """发现与旧工作区相关的会话。返回 {session_id: {session_id, sdk_session_id, sources, title}}。"""
    found: dict[str, dict] = {}

    def add(sid: str | None, sdk: str | None, source: str, title: str | None = None):
        if not sid:
            return
        item = found.setdefault(sid, {"session_id": sid, "sdk_session_id": None, "sources": set(), "title": title})
        item["sources"].add(source)
        if sdk and not item["sdk_session_id"]:
            item["sdk_session_id"] = sdk
        if title and not item["title"]:
            item["title"] = title

    # 1) agentSessionData/<uuid>/session.db
    if env.agent_session_data_dir.is_dir():
        for child in sorted(env.agent_session_data_dir.iterdir()):
            if not child.is_dir() or not UUID_RE.match(child.name):
                continue
            meta = read_session_db_metadata(child / "session.db")
            candidates = [meta.get("copilot.project.uri"), meta.get("copilot.workingDirectory")]
            raw_dirs = meta.get("copilot.workingDirectories")
            if raw_dirs:
                try:
                    candidates.extend(json.loads(raw_dirs) or [])
                except Exception:
                    pass
            if any(mapper.matches_old_folder(c) for c in candidates if c):
                add(child.name, resolve_sdk_session_id(env, child.name), "agentSessionData",
                    meta.get("customTitle"))

    # 2) agent-host.db sessions_v2
    for row in read_agent_host_sessions_v2(env):
        puri = row["session_uri"] or ""
        if not puri.startswith(PROVIDER_URI_PREFIX):
            continue
        sid = puri[len(PROVIDER_URI_PREFIX):]
        data = row.get("payload", {}).get("data", {})
        project = data.get("project") or {}
        wds = data.get("workingDirectories") or []
        candidates = [project.get("uri")] + list(wds)
        gh = (data.get("_meta") or {}).get("githubData") or {}
        candidates += list(gh.keys())
        if any(mapper.matches_old_folder(c) for c in candidates if isinstance(c, str)):
            add(sid, resolve_sdk_session_id(env, sid), "agent-host.db", data.get("summary"))

    # 3) Copilot CLI session-store.db
    if env.copilot_session_store.exists():
        con = ro_connect(env.copilot_session_store)
        try:
            rows = con.execute("SELECT id, cwd, summary FROM sessions").fetchall()
        except Exception:
            rows = []
        finally:
            con.close()
        for sdk, cwd, summary in rows:
            if cwd and mapper.matches_old_folder(cwd):
                vs = resolve_vscode_session_from_sdk(env, sdk)
                if vs:
                    add(vs, sdk, "session-store.db", summary)
                else:
                    add("sdk:" + sdk, sdk, "session-store.db", summary)

    # 4) session-state/<sdk>/workspace.yaml
    if env.copilot_session_state.is_dir():
        for child in env.copilot_session_state.iterdir():
            if not child.is_dir() or not UUID_RE.match(child.name):
                continue
            yml = child / "workspace.yaml"
            if not yml.exists():
                continue
            try:
                text = yml.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            if mapper.matches_old_folder(text):
                vs = resolve_vscode_session_from_sdk(env, child.name)
                if vs:
                    add(vs, child.name, "session-state", None)
                elif ("sdk:" + child.name) in found:
                    found["sdk:" + child.name]["sdk_session_id"] = child.name

    return found


# ---------------------------------------------------------------------------
# 状态数据库（state.vscdb）读写
# ---------------------------------------------------------------------------

def vscdb_read_value(con: sqlite3.Connection, key: str) -> str | None:
    row = con.execute("SELECT value FROM ItemTable WHERE key=?", (key,)).fetchone()
    if not row:
        return None
    val = row[0]
    if isinstance(val, (bytes, bytearray)):
        return val.decode("utf-8", "replace")
    return val


def vscdb_write_value(con: sqlite3.Connection, key: str, value: str):
    con.execute("UPDATE ItemTable SET value=? WHERE key=?", (value, key))


def find_workspace_storage_by_folder(env: Env, folder: str) -> Path | None:
    """按 workspace.json 中的 folder URI 查找 workspaceStorage 目录（只取一个，优先最新修改的）。"""
    target_uri = folder_to_uri(folder).lower()
    target_uri2 = folder_to_uri(folder, lower_path=True).lower()
    if not env.workspace_storage.is_dir():
        return None
    matches: list[tuple[float, Path]] = []
    for child in env.workspace_storage.iterdir():
        if not child.is_dir():
            continue
        wj = child / "workspace.json"
        if not wj.exists():
            continue
        try:
            data = json.loads(wj.read_text(encoding="utf-8"))
        except Exception:
            continue
        uri = (data.get("folder") or data.get("workspace") or "").lower()
        if uri and (uri == target_uri or uri == target_uri2):
            try:
                mtime = (child / "state.vscdb").stat().st_mtime if (child / "state.vscdb").exists() else wj.stat().st_mtime
            except Exception:
                mtime = 0
            matches.append((mtime, child))
    if not matches:
        return None
    matches.sort(key=lambda x: x[0], reverse=True)
    return matches[0][1]


def read_old_chat_index_entry(env: Env, old_folder: str, session_id: str) -> dict | None:
    """从旧工作区（只读）的 chat.ChatSessionStore.index 中读取该会话的条目。"""
    target_uri = folder_to_uri(old_folder).lower()
    target_uri2 = folder_to_uri(old_folder, lower_path=True).lower()
    if not env.workspace_storage.is_dir():
        return None
    candidates: list[tuple[float, Path]] = []
    for child in env.workspace_storage.iterdir():
        if not child.is_dir():
            continue
        wj = child / "workspace.json"
        if not wj.exists():
            continue
        try:
            data = json.loads(wj.read_text(encoding="utf-8"))
        except Exception:
            continue
        uri = (data.get("folder") or data.get("workspace") or "").lower()
        if uri in (target_uri, target_uri2):
            try:
                mtime = (child / "state.vscdb").stat().st_mtime
            except Exception:
                mtime = 0
            candidates.append((mtime, child))
    key = CHAT_SESSION_PREFIX + session_id
    best: tuple[int, float, dict] | None = None
    for mtime, child in sorted(candidates, key=lambda x: x[0], reverse=True):
        db = child / "state.vscdb"
        if not db.exists():
            continue
        con = ro_connect(db)
        try:
            raw = vscdb_read_value(con, CHAT_INDEX_KEY)
        finally:
            con.close()
        if not raw:
            continue
        try:
            idx = json.loads(raw)
        except Exception:
            continue
        entry = (idx.get("entries") or {}).get(key)
        if isinstance(entry, dict):
            last = int(entry.get("lastMessageDate") or 0)
            score = (last, mtime)
            if best is None or score > (best[0], best[1]):
                best = (last, mtime, entry)
    return best[2] if best else None


def read_old_model_cache_entry(env: Env, old_folder: str, session_id: str) -> dict | None:
    """从旧工作区的 agentSessions.model.cache 中读取该会话条目。"""
    target_uri = folder_to_uri(old_folder).lower()
    target_uri2 = folder_to_uri(old_folder, lower_path=True).lower()
    key = CHAT_SESSION_PREFIX + session_id
    if not env.workspace_storage.is_dir():
        return None
    candidates: list[tuple[float, Path]] = []
    for child in env.workspace_storage.iterdir():
        if not child.is_dir():
            continue
        wj = child / "workspace.json"
        if not wj.exists():
            continue
        try:
            data = json.loads(wj.read_text(encoding="utf-8"))
        except Exception:
            continue
        uri = (data.get("folder") or data.get("workspace") or "").lower()
        if uri in (target_uri, target_uri2):
            try:
                mtime = (child / "state.vscdb").stat().st_mtime
            except Exception:
                mtime = 0
            candidates.append((mtime, child))
    for mtime, child in sorted(candidates, key=lambda x: x[0], reverse=True):
        db = child / "state.vscdb"
        if not db.exists():
            continue
        con = ro_connect(db)
        try:
            raw = vscdb_read_value(con, MODEL_CACHE_KEY)
        finally:
            con.close()
        if not raw:
            continue
        try:
            arr = json.loads(raw)
        except Exception:
            continue
        for item in arr:
            if isinstance(item, dict) and item.get("resource") == key:
                return item
    return None


# ---------------------------------------------------------------------------
# 备份 / 还原
# ---------------------------------------------------------------------------

class BackupManager:
    def __init__(self, root: Path, old_folder: str, new_folder: str, sessions: list[dict]):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        suffix = "_".join(s["session_id"][:8] for s in sessions) or "session"
        self.dir = root / f"{stamp}_{suffix}"
        if self.dir.exists():
            self.dir = root / f"{stamp}_{suffix}_{int(time.time() % 3600)}"
        self.dir.mkdir(parents=True, exist_ok=False)
        self._counter = 0
        self.records: list[dict] = []
        self.meta = {
            "source_workspace": old_folder,
            "target_workspace": new_folder,
            "sessions": sessions,
        }
        self._flush()

    def _flush(self):
        manifest = {
            "tool": "migrate_vscode_session.py",
            "version": SCRIPT_VERSION,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            **self.meta,
            "files": self.records,
        }
        tmp = self.dir / "manifest.json.tmp"
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.dir / "manifest.json")

    def backup(self, path: Path):
        path = Path(path)
        if not path.exists():
            return
        original = str(path)
        if any(r["original"].lower() == original.lower() for r in self.records):
            return
        for suffix in ("", "-wal", "-shm", "-journal"):
            f = Path(str(path) + suffix)
            if not f.exists():
                continue
            self._counter += 1
            dest = self.dir / f"{self._counter:04d}_{f.name}"
            shutil.copy2(f, dest)
            self.records.append({
                "original": str(f),
                "backup": dest.name,
                "size": f.stat().st_size,
                "sha256": sha256_file(f),
            })
        self._flush()

    def mark_after(self, changes: list[dict]):
        """把每处修改后的 sha256/说明补充进 manifest（按原始文件路径聚合）。"""
        by_path: dict[str, dict] = {}
        for rec in self.records:
            by_path.setdefault(rec["original"].lower(), rec)
        for ch in changes:
            rec = by_path.get(str(ch["path"]).lower())
            if rec is None:
                continue
            rec.setdefault("changes", []).append(ch.get("summary", ""))
            try:
                rec["sha256_after"] = sha256_file(Path(rec["original"]))
            except Exception:
                pass
        self._flush()


def restore_backup(backup_dir: Path, force: bool):
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.exists():
        raise SystemExit(f"找不到备份清单：{manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ensure_vscode_closed(force)
    records = manifest.get("files") or []
    print(f"从备份还原：{backup_dir}")
    print(f"  共 {len(records)} 个文件")
    # 先删除所有将被还原的数据库的 -wal/-shm/-journal（避免回滚后旧 WAL 被重放）
    main_paths = [Path(r["original"]) for r in records if not re.search(r"-(wal|shm|journal)$", r["original"])]
    for mp in main_paths:
        for suffix in ("-wal", "-shm", "-journal"):
            f = Path(str(mp) + suffix)
            if f.exists():
                try:
                    f.unlink()
                except Exception as exc:
                    print(f"  [警告] 无法删除 {f}: {describe_error(exc)}")
    restored = 0
    for rec in records:
        src = backup_dir / rec["backup"]
        dst = Path(rec["original"])
        if not src.exists():
            print(f"  [警告] 备份文件缺失，跳过：{src}")
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        if sha256_file(dst) != rec.get("sha256"):
            raise SystemExit(f"还原校验失败（sha256 不一致）：{dst}")
        restored += 1
    print(f"还原完成：{restored}/{len(records)} 个文件已恢复。")


# ---------------------------------------------------------------------------
# 具体修改逻辑
# ---------------------------------------------------------------------------

def transform_cached_session_entry(entry: dict, mapper: PathMapper) -> dict:
    out = replace_in_obj(entry, mapper.replace)
    # workingDirectoryScopeIds: 重新按 VS Code 算法计算哈希
    if isinstance(out.get("workingDirectoryScopeIds"), dict):
        fixed = {}
        for key in out["workingDirectoryScopeIds"].keys():
            try:
                uris = json.loads(key)
            except Exception:
                continue
            if isinstance(uris, list) and all(isinstance(u, str) for u in uris):
                fixed[key] = scope_id_for_uris(uris)
        out["workingDirectoryScopeIds"] = fixed
    # workingDirectoryKeys: key=工作目录 URI（原始大小写），value=比较键（路径小写）
    if isinstance(out.get("workingDirectoryKeys"), dict):
        out["workingDirectoryKeys"] = {
            u: comparison_key_of_uri(u) for u in out["workingDirectoryKeys"].keys()
        }
    return out


def synthesize_chat_index_entry(env: Env, session_id: str, meta: dict[str, str], v2: dict | None) -> dict:
    payload_data = (v2 or {}).get("payload", {}).get("data", {})
    title = meta.get("customTitle") or payload_data.get("summary") or session_id
    start = (v2 or {}).get("start_time") or int(time.time() * 1000)
    modified = (v2 or {}).get("modified_time") or start
    entry = {
        "sessionId": CHAT_SESSION_PREFIX + session_id,
        "title": title,
        "lastMessageDate": modified,
        "timing": {"created": start, "lastRequestStarted": modified, "lastRequestEnded": modified},
        "initialLocation": "panel",
        "hasPendingEdits": False,
        "isEmpty": False,
        "isExternal": True,
        "lastResponseState": 1,
        "permissionLevel": "default",
    }
    return entry


def synthesize_model_cache_entry(env: Env, session_id: str, new_folder: str, meta: dict[str, str],
                                 v2: dict | None) -> dict:
    payload_data = (v2 or {}).get("payload", {}).get("data", {})
    title = meta.get("customTitle") or payload_data.get("summary") or session_id
    start = (v2 or {}).get("start_time") or int(time.time() * 1000)
    modified = (v2 or {}).get("modified_time") or start
    changes = payload_data.get("changes") or {"additions": 0, "deletions": 0, "files": 0}
    fs_path = fs_path_lower_drive(new_folder)
    return {
        "providerType": "agent-host-copilotcli",
        "providerLabel": "Copilot",
        "resource": CHAT_SESSION_PREFIX + session_id,
        "icon": "copilot",
        "label": title,
        "status": 1,
        "statusKnown": True,
        "archived": False,
        "isRead": True,
        "timing": {"created": start, "lastRequestStarted": modified, "lastRequestEnded": modified},
        "changes": {
            "files": int(changes.get("files") or 0),
            "insertions": int(changes.get("additions") or 0),
            "deletions": int(changes.get("deletions") or 0),
        },
        "metadata": {
            "workingDirectoryPath": fs_path,
            "projectPath": fs_path,
            "branchName": "main",
        },
    }


def read_chat_storage_map(con: sqlite3.Connection) -> dict[str, str]:
    """读 agent-host.db metadata 中 chatStorageIdentity:* 映射：storage URI -> runtime URI。"""
    out: dict[str, str] = {}
    try:
        rows = con.execute("SELECT value FROM metadata WHERE key LIKE 'chatStorageIdentity:%'").fetchall()
    except Exception:
        return out
    for (raw,) in rows:
        try:
            obj = json.loads(raw)
            storage = obj.get("storage")
            runtime = obj.get("runtime")
            if isinstance(storage, str) and isinstance(runtime, str):
                out[storage] = runtime
        except Exception:
            continue
    return out


def runtime_payload_hash(payload: str, chat_map: dict[str, str]) -> str:
    runtime_payload = payload
    for storage, runtime in chat_map.items():
        runtime_payload = runtime_payload.replace(storage, runtime)
    return sha256_str(runtime_payload)


# ---- 各文件的修改 ----------------------------------------------------------

def patch_agent_host_db(env: Env, mapper: PathMapper, session_id: str, apply: bool,
                        backup: BackupManager | None, reporter: Reporter) -> dict:
    """修改 globalStorage/agent-host.db。返回 {'storage_hash', 'runtime_hash', 'payload'}。"""
    db = env.agent_host_db
    uri = PROVIDER_URI_PREFIX + session_id
    result = {"path": str(db), "storage_hash": None, "runtime_hash": None, "payload": None}
    if not db.exists():
        reporter.note(f"[跳过] 未找到 {db}")
        return result
    reporter.note(f"[{'修改' if apply else '将修改'}] {db}")
    con = sqlite3.connect(str(db)) if apply else ro_connect(db)
    try:
        row = con.execute("SELECT payload, payload_hash, session_generation, source_revision, payload_version "
                          "FROM sessions_v2 WHERE session_uri=?", (uri,)).fetchone()
        if not row:
            reporter.note(f"  [跳过] sessions_v2 中没有 {uri}")
            return result
        old_payload, old_hash, generation, source_revision, payload_version = row
        payload_obj = json.loads(old_payload)
        new_obj = replace_in_obj(payload_obj, mapper.replace)
        new_payload = json.dumps(new_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        new_hash = sha256_str(new_payload)
        chat_map = read_chat_storage_map(con)
        rt_hash = runtime_payload_hash(new_payload, chat_map)
        result.update({"storage_hash": new_hash, "runtime_hash": rt_hash, "payload": new_payload})

        changed_payload = new_payload != old_payload
        if apply and changed_payload:
            con.execute("UPDATE sessions_v2 SET payload=?, payload_hash=? WHERE session_uri=?",
                        (new_payload, new_hash, uri))
        reporter.note(f"  sessions_v2.payload: {mapper.count(old_payload)} 处路径替换，"
                      f"payload_hash {'已更新' if apply and changed_payload else '（无变化）'}")

        # session_state_values
        sv_rows = con.execute("SELECT key, value FROM session_state_values WHERE session_uri=?",
                              (uri,)).fetchall()
        sv_changed = 0
        sv_total = len(sv_rows)
        for key, value in sv_rows:
            if not isinstance(value, str):
                continue
            nv = mapper.replace(value)
            if nv != value:
                sv_changed += 1
                if apply:
                    con.execute("UPDATE session_state_values SET value=? WHERE session_uri=? AND key=?",
                                (nv, uri, key))
                reporter.detail(f"session_state_values[{key}]: {value[:60]!r} -> {nv[:60]!r}")
        reporter.note(f"  session_state_values: {sv_changed}/{sv_total} 行含旧路径")

        # session_folder_state
        fs_rows = con.execute("SELECT folder_key, kind FROM session_folder_state WHERE session_uri=?",
                              (uri,)).fetchall()
        fs_changed = 0
        for folder_key, kind in fs_rows:
            if not folder_key:
                continue
            nk = mapper.replace(folder_key)
            if nk != folder_key:
                fs_changed += 1
                if apply:
                    con.execute("UPDATE session_folder_state SET folder_key=? WHERE session_uri=? "
                                "AND folder_key=? AND kind=?", (nk, uri, folder_key, kind))
                reporter.detail(f"session_folder_state[{kind}]: {folder_key} -> {nk}")
        reporter.note(f"  session_folder_state: {fs_changed} 行含旧路径")

        # metadata: sessionStateLegacyMirror + sessionStorageCatalogHash
        md_rows = con.execute("SELECT key, value FROM metadata WHERE key IN (?, ?)",
                              (f"sessionStateLegacyMirror:{uri}", f"sessionStorageCatalogHash:{uri}")).fetchall()
        mirror_changed = False
        hash_row_exists = False
        for key, value in md_rows:
            if key.startswith("sessionStateLegacyMirror:"):
                if isinstance(value, str):
                    nv = mapper.replace(value)
                    if nv != value:
                        mirror_changed = True
                        if apply:
                            con.execute("UPDATE metadata SET value=? WHERE key=?", (nv, key))
                        reporter.detail(f"metadata[{key}]: 替换 {mapper.count(value)} 处")
            elif key.startswith("sessionStorageCatalogHash:"):
                hash_row_exists = True
                new_value = json.dumps([rt_hash, new_hash], separators=(",", ":"))
                if apply and value != new_value:
                    con.execute("UPDATE metadata SET value=? WHERE key=?", (new_value, key))
        if not hash_row_exists and apply:
            con.execute("INSERT INTO metadata(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (f"sessionStorageCatalogHash:{uri}", json.dumps([rt_hash, new_hash], separators=(",", ":"))))
        reporter.note(f"  metadata: sessionStateLegacyMirror {'已替换' if mirror_changed else '（无变化）'}，"
                      f"sessionStorageCatalogHash -> [runtime={rt_hash[:12]}…, storage={new_hash[:12]}…]")

        if apply:
            finish_db(con)
    finally:
        try:
            con.close()
        except Exception:
            pass
    return result


def patch_session_db(env: Env, mapper: PathMapper, session_id: str, hashes: dict, apply: bool,
                     backup: BackupManager | None, reporter: Reporter) -> list[dict]:
    """修改 agentSessionData/<session_id>/session.db。"""
    db = env.agent_session_data_dir / session_id / "session.db"
    edits: list[dict] = []
    if not db.exists():
        reporter.note(f"[跳过] 未找到 {db}")
        return edits
    reporter.note(f"[{'修改' if apply else '将修改'}] {db}")
    con = sqlite3.connect(str(db)) if apply else ro_connect(db)
    try:
        # 1) session_metadata（全局键，turn_id IS NULL）
        meta_rows = con.execute("SELECT key, value FROM session_metadata WHERE turn_id IS NULL").fetchall()
        meta_changed = 0
        for key, value in meta_rows:
            if not isinstance(value, str):
                continue
            nv = mapper.replace(value)
            if nv != value:
                meta_changed += 1
                if apply:
                    con.execute("UPDATE session_metadata SET value=? WHERE key=? AND turn_id IS NULL", (nv, key))
                reporter.detail(f"session_metadata[{key}] 已替换 {mapper.count(value)} 处")
        reporter.note(f"  session_metadata: {meta_changed} 行含旧路径")

        # 2) sessionStorageCatalogHash + catalog_sync_snapshot.acknowledged_hash
        if hashes.get("storage_hash"):
            new_list = json.dumps([hashes["runtime_hash"], hashes["storage_hash"]], separators=(",", ":"))
            if apply:
                con.execute("UPDATE session_metadata SET value=? WHERE key='sessionStorageCatalogHash' "
                            "AND turn_id IS NULL", (new_list,))
                con.execute("UPDATE catalog_sync_snapshot SET acknowledged_hash=? "
                            "WHERE singleton_id=1 AND pending_hash IS NULL", (hashes["storage_hash"],))
            snap = con.execute("SELECT session_generation, source_revision, projection_version, acknowledged_hash, "
                               "pending_hash FROM catalog_sync_snapshot WHERE singleton_id=1").fetchone()
            reporter.note(f"  catalog_sync_snapshot: acknowledged_hash -> {hashes['storage_hash'][:12]}… "
                          f"(generation={snap[0] if snap else '?'}, revision={snap[1] if snap else '?'})")

        # 3) file_edits：只改路径，不改 before_content / after_content 历史快照
        fe_rows = con.execute("SELECT tool_call_id, file_path, original_path FROM file_edits").fetchall()
        fe_changed = 0
        for tool_call_id, file_path, original_path in fe_rows:
            nfp = mapper.replace(file_path) if isinstance(file_path, str) else file_path
            nop = mapper.replace(original_path) if isinstance(original_path, str) and original_path else original_path
            if nfp != file_path or nop != original_path:
                fe_changed += 1
                if apply:
                    conflict = con.execute(
                        "SELECT 1 FROM file_edits WHERE tool_call_id=? AND file_path=? AND NOT (file_path=?)",
                        (tool_call_id, nfp, file_path)).fetchone()
                    if conflict:
                        reporter.note(f"  [警告] file_edits 主键冲突，跳过 tool_call_id={tool_call_id} -> {nfp}")
                        continue
                    con.execute("UPDATE file_edits SET file_path=?, original_path=? "
                                "WHERE tool_call_id=? AND file_path=?",
                                (nfp, nop, tool_call_id, file_path))
        reporter.note(f"  file_edits.file_path: {fe_changed}/{len(fe_rows)} 行含旧路径（不修改 before/after 内容快照）")

        # 4) assistant_response_parts：历史文本中的路径/链接
        parts_rows = con.execute("SELECT response_id, parts FROM assistant_response_parts").fetchall()
        parts_changed = 0
        for response_id, parts in parts_rows:
            if not isinstance(parts, str):
                continue
            np = mapper.replace(parts)
            if np != parts:
                try:
                    json.loads(np)
                except Exception as exc:
                    reporter.note(f"  [警告] assistant_response_parts {response_id} 替换后不是合法 JSON，跳过：{exc}")
                    continue
                parts_changed += 1
                if apply:
                    con.execute("UPDATE assistant_response_parts SET parts=? WHERE response_id=?", (np, response_id))
        reporter.note(f"  assistant_response_parts: {parts_changed}/{len(parts_rows)} 行含旧路径")

        if apply:
            finish_db(con)
    finally:
        try:
            con.close()
        except Exception:
            pass
    return edits


def patch_copilot_session_files(env: Env, mapper: PathMapper, sdk_id: str, apply: bool,
                                backup: BackupManager | None, reporter: Reporter):
    """修改 ~/.copilot/session-state/<sdk>/workspace.yaml 与 events.jsonl（文本文件）。"""
    state_dir = env.copilot_session_state / sdk_id
    for name in ("workspace.yaml", "events.jsonl"):
        f = state_dir / name
        if not f.exists():
            reporter.note(f"[跳过] 未找到 {f}")
            continue
        raw = f.read_bytes()
        text = raw.decode("utf-8")
        occurrences = mapper.count(text)
        new_text = mapper.replace(text)
        reporter.note(f"[{'修改' if apply else '将修改'}] {f}  （{occurrences} 处路径替换）")
        if not apply or new_text == text:
            continue
        if name.endswith(".jsonl"):
            # 校验每行仍是合法 JSON
            bad = 0
            for idx, line in enumerate(new_text.splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    json.loads(line)
                except Exception as exc:
                    bad += 1
                    if bad <= 3:
                        reporter.note(f"  [错误] 第 {idx} 行替换后不是合法 JSON：{exc}")
            if bad:
                raise SystemExit(f"{f} 替换后存在 {bad} 行非法 JSON，已中止（未写入）。")
        with open(f, "wb") as fh:
            fh.write(new_text.encode("utf-8"))


def patch_copilot_session_store(env: Env, mapper: PathMapper, sdk_id: str, apply: bool,
                                backup: BackupManager | None, reporter: Reporter):
    """修改 ~/.copilot/session-store.db 中该 SDK 会话的数据。"""
    db = env.copilot_session_store
    if not db.exists() or not sdk_id:
        reporter.note(f"[跳过] 未找到 {db}")
        return
    reporter.note(f"[{'修改' if apply else '将修改'}] {db}  (sdkSessionId={sdk_id})")
    con = sqlite3.connect(str(db)) if apply else ro_connect(db)
    try:
        # sessions.cwd
        row = con.execute("SELECT cwd FROM sessions WHERE id=?", (sdk_id,)).fetchone()
        if row and isinstance(row[0], str):
            ncwd = mapper.replace(row[0])
            if ncwd != row[0]:
                if apply:
                    con.execute("UPDATE sessions SET cwd=? WHERE id=?", (ncwd, sdk_id))
                reporter.note(f"  sessions.cwd: {mapper.count(row[0])} 处替换")
            else:
                reporter.note("  sessions.cwd: 无需修改")
        else:
            reporter.note("  [跳过] sessions 表中没有该会话行")

        # turns.user_message / assistant_response
        turn_rows = con.execute("SELECT id, user_message, assistant_response FROM turns WHERE session_id=?",
                                (sdk_id,)).fetchall()
        um_changed = ar_changed = 0
        for row_id, um, ar in turn_rows:
            if isinstance(um, str):
                num = mapper.replace(um)
                if num != um:
                    um_changed += 1
                    if apply:
                        con.execute("UPDATE turns SET user_message=? WHERE id=?", (num, row_id))
            if isinstance(ar, str):
                nar = mapper.replace(ar)
                if nar != ar:
                    ar_changed += 1
                    if apply:
                        con.execute("UPDATE turns SET assistant_response=? WHERE id=?", (nar, row_id))
        reporter.note(f"  turns: user_message {um_changed}/{len(turn_rows)} 行、"
                      f"assistant_response {ar_changed}/{len(turn_rows)} 行含旧路径")

        # session_files.file_path
        sf_rows = con.execute("SELECT id, file_path FROM session_files WHERE session_id=?", (sdk_id,)).fetchall()
        sf_changed = 0
        for row_id, fp in sf_rows:
            if isinstance(fp, str):
                nfp = mapper.replace(fp)
                if nfp != fp:
                    sf_changed += 1
                    if apply:
                        con.execute("UPDATE session_files SET file_path=? WHERE id=?", (nfp, row_id))
        reporter.note(f"  session_files.file_path: {sf_changed}/{len(sf_rows)} 行含旧路径")

        # search_index（FTS5 全文索引）
        fts_rows = con.execute("SELECT rowid, content FROM search_index WHERE session_id=?", (sdk_id,)).fetchall()
        fts_changed = 0
        for rowid, content in fts_rows:
            if isinstance(content, str):
                nc = mapper.replace(content)
                if nc != content:
                    fts_changed += 1
                    if apply:
                        con.execute("UPDATE search_index SET content=? WHERE rowid=?", (nc, rowid))
        reporter.note(f"  search_index(FTS): {fts_changed}/{len(fts_rows)} 行含旧路径")

        if apply:
            con.commit()
            try:
                con.execute("INSERT INTO search_index(search_index) VALUES('integrity-check')")
                con.commit()
                reporter.detail("search_index FTS integrity-check: ok")
            except Exception as exc:
                try:
                    con.rollback()
                except Exception:
                    pass
                reporter.note(f"  [警告] search_index integrity-check 失败：{describe_error(exc)}")
            finish_db(con)
    finally:
        try:
            con.close()
        except Exception:
            pass


def patch_global_state_db(env: Env, mapper: PathMapper, session_id: str, apply: bool,
                          backup: BackupManager | None, reporter: Reporter):
    """修改 globalStorage/state.vscdb 的 localAgentHost.cachedSessions.v5。"""
    db = env.global_state_db
    if not db.exists():
        reporter.note(f"[跳过] 未找到 {db}")
        return
    reporter.note(f"[{'修改' if apply else '将修改'}] {db}")
    con = sqlite3.connect(str(db)) if apply else ro_connect(db)
    try:
        raw = vscdb_read_value(con, CACHED_SESSIONS_KEY)
        if not raw:
            reporter.note(f"  [跳过] 未找到 {CACHED_SESSIONS_KEY}")
            return
        arr = json.loads(raw)
        target = "ahp-session:/" + session_id
        changed = 0
        for i, entry in enumerate(arr):
            if isinstance(entry, dict) and entry.get("session") == target:
                new_entry = transform_cached_session_entry(entry, mapper)
                if new_entry != entry:
                    arr[i] = new_entry
                    changed += 1
        reporter.note(f"  {CACHED_SESSIONS_KEY}: 命中 {changed} 个会话条目")
        if apply and changed:
            vscdb_write_value(con, CACHED_SESSIONS_KEY,
                              json.dumps(arr, ensure_ascii=False, separators=(",", ":")))
            finish_db(con)
    finally:
        try:
            con.close()
        except Exception:
            pass


def patch_workspace_state_db(env: Env, mapper: PathMapper, session_id: str, old_folder: str, apply: bool,
                             backup: BackupManager | None, reporter: Reporter):
    """在目标工作区 state.vscdb 中登记会话（chat.ChatSessionStore.index / agentSessions.model.cache）。"""
    target_storage = find_workspace_storage_by_folder(env, mapper.new_folder)
    if target_storage is None or not (target_storage / "state.vscdb").exists():
        reporter.note(f"[跳过] 未找到目标工作区 {mapper.new_folder} 的 workspaceStorage/state.vscdb")
        return
    db = target_storage / "state.vscdb"
    reporter.note(f"[{'修改' if apply else '将修改'}] {db}")
    key = CHAT_SESSION_PREFIX + session_id
    meta = read_session_db_metadata(env.agent_session_data_dir / session_id / "session.db")
    v2 = next((r for r in read_agent_host_sessions_v2(env)
               if r["session_uri"] == PROVIDER_URI_PREFIX + session_id), None)

    con = sqlite3.connect(str(db)) if apply else ro_connect(db)
    try:
        # 1) chat.ChatSessionStore.index
        raw = vscdb_read_value(con, CHAT_INDEX_KEY)
        if raw:
            idx = json.loads(raw)
            entries = idx.setdefault("entries", {})
            if key in entries:
                reporter.note(f"  chat.ChatSessionStore.index: 已存在 {key}（跳过）")
            else:
                entry = read_old_chat_index_entry(env, old_folder, session_id)
                if entry is None:
                    entry = synthesize_chat_index_entry(env, session_id, meta, v2)
                    reporter.note("  chat.ChatSessionStore.index: 旧工作区未找到条目，按会话数据生成")
                else:
                    reporter.note("  chat.ChatSessionStore.index: 复制旧工作区条目")
                entries[key] = entry
                if apply:
                    vscdb_write_value(con, CHAT_INDEX_KEY,
                                      json.dumps(idx, ensure_ascii=False, separators=(",", ":")))
        else:
            reporter.note(f"  [警告] 目标工作区 state.vscdb 中没有 {CHAT_INDEX_KEY}")

        # 2) agentSessions.model.cache
        raw_cache = vscdb_read_value(con, MODEL_CACHE_KEY)
        if raw_cache:
            cache = json.loads(raw_cache)
            if any(isinstance(e, dict) and e.get("resource") == key for e in cache):
                reporter.note(f"  {MODEL_CACHE_KEY}: 已存在 {key}（跳过）")
            else:
                old_entry = read_old_model_cache_entry(env, old_folder, session_id)
                if old_entry is not None:
                    entry = replace_in_obj(old_entry, mapper.replace)
                    reporter.note(f"  {MODEL_CACHE_KEY}: 复制旧工作区条目并改写路径")
                else:
                    entry = synthesize_model_cache_entry(env, session_id, mapper.new_folder, meta, v2)
                    reporter.note(f"  {MODEL_CACHE_KEY}: 按会话数据生成条目")
                cache.insert(0, entry)
                if apply:
                    vscdb_write_value(con, MODEL_CACHE_KEY,
                                      json.dumps(cache, ensure_ascii=False, separators=(",", ":")))
        else:
            reporter.note(f"  [警告] 目标工作区 state.vscdb 中没有 {MODEL_CACHE_KEY}")

        if apply:
            finish_db(con)
    finally:
        try:
            con.close()
        except Exception:
            pass


def patch_empty_window_caches(env: Env, mapper: PathMapper, session_id: str, apply: bool,
                              backup: BackupManager | None, reporter: Reporter):
    """无 workspace.json 的 workspaceStorage（空窗口）中的 agentSessions.model.cache 缓存。"""
    if not env.workspace_storage.is_dir():
        return
    key = CHAT_SESSION_PREFIX + session_id
    for child in sorted(env.workspace_storage.iterdir()):
        if not child.is_dir() or (child / "workspace.json").exists():
            continue
        db = child / "state.vscdb"
        if not db.exists():
            continue
        con = sqlite3.connect(str(db)) if apply else ro_connect(db)
        try:
            raw = vscdb_read_value(con, MODEL_CACHE_KEY)
            if not raw or key not in raw or mapper.count(raw) == 0:
                continue
            reporter.note(f"[{'修改' if apply else '将修改'}] {db}  (空窗口缓存)")
            cache = json.loads(raw)
            changed = 0
            for i, e in enumerate(cache):
                if isinstance(e, dict) and e.get("resource") == key:
                    new_e = replace_in_obj(e, mapper.replace)
                    if new_e != e:
                        cache[i] = new_e
                        changed += 1
            reporter.note(f"  {MODEL_CACHE_KEY}: {changed} 个条目路径已替换")
            if apply and changed:
                vscdb_write_value(con, MODEL_CACHE_KEY,
                                  json.dumps(cache, ensure_ascii=False, separators=(",", ":")))
                finish_db(con)
        finally:
            try:
                con.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 迁移主流程
# ---------------------------------------------------------------------------

def perform_migration(env: Env, mapper: PathMapper, sessions: list[dict], apply: bool,
                      reporter: Reporter) -> tuple[BackupManager | None, list[dict]]:
    backup = BackupManager(env.backup_root, mapper.old_folder, mapper.new_folder, sessions) if apply else None
    changes: list[dict] = []

    def record(path: Path, summary: str):
        changes.append({"path": str(path), "summary": summary})

    for sess in sessions:
        sid = sess["session_id"]
        sdk = sess.get("sdk_session_id")
        print()
        print(f"### 会话 {sid}" + (f"  (SDK: {sdk})" if sdk else "  (未找到对应的 SDK 会话)"))

        # 备份（按需、逐文件）
        for f in [env.agent_host_db, env.agent_session_data_dir / sid / "session.db", env.global_state_db,
                  env.copilot_session_store,
                  env.copilot_session_state / sdk / "workspace.yaml" if sdk else None,
                  env.copilot_session_state / sdk / "events.jsonl" if sdk else None]:
            if f is not None and f.exists() and apply:
                backup.backup(f)
        # 工作区 state.vscdb 的备份在 patch_workspace_state_db 前处理
        if apply:
            ts = find_workspace_storage_by_folder(env, mapper.new_folder)
            if ts and (ts / "state.vscdb").exists():
                backup.backup(ts / "state.vscdb")
            if env.workspace_storage.is_dir():
                for child in env.workspace_storage.iterdir():
                    if child.is_dir() and not (child / "workspace.json").exists() and (child / "state.vscdb").exists():
                        con = ro_connect(child / "state.vscdb")
                        try:
                            raw = vscdb_read_value(con, MODEL_CACHE_KEY)
                        finally:
                            con.close()
                        if raw and (CHAT_SESSION_PREFIX + sid) in raw:
                            backup.backup(child / "state.vscdb")

        # 1) agent-host.db
        hashes = patch_agent_host_db(env, mapper, sid, apply, backup, reporter)
        if hashes.get("storage_hash"):
            record(env.agent_host_db, "sessions_v2/state/folder/metadata 路径迁移")
        # 2) agentSessionData/<sid>/session.db
        patch_session_db(env, mapper, sid, hashes, apply, backup, reporter)
        record(env.agent_session_data_dir / sid / "session.db", "metadata/file_edits/response_parts 路径迁移")
        # 3) Copilot SDK session-state 文本文件
        if sdk:
            patch_copilot_session_files(env, mapper, sdk, apply, backup, reporter)
            record(env.copilot_session_state / sdk / "events.jsonl", "事件流路径替换")
            record(env.copilot_session_state / sdk / "workspace.yaml", "cwd/git_root 路径替换")
            # 4) Copilot CLI session-store.db
            patch_copilot_session_store(env, mapper, sdk, apply, backup, reporter)
            record(env.copilot_session_store, "sessions/turns/session_files/search_index 路径替换")
        # 5) 全局状态缓存
        patch_global_state_db(env, mapper, sid, apply, backup, reporter)
        record(env.global_state_db, "localAgentHost.cachedSessions.v5 路径替换")
        # 6) 目标工作区 state.vscdb 登记
        patch_workspace_state_db(env, mapper, sid, mapper.old_folder, apply, backup, reporter)
        # 7) 空窗口缓存
        patch_empty_window_caches(env, mapper, sid, apply, backup, reporter)

    if apply and backup is not None:
        backup.mark_after(changes)
    return backup, changes


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------

class VerifyResult:
    def __init__(self):
        self.passed = 0
        self.failed: list[str] = []

    def check(self, cond: bool, label: str, detail: str = ""):
        if cond:
            self.passed += 1
        else:
            self.failed.append(label + (f" ({detail})" if detail else ""))
            print(f"  [FAIL] {label}" + (f" -- {detail}" if detail else ""))


def must_not_contain_old(value: str | None, mapper: PathMapper) -> bool:
    return not value or mapper.count(value) == 0


def verify_migration(env: Env, mapper: PathMapper, sessions: list[dict]) -> VerifyResult:
    res = VerifyResult()
    new_folder = mapper.new_folder
    new_uri = folder_to_uri(new_folder)
    new_uri_lower = folder_to_uri(new_folder, lower_path=True)
    res.check(os.path.isdir(new_folder), "目标工作区目录存在", new_folder)

    for sess in sessions:
        sid = sess["session_id"]
        sdk = sess.get("sdk_session_id")
        print()
        print(f"### 校验会话 {sid}" + (f"  (SDK: {sdk})" if sdk else ""))

        # ---- agent-host.db
        agent_host_hash = None
        runtime_hash = None
        con = ro_connect(env.agent_host_db) if env.agent_host_db.exists() else None
        if con:
            try:
                uri = PROVIDER_URI_PREFIX + sid
                row = con.execute("SELECT payload, payload_hash, session_generation, source_revision, payload_version "
                                  "FROM sessions_v2 WHERE session_uri=?", (uri,)).fetchone()
                res.check(row is not None, "agent-host.db sessions_v2 存在该会话")
                if row:
                    payload, phash, generation, source_rev, pver = row
                    res.check(sha256_str(payload) == phash, "sessions_v2 payload_hash == sha256(payload)")
                    obj = json.loads(payload)
                    canon = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                    res.check(canon == payload, "sessions_v2 payload 为规范 JSON（键排序/无空格）")
                    data = obj.get("data", {})
                    proj = data.get("project") or {}
                    res.check(proj.get("uri", "").lower() == new_uri.lower(), "payload.project.uri 指向新路径", str(proj.get("uri")))
                    res.check(must_not_contain_old(proj.get("displayName"), mapper) and proj.get("displayName") == mapper.new_name,
                              "payload.project.displayName 为新目录名", str(proj.get("displayName")))
                    wds = data.get("workingDirectories") or []
                    res.check(any(isinstance(w, str) and w.lower() == new_uri.lower() for w in wds),
                              "payload.workingDirectories 包含新路径", str(wds))
                    res.check(must_not_contain_old(payload, mapper), "payload 中不再包含旧路径")
                    chat_map = read_chat_storage_map(con)
                    rt = runtime_payload_hash(payload, chat_map)
                    agent_host_hash = phash
                    runtime_hash = rt
                    mh = con.execute("SELECT value FROM metadata WHERE key=?",
                                     (f"sessionStorageCatalogHash:{uri}",)).fetchone()
                    if mh:
                        arr = json.loads(mh[0])
                        res.check(isinstance(arr, list) and len(arr) == 2 and arr[1] == phash and arr[0] == rt,
                                  "metadata sessionStorageCatalogHash == [runtimeHash, storageHash]")
                    else:
                        res.check(False, "metadata sessionStorageCatalogHash 存在")
                    mirror = con.execute("SELECT value FROM metadata WHERE key=?",
                                         (f"sessionStateLegacyMirror:{uri}",)).fetchone()
                    res.check(bool(mirror) and must_not_contain_old(mirror[0], mapper),
                              "metadata sessionStateLegacyMirror 已更新且无旧路径")
                    if mirror:
                        try:
                            json.loads(mirror[0])
                        except Exception as exc:
                            res.check(False, "sessionStateLegacyMirror 为合法 JSON", describe_error(exc))
                # session_state_values
                sv = dict(con.execute("SELECT key, value FROM session_state_values WHERE session_uri=?", (uri,)).fetchall())
                res.check(sv.get("copilot.project.uri", "").lower() == new_uri.lower(),
                          "session_state_values[copilot.project.uri] 指向新路径", str(sv.get("copilot.project.uri")))
                res.check(sv.get("copilot.project.displayName") == mapper.new_name,
                          "session_state_values[copilot.project.displayName] 为新目录名",
                          str(sv.get("copilot.project.displayName")))
                res.check(sv.get("copilot.customizationDirectory", "").lower() == new_uri.lower(),
                          "session_state_values[copilot.customizationDirectory] 指向新路径")
                res.check(all(must_not_contain_old(v, mapper) for v in sv.values()),
                          "session_state_values 全部无旧路径")
                # session_folder_state
                fs = con.execute("SELECT folder_key, kind FROM session_folder_state WHERE session_uri=?", (uri,)).fetchall()
                res.check(all(must_not_contain_old(k, mapper) for k, _ in fs if k), "session_folder_state 无旧路径")
                gh = [k for k, kind in fs if kind == "github"]
                res.check(any(k and k.lower() == new_uri_lower.lower() for k in gh),
                          "session_folder_state github folder_key 为新 URI", str(gh))
                # chats_v2
                ch = con.execute("SELECT chat_uri, provider_data FROM chats_v2 WHERE owner_session_uri=?", (uri,)).fetchall()
                res.check(len(ch) >= 1, "chats_v2 仍存在该会话的 chat 行")
                if ch:
                    res.check(all(must_not_contain_old(c[1], mapper) for c in ch), "chats_v2.provider_data 无旧路径")
            finally:
                con.close()
        else:
            res.check(False, "agent-host.db 存在")

        # ---- agentSessionData/<sid>/session.db
        sdb = env.agent_session_data_dir / sid / "session.db"
        res.check(sdb.exists(), "agentSessionData session.db 存在", str(sdb))
        if sdb.exists():
            con = ro_connect(sdb)
            try:
                integ = con.execute("PRAGMA integrity_check").fetchone()
                res.check(integ and integ[0] == "ok", "session.db integrity_check ok")
                meta = dict(con.execute("SELECT key, value FROM session_metadata WHERE turn_id IS NULL").fetchall())
                res.check(meta.get("copilot.project.uri", "").lower() == new_uri.lower(),
                          "session.db copilot.project.uri 指向新路径", str(meta.get("copilot.project.uri")))
                res.check(meta.get("copilot.project.displayName") == mapper.new_name,
                          "session.db copilot.project.displayName 为新目录名")
                res.check(meta.get("copilot.workingDirectory", "").lower() == new_uri.lower(),
                          "session.db copilot.workingDirectory 指向新路径")
                res.check(new_uri.lower() in (meta.get("copilot.workingDirectories") or "").lower()
                          and not mapper.matches_old_folder(meta.get("copilot.workingDirectories", "")),
                          "session.db copilot.workingDirectories 指向新路径")
                res.check(must_not_contain_old(meta.get("agentHost.githubData"), mapper)
                          and new_uri_lower.lower() in (meta.get("agentHost.githubData") or "").lower(),
                          "session.db agentHost.githubData 已更新")
                res.check(must_not_contain_old(meta.get("configValues"), mapper),
                          "session.db configValues 无旧路径")
                res.check(all(must_not_contain_old(v, mapper) for v in meta.values()),
                          "session.db session_metadata 无旧路径")
                if agent_host_hash:
                    want = json.dumps([runtime_hash, agent_host_hash], separators=(",", ":"))
                    res.check(meta.get("sessionStorageCatalogHash") == want,
                              "session.db sessionStorageCatalogHash 与 agent-host.db 一致",
                              str(meta.get("sessionStorageCatalogHash")))
                    snap = con.execute("SELECT session_generation, source_revision, projection_version, "
                                       "acknowledged_hash, pending_hash FROM catalog_sync_snapshot "
                                       "WHERE singleton_id=1").fetchone()
                    res.check(bool(snap) and snap[3] == agent_host_hash and snap[4] is None,
                              "session.db catalog_sync_snapshot 已确认且无 pending",
                              str(snap))
                # file_edits
                fe_total = con.execute("SELECT COUNT(*) FROM file_edits").fetchone()[0]
                fe_bad = con.execute("SELECT COUNT(*) FROM file_edits WHERE file_path LIKE ?",
                                     ("%" + mapper.old_name + "%",)).fetchone()[0]
                fe_new = con.execute("SELECT COUNT(*) FROM file_edits WHERE file_path LIKE ?",
                                     ("%" + mapper.new_name + "%",)).fetchone()[0]
                res.check(fe_bad == 0, "file_edits.file_path 无旧路径", f"bad={fe_bad}")
                res.check(fe_total == 0 or fe_new > 0, "file_edits.file_path 已指向新路径", f"new={fe_new}/{fe_total}")
                # response parts
                bad_parts = 0
                for (parts,) in con.execute("SELECT parts FROM assistant_response_parts"):
                    if isinstance(parts, str) and mapper.count(parts) > 0:
                        bad_parts += 1
                    try:
                        json.loads(parts)
                    except Exception:
                        bad_parts += 1
                res.check(bad_parts == 0, "assistant_response_parts 无旧路径且均为合法 JSON", f"bad={bad_parts}")
            finally:
                con.close()

        # ---- SDK 侧
        if sdk:
            wf = env.copilot_session_state / sdk / "workspace.yaml"
            if wf.exists():
                txt = wf.read_text(encoding="utf-8", errors="replace")
                res.check(must_not_contain_old(txt, mapper), "workspace.yaml 无旧路径")
                res.check(txt.lower().count(new_folder.lower()) >= 2,
                          "workspace.yaml cwd/git_root 指向新路径", f"hits={txt.lower().count(new_folder.lower())}")
            else:
                res.check(False, "workspace.yaml 存在", str(wf))
            ef = env.copilot_session_state / sdk / "events.jsonl"
            if ef.exists():
                raw = ef.read_bytes().decode("utf-8")
                res.check(must_not_contain_old(raw, mapper), "events.jsonl 无旧路径")
                res.check(mapper.new_name in raw, "events.jsonl 已替换为新路径",
                          f"new_hits={raw.count(mapper.new_name)}")
                bad = 0
                for line in raw.splitlines():
                    if line.strip():
                        try:
                            json.loads(line)
                        except Exception:
                            bad += 1
                res.check(bad == 0, "events.jsonl 每行均为合法 JSON", f"bad={bad}")
            else:
                res.check(False, "events.jsonl 存在", str(ef))
            # session-store.db
            if env.copilot_session_store.exists():
                con = ro_connect(env.copilot_session_store)
                try:
                    integ = con.execute("PRAGMA integrity_check").fetchone()
                    res.check(integ and integ[0] == "ok", "session-store.db integrity_check ok")
                    row = con.execute("SELECT cwd FROM sessions WHERE id=?", (sdk,)).fetchone()
                    res.check(bool(row) and row[0].lower() == new_folder.lower(),
                              "session-store.db sessions.cwd 指向新路径", str(row[0] if row else None))
                    bad = 0
                    for t, cols in [("turns", ("user_message", "assistant_response")),
                                    ("session_files", ("file_path",)), ("search_index", ("content",))]:
                        for col in cols:
                            try:
                                bad += con.execute(
                                    f"SELECT COUNT(*) FROM {t} WHERE session_id=? AND {col} LIKE ?",
                                    (sdk, "%" + mapper.old_name + "%")).fetchone()[0]
                            except Exception:
                                pass
                    res.check(bad == 0, "session-store.db 该会话各表无旧路径", f"bad={bad}")
                finally:
                    con.close()

        # ---- global state.vscdb
        if env.global_state_db.exists():
            con = ro_connect(env.global_state_db)
            try:
                raw = vscdb_read_value(con, CACHED_SESSIONS_KEY)
                arr = json.loads(raw) if raw else []
                entries = [e for e in arr if isinstance(e, dict) and e.get("session") == "ahp-session:/" + sid]
                res.check(len(entries) == 1, "cachedSessions 中存在该会话条目", f"count={len(entries)}")
                if entries:
                    e = entries[0]
                    res.check(e.get("workingDirectory", "").lower() == new_uri.lower(),
                              "cachedSessions.workingDirectory 指向新路径")
                    proj = e.get("project") or {}
                    res.check(proj.get("uri", "").lower() == new_uri.lower()
                              and proj.get("displayName") == mapper.new_name,
                              "cachedSessions.project 指向新路径与新目录名")
                    gh = e.get("githubData") or {}
                    res.check(all(must_not_contain_old(k, mapper) for k in gh), "cachedSessions.githubData 键已更新")
                    wk = e.get("workingDirectoryKeys") or {}
                    res.check(all(must_not_contain_old(k, mapper) and must_not_contain_old(v, mapper)
                                  for k, v in wk.items()) and len(wk) > 0,
                              "cachedSessions.workingDirectoryKeys 已更新")
                    ws = e.get("workingDirectoryScopeIds") or {}
                    expected_scope = scope_id_for_uris([new_uri])
                    ok_scope = False
                    for k, v in ws.items():
                        if must_not_contain_old(k, mapper) and v == expected_scope:
                            ok_scope = True
                    res.check(ok_scope, "cachedSessions.workingDirectoryScopeIds 哈希正确",
                              f"expected {expected_scope[:12]}… got {ws}")
            finally:
                con.close()
        else:
            res.check(False, "globalStorage/state.vscdb 存在")

        # ---- 目标工作区 state.vscdb
        ts = find_workspace_storage_by_folder(env, new_folder)
        res.check(ts is not None, "找到目标工作区 workspaceStorage 目录")
        if ts is not None and (ts / "state.vscdb").exists():
            con = ro_connect(ts / "state.vscdb")
            try:
                raw = vscdb_read_value(con, CHAT_INDEX_KEY)
                idx = json.loads(raw) if raw else {}
                key = CHAT_SESSION_PREFIX + sid
                entry = (idx.get("entries") or {}).get(key)
                res.check(isinstance(entry, dict), "目标工作区 chat.ChatSessionStore.index 已包含会话条目")
                if isinstance(entry, dict):
                    res.check(entry.get("sessionId") == key, "ChatSessionStore 条目 sessionId 正确")
                    res.check(bool(entry.get("title")), "ChatSessionStore 条目有标题", str(entry.get("title")))
                raw_cache = vscdb_read_value(con, MODEL_CACHE_KEY)
                cache = json.loads(raw_cache) if raw_cache else []
                matches = [e for e in cache if isinstance(e, dict) and e.get("resource") == key]
                res.check(len(matches) == 1, "目标工作区 agentSessions.model.cache 已包含会话条目")
                if matches:
                    md = matches[0].get("metadata") or {}
                    res.check(md.get("workingDirectoryPath", "").lower() == new_folder.lower()
                              and md.get("projectPath", "").lower() == new_folder.lower(),
                              "model.cache 条目路径指向新工作区", str(md))
                    res.check(must_not_contain_old(json.dumps(matches[0], ensure_ascii=False), mapper),
                              "model.cache 条目无旧路径")
            finally:
                con.close()

        # ---- 空窗口缓存
        if env.workspace_storage.is_dir():
            bad_empty = 0
            for child in env.workspace_storage.iterdir():
                if child.is_dir() and not (child / "workspace.json").exists() and (child / "state.vscdb").exists():
                    con = ro_connect(child / "state.vscdb")
                    try:
                        raw = vscdb_read_value(con, MODEL_CACHE_KEY)
                        if raw and (CHAT_SESSION_PREFIX + sid) in raw and mapper.count(raw) > 0:
                            bad_empty += 1
                    finally:
                        con.close()
            res.check(bad_empty == 0, "空窗口 agentSessions.model.cache 缓存无残留旧路径", f"bad={bad_empty}")

    print()
    print(f"校验完成：通过 {res.passed} 项，失败 {len(res.failed)} 项。")
    if res.failed:
        print("失败项：")
        for item in res.failed:
            print("  - " + item)
    return res


# ---------------------------------------------------------------------------
# 会话收集（命令行参数 -> 会话列表）
# ---------------------------------------------------------------------------

def resolve_session_list(env: Env, mapper: PathMapper, session_args: list[str], all_sessions: bool) -> list[dict]:
    discovered = discover_sessions(env, mapper)
    chosen: list[dict] = []

    def add_entry(sid: str, sdk: str | None, title: str | None, source: str):
        if any(c["session_id"] == sid for c in chosen):
            return
        chosen.append({"session_id": sid, "sdk_session_id": sdk, "title": title, "source": source})

    if all_sessions:
        for sid, info in sorted(discovered.items()):
            if sid.startswith("sdk:"):
                continue
            add_entry(sid, info.get("sdk_session_id"), info.get("title"), "discovered")
        orphans = [sid for sid in discovered if sid.startswith("sdk:")]
        if orphans:
            print("[提示] 以下 SDK 会话没有找到对应的 VS Code 会话记录（可能只存在于 Copilot CLI）：")
            for sid in orphans:
                print("   ", sid, discovered[sid].get("sdk_session_id"))

    for raw in session_args:
        val = raw.strip()
        if UUID_RE.match(val):
            low = val.lower()
            # 是 VS Code 会话 ID？
            if (env.agent_session_data_dir / val / "session.db").exists() or \
                    any(r["session_uri"] == PROVIDER_URI_PREFIX + val for r in read_agent_host_sessions_v2(env)):
                add_entry(val, resolve_sdk_session_id(env, val), None, "argument")
                continue
            # 当作 SDK 会话 ID 解析
            vs = resolve_vscode_session_from_sdk(env, val)
            if vs:
                add_entry(vs, val, None, "argument(sdk)")
                continue
        raise SystemExit(f"无法解析 --session {raw}（既不是已知的 VS Code 会话 ID，也不是已知的 SDK 会话 ID）")

    # 规范化大小写并补充 sdk / title
    for c in chosen:
        c["session_id"] = c["session_id"].lower()
        if not c.get("sdk_session_id"):
            c["sdk_session_id"] = resolve_sdk_session_id(env, c["session_id"])
        if not c.get("title"):
            meta = read_session_db_metadata(env.agent_session_data_dir / c["session_id"] / "session.db")
            v2 = next((r for r in read_agent_host_sessions_v2(env)
                       if r["session_uri"] == PROVIDER_URI_PREFIX + c["session_id"]), None)
            payload_data = (v2 or {}).get("payload", {}).get("data", {})
            c["title"] = meta.get("customTitle") or payload_data.get("summary") or ""
    return chosen


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="migrate_vscode_session.py",
        description="VS Code Agent Host (Copilot CLI) 对话会话跨工作区迁移工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="默认只做预演（不改动）；加 --apply 才会真正修改，并在修改前自动备份。",
    )
    p.add_argument("--from", dest="old_folder", help="旧工作区文件夹（路径或 file URI）")
    p.add_argument("--to", dest="new_folder", help="新工作区文件夹（路径或 file URI）")
    p.add_argument("--session", action="append", default=[], metavar="ID",
                   help="要迁移的会话 ID（VS Code 会话 UUID 或 Copilot SDK 会话 UUID，可重复指定）")
    p.add_argument("--all-sessions", action="store_true", help="自动发现并迁移旧工作区下的全部会话")
    p.add_argument("--list-sessions", action="store_true", help="只列出旧工作区相关会话（只读）")
    p.add_argument("--apply", action="store_true", help="执行修改（默认仅预演，不写文件）")
    p.add_argument("--verify", action="store_true", help="只读校验迁移结果")
    p.add_argument("--restore", metavar="BACKUP_DIR", help="从备份目录回滚")
    p.add_argument("--force", action="store_true", help="跳过 VS Code 运行检查 / 强制执行（危险）")
    p.add_argument("--verbose", action="store_true", help="打印更多细节")
    # 路径覆盖（用于测试/非默认安装）
    p.add_argument("--code-user-dir", default=None, help="默认 %%APPDATA%%\\Code\\User")
    p.add_argument("--agent-session-data-dir", default=None, help="默认 <code-user-dir 的上一级>\\agentSessionData")
    p.add_argument("--copilot-home", default=None, help="默认 %%USERPROFILE%%\\.copilot 或 %%COPILOT_HOME%%")
    p.add_argument("--backup-root", default=None, help="备份根目录（默认：脚本目录下 backups\\）")
    return p


def print_plan(env: Env, mapper: PathMapper, sessions: list[dict], applying: bool):
    print("=" * 78)
    print("VS Code 会话迁移 · 执行" if applying else "VS Code 会话迁移 · 预演（不会修改任何文件）")
    print("=" * 78)
    print(f"旧工作区: {mapper.old_folder}")
    print(f"新工作区: {mapper.new_folder}")
    print(f"替换模式: {'目录改名（按文件夹名全局替换）' if mapper.rename_mode else '路径移动（按完整路径多种写法替换）'}")
    print(f"数据目录: Code User = {env.code_user_dir}")
    print(f"          agentSessionData = {env.agent_session_data_dir}")
    print(f"          Copilot Home = {env.copilot_home}")
    print()
    print(f"待迁移会话（{len(sessions)} 个）：")
    for s in sessions:
        print(f"  - VS Code 会话: {s['session_id']}")
        print(f"    SDK 会话:     {s.get('sdk_session_id') or '（未找到，将只迁移 VS Code 侧数据）'}")
        if s.get("title"):
            print(f"    标题:         {s['title']}")


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    script_dir = Path(__file__).resolve().parent

    if args.restore:
        restore_backup(Path(args.restore), args.force)
        return 0

    if not args.old_folder or not args.new_folder:
        parser.error("必须指定 --from 与 --to（旧工作区与新工作区文件夹）")

    old_folder = parse_folder_arg(args.old_folder)
    new_folder = parse_folder_arg(args.new_folder)
    try:
        mapper = PathMapper(old_folder, new_folder)
    except ValueError as exc:
        parser.error(str(exc))

    env = Env(
        code_user_dir=Path(args.code_user_dir) if args.code_user_dir else None,
        agent_session_data_dir=Path(args.agent_session_data_dir) if args.agent_session_data_dir else None,
        copilot_home=Path(args.copilot_home) if args.copilot_home else None,
        backup_root=Path(args.backup_root) if args.backup_root else None,
        script_dir=script_dir,
    )

    if args.list_sessions:
        discovered = discover_sessions(env, mapper)
        print(f"旧工作区: {mapper.old_folder}")
        if not discovered:
            print("未发现相关会话。")
            return 0
        for sid, info in sorted(discovered.items()):
            print(f"- {sid}")
            print(f"    SDK: {info.get('sdk_session_id') or '?'}")
            print(f"    标题: {info.get('title') or '?'}")
            print(f"    来源: {', '.join(sorted(info.get('sources') or []))}")
        return 0

    if not args.session and not args.all_sessions:
        print("未指定 --session（或 --all-sessions）。以下是发现到的旧工作区相关会话：")
        discovered = discover_sessions(env, mapper)
        if not discovered:
            print("  （没有发现任何与旧工作区相关的会话）")
        for sid, info in sorted(discovered.items()):
            print(f"  - {sid}  SDK={info.get('sdk_session_id') or '?'}  {info.get('title') or ''}")
        print("\n请用 --session <ID> 指定要迁移的会话（可重复），或使用 --all-sessions。")
        return 2

    sessions = resolve_session_list(env, mapper, args.session, args.all_sessions)
    if not sessions:
        print("没有可迁移的会话。")
        return 2

    if args.verify:
        print("=" * 78)
        print("VS Code 会话迁移 · 只读校验")
        print("=" * 78)
        result = verify_migration(env, mapper, sessions)
        return 0 if not result.failed else 1

    # 预演 / 执行
    print_plan(env, mapper, sessions, applying=bool(args.apply))
    reporter = Reporter(verbose=args.verbose)

    if not args.apply:
        print()
        print("-" * 78)
        print("预演模式：仅统计将要做的修改（不会写入任何文件）。加 --apply 才会真正执行。")
        print("-" * 78)
        perform_migration(env, mapper, sessions, apply=False, reporter=reporter)
        print()
        print("预演结束。确认无误后：请完全关闭 VS Code，再在外部 PowerShell/cmd 中重新运行本命令并加上 --apply。")
        return 0

    # 真正执行
    ensure_vscode_closed(args.force)
    print()
    print("-" * 78)
    print("开始执行迁移（修改前会逐文件备份）")
    print("-" * 78)
    backup, changes = perform_migration(env, mapper, sessions, apply=True, reporter=reporter)
    assert backup is not None
    print()
    print(f"备份目录：{backup.dir}")
    print(f"（其中 manifest.json 记录了每个原文件的备份与改动；如需回滚：--restore \"{backup.dir}\"）")
    print()

    # 修改后自检
    print("=" * 78)
    print("迁移后自动校验")
    print("=" * 78)
    result = verify_migration(env, mapper, sessions)
    if result.failed:
        print()
        print("[失败] 迁移后校验未通过，请查看上面的失败项；可使用 --restore 回滚。")
        return 1
    print()
    print("迁移完成且校验通过。现在可以重新打开 VS Code：")
    print("  * 在新工作区的「聊天 / 会话」列表或 Sessions 视图中应能看到迁移过来的对话；")
    print("  * 首次打开时 Copilot SDK 会按新路径恢复该会话（工作目录已指向新路径）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
