"""Local, account-isolated QQ Space archive. No network requests originate here."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit


MODULES = ("主页", "说说", "留言板")
DEFAULT_RESTRICT_RULES = ("主页", "说说")
STATES = {"开放", "拒绝", "空", "未知"}


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _qq(value):
    value = str(value)
    if not re.fullmatch(r"[0-9]{1,20}", value):
        raise ValueError("QQ 号须为数字")
    return value


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _file_present(value):
    try:
        path = Path(value) if value else None
        return path is not None and path.is_file() and path.stat().st_size > 0
    except (OSError, ValueError):
        return False


def _accessible(state):
    return state in {"开放", "空"}


def _status(states):
    values = [states.get(k) for k in MODULES]
    if not any(values):
        return "待检测"
    if all(v == "拒绝" for v in values):
        return "拒绝访问"
    if any(v in (None, "未知") for v in values):
        return "待复查"
    if "拒绝" in values:
        return "部分开放"
    return "正常开放"


class Archive:
    def __init__(self, root: Path, account: str):
        self.account = _qq(account)
        self.root = Path(root).expanduser().resolve() / self.account
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "archive.sqlite3"
        self._lock = threading.RLock()
        self._media_lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._db.row_factory = sqlite3.Row
        with self._db:
            self._db.executescript("""
                PRAGMA journal_mode=WAL;
                PRAGMA foreign_keys=ON;
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS friends(
                    uin TEXT PRIMARY KEY, name TEXT NOT NULL, star INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1, states TEXT NOT NULL DEFAULT '{}',
                    baseline TEXT NOT NULL DEFAULT '{}', time TEXT NOT NULL DEFAULT '',
                    group_name TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS posts(
                    uin TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(uin,id));
                CREATE TABLE IF NOT EXISTS media(
                    uin TEXT NOT NULL, postid TEXT NOT NULL, url TEXT NOT NULL,
                    file TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(uin,postid,url));
                CREATE TABLE IF NOT EXISTS events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL,
                    uin TEXT NOT NULL, name TEXT NOT NULL, event TEXT NOT NULL);
            """)
            cols = {r["name"] for r in self._db.execute("PRAGMA table_info(friends)")}
            if "group_name" not in cols:
                self._db.execute("ALTER TABLE friends ADD COLUMN group_name TEXT NOT NULL DEFAULT ''")

    def close(self):
        with self._lock:
            self._db.close()

    def _event(self, uin, name, event):
        self._db.execute("INSERT INTO events(time,uin,name,event) VALUES(?,?,?,?)",
                         (_now(), uin, name, event))

    def sync(self, friends: dict[str, str], groups: Mapping[str, str] | None = None):
        if not isinstance(friends, Mapping) or not friends:
            raise ValueError("好友名单为空，未更新已有名单，请检查登录和接口返回")
        snapshot = {_qq(k): str(v) for k, v in friends.items()}
        group_map = {_qq(k): str(v or "").strip() for k, v in groups.items()} if isinstance(groups, Mapping) else None
        with self._lock, self._db:
            initialized = self._db.execute("SELECT value FROM meta WHERE key='synced'").fetchone()
            old = {r["uin"]: r for r in self._db.execute("SELECT * FROM friends WHERE active=1")}
            for uin, name in snapshot.items():
                existing = self._db.execute("SELECT active FROM friends WHERE uin=?", (uin,)).fetchone()
                if group_map is not None:
                    gname = group_map.get(uin, "")
                    self._db.execute(
                        "INSERT INTO friends(uin,name,group_name) VALUES(?,?,?) ON CONFLICT(uin) "
                        "DO UPDATE SET name=excluded.name,group_name=excluded.group_name,active=1",
                        (uin, name, gname),
                    )
                else:
                    self._db.execute("INSERT INTO friends(uin,name) VALUES(?,?) ON CONFLICT(uin) "
                                     "DO UPDATE SET name=excluded.name,active=1", (uin, name))
                if initialized and uin not in old:
                    self._event(uin, name, "重新出现在好友名单中" if existing else "新出现在好友名单中")
            for uin in old.keys() - snapshot.keys():
                self._db.execute("UPDATE friends SET active=0 WHERE uin=?", (uin,))
                self._event(uin, old[uin]["name"], "从好友名单中消失，请复核好友关系")
            self._db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('synced',?)", (_now(),))

    def record(self, uin, states):
        uin = _qq(uin)
        if not states or any(k not in MODULES or v not in STATES for k, v in states.items()):
            raise ValueError("权限状态不符合约定")
        with self._lock, self._db:
            self._db.execute("INSERT OR IGNORE INTO friends(uin,name) VALUES(?,?)", (uin, uin))
            row = self._db.execute("SELECT * FROM friends WHERE uin=?", (uin,)).fetchone()
            current = json.loads(row["states"])
            baseline = json.loads(row["baseline"])
            for module, state in states.items():
                old = baseline.get(module)
                current[module] = state
                if state == "未知":
                    continue
                if old is not None and _accessible(old) != _accessible(state):
                    before = "可访问" if _accessible(old) else "拒绝访问"
                    after = "可访问" if _accessible(state) else "拒绝访问"
                    self._event(uin, row["name"], f"{module}由{before}变为{after}")
                baseline[module] = state
            self._db.execute("UPDATE friends SET states=?,baseline=?,time=? WHERE uin=?",
                             (_json(current), _json(baseline), _now(), uin))

    def star(self, uin, value):
        with self._lock, self._db:
            self._db.execute("UPDATE friends SET star=? WHERE uin=?", (int(bool(value)), _qq(uin)))

    def note(self, uin, message):
        uin = _qq(uin)
        with self._lock, self._db:
            row = self._db.execute("SELECT name FROM friends WHERE uin=?", (uin,)).fetchone()
            self._event(uin, row["name"] if row else uin, str(message))

    def export_dir(self):
        """Return the account's last successful export folder, or its archive folder."""
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key='export_dir'").fetchone()
        if row:
            try:
                folder = Path(row["value"])
                if folder.is_dir():
                    return folder
            except (OSError, ValueError):
                pass
        return self.root

    def remember_export(self, path):
        path = Path(path).expanduser().resolve()
        if not path.is_file():
            raise ValueError("导出文件不存在，未记录目录")
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('export_dir',?)",
                             (str(path.parent),))

    def restrict_rules(self) -> list[str]:
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key='restrict_rules'").fetchone()
        if row:
            try:
                parsed = json.loads(row["value"])
                if isinstance(parsed, list):
                    cleaned = [m for m in MODULES if m in parsed]
                    if cleaned:
                        return cleaned
            except (ValueError, TypeError):
                pass
        return list(DEFAULT_RESTRICT_RULES)

    def set_restrict_rules(self, modules) -> list[str]:
        if not isinstance(modules, (list, tuple, set)):
            raise ValueError("反制规则格式无效")
        cleaned = [m for m in MODULES if m in modules]
        if not cleaned:
            raise ValueError("请至少勾选一项明确拒绝条件")
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO meta(key,value) VALUES('restrict_rules',?)",
                (_json(cleaned),),
            )
        return cleaned

    def mood_boundary(self, uin):
        with self._lock:
            row = self._db.execute("SELECT value FROM meta WHERE key=?", ("mood_boundary:" + _qq(uin),)).fetchone()
            return row["value"] if row else ""

    def remember_mood_boundary(self, uin, postid):
        if not isinstance(postid, str) or not postid:
            raise ValueError("说说边界 ID 无效")
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                             ("mood_boundary:" + _qq(uin), postid))

    def pending_media(self, uin, postid):
        """Count this post's current media URLs without a valid local file."""
        with self._lock:
            row = self._db.execute("SELECT payload FROM posts WHERE uin=? AND id=?",
                                   (_qq(uin), str(postid))).fetchone()
            if row is None:
                raise ValueError("说说尚未保存，无法核对媒体")
            expected = set(json.loads(row["payload"]).get("media", []))
            files = {item["url"]: item["file"] for item in self._db.execute(
                "SELECT url,file FROM media WHERE uin=? AND postid=?", (_qq(uin), str(postid)))}
            return sum(not _file_present(files.get(url)) for url in expected)

    def save(self, post, download=None):
        payload = dict(post)
        uin = _qq(payload["uin"])
        postid = str(payload["id"])
        if not postid:
            raise ValueError("动态 ID 不能为空")
        payload["uin"], payload["id"] = uin, postid
        payload.setdefault("name", uin)
        payload.setdefault("time", "")
        payload.setdefault("text", "")
        payload.setdefault("comments", [])
        payload.setdefault("likes", [])
        media = list(dict.fromkeys(str(v) for v in payload.get("media", []) if v))
        payload["media"] = media
        encoded = _json(payload)
        # Publish metadata before network work so local readers can refresh immediately.
        with self._lock, self._db:
            existing = self._db.execute("SELECT 1 FROM posts WHERE uin=? AND id=?", (uin, postid)).fetchone()
            self._db.execute("INSERT INTO posts(uin,id,payload) VALUES(?,?,?) ON CONFLICT(uin,id) "
                             "DO UPDATE SET payload=excluded.payload", (uin, postid, encoded))
            for url in media:
                self._db.execute("INSERT OR IGNORE INTO media(uin,postid,url) VALUES(?,?,?)", (uin, postid, url))
        if download is None:
            return existing is None
        # Only download workers serialize here. Database reads and writes use a separate lock.
        with self._media_lock:
            with self._lock:
                pending = self._db.execute("SELECT * FROM media WHERE uin=? AND postid=?", (uin, postid)).fetchall()
            for item in pending:
                if _file_present(item["file"]):
                    continue
                suffix = Path(urlsplit(item["url"]).path).suffix.lower()
                if suffix not in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov", ".mp3", ".m4a"}:
                    suffix = ".bin"
                digest = hashlib.sha256((uin + "\0" + postid + "\0" + item["url"]).encode()).hexdigest()
                folder = self.root / "media" / uin
                folder.mkdir(parents=True, exist_ok=True)
                target = folder / (digest + suffix)
                temporary = target.with_suffix(target.suffix + ".part")
                succeeded = False
                try:
                    download(item["url"], temporary)
                    if not temporary.is_file() or temporary.stat().st_size == 0:
                        raise OSError("媒体下载未产生有效文件")
                    temporary.replace(target)
                    succeeded = True
                except Exception:
                    # Details may contain private signed URLs or credentials and stay out of events.
                    temporary.unlink(missing_ok=True)
                with self._lock, self._db:
                    self._db.execute("UPDATE media SET file=?,attempts=attempts+1 WHERE uin=? AND postid=? AND url=?",
                                     (str(target) if succeeded else "", uin, postid, item["url"]))
            return existing is None

    def friends(self, query=""):
        with self._lock:
            rows = self._db.execute("SELECT * FROM friends WHERE active=1 ORDER BY star DESC,name,uin").fetchall()
            result = []
            for row in rows:
                item = dict(row)
                states = json.loads(item.pop("states"))
                item.pop("baseline")
                item.update({k: states.get(k, "未检测") for k in MODULES})
                item["star"] = bool(item["star"])
                item["group_name"] = str(item.get("group_name") or "")
                item["status"] = _status(states)
                haystack = item["uin"] + " " + item["name"] + " " + item["group_name"] + " " + item["status"]
                if str(query).casefold() in haystack.casefold():
                    result.append(item)
            return result

    def posts(self, query="", uin=""):
        with self._lock:
            sql = "SELECT * FROM posts"
            args = ()
            if uin:
                sql += " WHERE uin=?"
                args = (_qq(uin),)
            result = []
            for row in self._db.execute(sql, args).fetchall():
                item = json.loads(row["payload"])
                if str(query).casefold() not in " ".join(str(item.get(k, "")) for k in ("uin", "name", "text", "time")).casefold():
                    continue
                item["files"] = [m["file"] for m in self._db.execute(
                    "SELECT file FROM media WHERE uin=? AND postid=? AND file!='' ORDER BY rowid", (row["uin"], row["id"]))
                    if _file_present(m["file"])]
                result.append(item)
            return sorted(result, key=lambda p: (p.get("time", ""), p["id"]), reverse=True)

    def events(self):
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT time,uin,name,event FROM events ORDER BY id DESC")]

    def stats(self):
        with self._lock:
            friends = self.friends()
            media = self._db.execute("SELECT file FROM media").fetchall()
            media_count = sum(_file_present(r["file"]) for r in media)
            return {"friends": len(friends), "starred": sum(f["star"] for f in friends),
                    "restricted": sum(f["status"] in {"拒绝访问", "部分开放"} for f in friends),
                    "pending": sum(f["status"] in {"待复查", "待检测"} for f in friends),
                    "posts": self._db.execute("SELECT count(*) FROM posts").fetchone()[0],
                    "media": media_count, "media_pending": len(media) - media_count,
                    "events": self._db.execute("SELECT count(*) FROM events").fetchone()[0]}


def export(path, rows):
    """Write UTF-8 BOM CSV with Excel formula injection neutralization."""
    rows = list(rows)
    fields = list(dict.fromkeys(k for row in rows for k in row))

    def cell(value):
        if value is None:
            return ""
        value = _json(value) if isinstance(value, (list, dict, tuple)) else str(value)
        if value.lstrip(" \t\r\n\ufeff").startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
            value = "'" + value
        return value

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        if fields:
            writer.writerow([cell(k) for k in fields])
            writer.writerows([[cell(row.get(k)) for k in fields] for row in rows])
