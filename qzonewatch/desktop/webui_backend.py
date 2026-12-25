"""Headless-testable controller and PyWebView JS API bridge for QZoneWatch.

Reuses all existing QZoneWatch modules (archive, provider, moods, privacy,
local_auth, session_store, avatar_cache, traceless, timeline_media) without
duplicating protocol or security logic.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import gc
import inspect
import io
import os
from pathlib import Path
import random
import shutil
import threading
import time
from typing import Any, Callable
from urllib.parse import quote

from PIL import Image

from qzonewatch.core.local_auth import LocalLoginUnavailable
from qzonewatch.desktop.timeline_media import _kind, _local, _prepare_video


DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "QZoneWatch" / "data"
STATES = ("主页", "说说", "留言板")
DEFAULT_RESTRICT_RULES = ["主页", "说说"]
RISK = "无痕请求边界：仅调用白名单数据接口，不打开对方主页、说说详情页或相册页。"


def _text(value: Any, fallback: str = "") -> str:
    return value if isinstance(value, str) else fallback


def _items(value: Any) -> list[dict]:
    if isinstance(value, dict):
        value = value.get("items", [])
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _count(value: Any) -> int | None:
    count = value.get("count") if isinstance(value, dict) else len(value) if isinstance(value, list) else None
    return count if type(count) is int and count >= 0 else None


def _comment_rows(value: Any, remark_by_uin: dict[str, str] | None = None) -> list[dict]:
    rows: list[dict] = []
    remarks = remark_by_uin or {}

    def add(items: Any, depth: int = 0):
        for item in _items(items):
            if len(rows) >= 1000:
                return
            cuin = _text(item.get("uin"))
            name = remarks.get(cuin) or _text(item.get("name")) or cuin or "空间好友"
            content = _text(item.get("text")) or _text(item.get("content"))
            if content:
                rows.append({
                    "depth": depth,
                    "name": name,
                    "text": content,
                    "time": _text(item.get("time")),
                })
            if depth < 3:
                add(item.get("replies", item.get("replys", [])), depth + 1)

    add(value)
    return rows


def _encode_qr_png(png: bytes) -> str:
    image = Image.open(io.BytesIO(png))
    factor = max(1, 320 // max(image.size))
    if factor > 1:
        image = image.resize((image.width * factor, image.height * factor), Image.Resampling.NEAREST)
    elif max(image.size) > 320:
        image.thumbnail((320, 320), Image.Resampling.NEAREST)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


class WebUIBackend:
    """Thread-safe controller exposed to PyWebView as js_api."""

    def __init__(
        self,
        *,
        data: Path = DATA,
        client_factory: Callable | None = None,
        archive_factory: Callable | None = None,
        session_backend=None,
        emit: Callable[[str, Any], None] | None = None,
        save_dialog: Callable[[str, str, str], str | None] | None = None,
        media_token: str = "",
        auto_avatars: bool = False,
    ):
        self.data = Path(data)
        self.client_factory = client_factory
        self.archive_factory = archive_factory
        if session_backend is None:
            from qzonewatch.core import session_store as session_backend
        self.sessions = session_backend
        self._emit_fn = emit
        self._save_dialog_fn = save_dialog
        self.media_token = media_token
        self.auto_avatars = bool(auto_avatars)

        self._lock = threading.RLock()
        self.client = None
        self.db = None
        self.account = ""
        self.online_account = ""
        self.busy = False
        self.busy_label = ""
        self.closed = False
        self.stop = threading.Event()
        self.status_text = "离线模式 · 请本机 QQ 授权、扫码登录或选择本地账号"
        self.save_session = True
        self.mood_queue = None
        self._mood_paused = False
        self._restore_context: str | None = None

        self._timer_enabled = False
        self._timer_minutes = 30
        self._timer_pages = 5
        self._timer_media = True
        self._timer_next_run = 0.0
        self._timer_stop = threading.Event()
        self._timer_thread: threading.Thread | None = None
        self._auto_avatar_lock = threading.Lock()
        self._auto_avatar_stop = threading.Event()
        self._auto_avatar_thread: threading.Thread | None = None
        self._auto_avatar_failed: set[tuple[str, str]] = set()
        self._activity_by_uin: dict[str, tuple[int, str]] = {}
        self._restrict_rules: list[str] = list(DEFAULT_RESTRICT_RULES)

    def _current_restrict_rules(self) -> list[str]:
        if self.db is not None and hasattr(self.db, "restrict_rules"):
            try:
                rules = self.db.restrict_rules()
                if rules:
                    self._restrict_rules = list(rules)
                    return self._restrict_rules
            except Exception:
                pass
        return list(self._restrict_rules)

    def get_restrict_rules(self) -> dict:
        return {"ok": True, "rules": self._current_restrict_rules()}

    def set_restrict_rules(self, modules: list[str]) -> dict:
        if self.busy:
            return {"ok": False, "error": "任务进行中无法修改反制规则"}
        cleaned = [m for m in STATES if isinstance(modules, (list, tuple)) and m in modules]
        if not cleaned:
            return {"ok": False, "error": "请至少勾选一项明确拒绝条件"}
        if self.db is not None and hasattr(self.db, "set_restrict_rules"):
            try:
                cleaned = self.db.set_restrict_rules(cleaned)
            except (ValueError, OSError) as exc:
                return {"ok": False, "error": str(exc)}
        self._restrict_rules = list(cleaned)
        self._set_status(f"已保存对等反制规则：{' + '.join(cleaned)} 均明确拒绝")
        self._emit("refresh", {"full": False})
        return {"ok": True, "rules": list(cleaned)}

    def set_emitter(self, fn: Callable[[str, Any], None]):
        self._emit_fn = fn

    def set_save_dialog(self, fn: Callable[[str, str, str], str | None]):
        self._save_dialog_fn = fn

    def set_media_token(self, token: str):
        self.media_token = token

    def _emit(self, event_type: str, payload: Any = None):
        fn = self._emit_fn
        if fn is not None and not self.closed:
            try:
                fn(event_type, payload)
            except Exception:
                pass

    def _set_status(self, text: str):
        self.status_text = str(text)
        self._emit("status", {
            "text": self.status_text,
            "busy": self.busy,
            "busy_label": self.busy_label,
            "mood_running": self.busy and self.mood_queue is not None,
            "mood_paused": self._mood_paused,
        })

    def _online(self) -> bool:
        return self.client is not None and bool(self.account) and self.online_account == self.account

    def _accounts(self) -> list[str]:
        if not self.data.exists():
            return []
        return sorted(
            p.name for p in self.data.glob("*")
            if p.is_dir() and p.name.isdigit() and (p / "archive.sqlite3").exists()
        )

    def _install_client(self, client, account: str):
        old = self.client
        self.client = client
        self.online_account = account
        if old is not None and old is not client:
            close = getattr(old, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass

    def _avatar_url(self, uin: str) -> str:
        if not self.account or not self.media_token or not str(uin).isdigit():
            return ""
        account_dir = self.data / self.account
        path = _local(account_dir / "avatars" / f"{uin}.png", account_dir)
        if path is None or path.stat().st_size > 2 * 1024 * 1024:
            return ""
        return f"/local/avatar?token={quote(self.media_token)}&account={quote(self.account)}&uin={quote(str(uin))}"

    def _serialize_post(self, post: dict, remark_by_uin: dict[str, str] | None = None) -> dict:
        account_dir = (self.data / self.account).resolve() if self.account else None
        remarks = remark_by_uin or {}
        entries = []
        seen: set[Path] = set()
        for value in post.get("files", []) or []:
            path = _local(value, account_dir)
            if path is not None and path not in seen:
                seen.add(path)
                kind = _kind(path)
                url = ""
                if kind == "image" and self.media_token and self.account:
                    url = f"/local/media?token={quote(self.media_token)}&account={quote(self.account)}&file={quote(str(path))}"
                entries.append({
                    "path": str(path),
                    "name": path.name,
                    "kind": kind,
                    "url": url,
                })

        total_media = max(len(entries), len(post.get("media", []) or []), len(post.get("files", []) or []))
        likes_raw = _items(post.get("likes"))
        like_names = [
            remarks.get(_text(item.get("uin"))) or _text(item.get("name")) or _text(item.get("uin")) or "空间好友"
            for item in likes_raw
        ]
        like_count = _count(post.get("likes"))
        comment_count = _count(post.get("comments"))
        comments = _comment_rows(post.get("comments"), remarks)
        uin = _text(post.get("uin"))
        remark = remarks.get(uin, "")
        raw_name = _text(post.get("name"))
        display_name = remark or raw_name or uin or "空间好友"
        nickname = raw_name if (remark and raw_name and raw_name != remark) else ""

        return {
            "id": _text(post.get("id")),
            "uin": uin,
            "name": display_name,
            "nickname": nickname,
            "avatar_url": self._avatar_url(uin),
            "time": _text(post.get("time")) or "发布时间未记录",
            "pinned": bool(post.get("pinned")),
            "text": _text(post.get("text")),
            "text_truncated": bool(post.get("text_truncated")),
            "media_items": entries,
            "missing_media": max(0, total_media - len(entries)),
            "files": [e["path"] for e in entries],
            "like_count": like_count,
            "like_names": like_names,
            "comment_count": comment_count,
            "comments": comments,
        }

    def _build_state(
        self,
        *,
        query: str = "",
        only_star: bool = False,
        only_archived: bool = False,
        kpi_filter: str = "all",
        group_filter: str = "",
        author_uin: str = "",
        page: int = 1,
        page_size: int = 10,
        include_posts: bool = True,
    ) -> dict:
        query = str(query or "").strip()
        group_filter = str(group_filter or "").strip()
        author_uin = str(author_uin or "").strip()
        if author_uin and not author_uin.isdigit():
            author_uin = ""
        page = max(1, int(page or 1))
        page_size = max(1, min(50, int(page_size or 10)))

        all_friends = self.db.friends("") if self.db else []
        remark_by_uin = {str(r["uin"]): str(r["name"]) for r in all_friends if r.get("name")}
        group_counts: dict[str, int] = {}
        ungrouped_count = 0
        for row in all_friends:
            gname = str(row.get("group_name") or "").strip()
            if gname:
                group_counts[gname] = group_counts.get(gname, 0) + 1
            else:
                ungrouped_count += 1
        group_choices: list[dict] = [{"value": "", "label": "全部分组", "count": len(all_friends)}]
        for gname, cnt in sorted(group_counts.items(), key=lambda pair: (-pair[1], pair[0])):
            group_choices.append({"value": gname, "label": gname, "count": cnt})
        if ungrouped_count and group_counts:
            group_choices.append({"value": "__ungrouped__", "label": "未分组", "count": ungrouped_count})
        all_posts = self.db.posts() if (self.db and include_posts) else []
        if include_posts:
            activity: dict[str, tuple[int, str]] = {}
            for post in all_posts:
                puin = str(post.get("uin", ""))
                count, latest = activity.get(puin, (0, ""))
                activity[puin] = (count + 1, max(latest, str(post.get("time", ""))))
            self._activity_by_uin = activity
        else:
            activity = self._activity_by_uin

        rules = self._current_restrict_rules()
        friends_filtered = self.db.friends(query) if self.db else []
        if only_star:
            friends_filtered = [r for r in friends_filtered if r.get("star")]
        if group_filter == "__ungrouped__":
            friends_filtered = [r for r in friends_filtered if not str(r.get("group_name") or "").strip()]
        elif group_filter:
            friends_filtered = [r for r in friends_filtered if str(r.get("group_name") or "").strip() == group_filter]
        if kpi_filter == "accessible":
            friends_filtered = [r for r in friends_filtered if all(r.get(s) in ("开放", "空") for s in STATES)]
        elif kpi_filter == "restricted":
            friends_filtered = [r for r in friends_filtered if any(r.get(s) == "拒绝" for s in STATES)]
            friends_filtered.sort(
                key=lambda r: (
                    0 if all(r.get(s) == "拒绝" for s in rules) else 1,
                    0 if r.get("star") else 1,
                    r.get("name", ""),
                    r.get("uin", ""),
                )
            )
        elif kpi_filter == "pending":
            friends_filtered = [
                r for r in friends_filtered
                if any(r.get(s) in ("未知", "待检测", "未检测", None, "") for s in STATES)
            ]

        enriched_friends = []
        for row in friends_filtered:
            item = dict(row)
            count, latest = activity.get(item["uin"], (0, ""))
            if only_archived and count <= 0:
                continue
            item["archived_posts"] = count
            item["last_post_time"] = latest
            item["avatar_url"] = self._avatar_url(item["uin"])
            item["all_denied"] = all(item.get(s) == "拒绝" for s in STATES)
            item["restrict_eligible"] = all(item.get(s) == "拒绝" for s in rules)
            enriched_friends.append(item)

        events = self.db.events() if self.db else []
        filtered_events = events
        if query:
            q_cf = query.casefold()
            filtered_events = [r for r in events if q_cf in " ".join(str(v) for v in r.values()).casefold()]

        posts_payload: list[dict] = []
        total_posts = 0
        total_pages = 1
        author_choices: list[dict] = [{"label": "全部好友", "uin": "", "count": len(all_posts)}]
        if include_posts:
            author_names: dict[str, str] = {}
            author_counts: dict[str, int] = {}
            for post in all_posts:
                puin = str(post.get("uin", ""))
                if puin.isdigit():
                    author_names[puin] = remark_by_uin.get(puin) or str(post.get("name") or puin)
                    author_counts[puin] = author_counts.get(puin, 0) + 1
            if author_uin and author_uin not in author_names:
                author_names[author_uin] = remark_by_uin.get(author_uin) or author_uin
                author_counts[author_uin] = 0
            for puin, name in sorted(author_names.items(), key=lambda pair: (pair[1], pair[0])):
                author_choices.append({"label": f"{name}（{puin}）", "name": name, "uin": puin, "count": author_counts.get(puin, 0)})

            if author_uin:
                author_posts = self.db.posts(uin=author_uin) if self.db else []
                if query and query != author_uin:
                    q_cf = query.casefold()
                    author_remark = remark_by_uin.get(author_uin, "").casefold()
                    if q_cf in author_remark:
                        post_rows = author_posts
                    else:
                        post_rows = [
                            p for p in author_posts
                            if q_cf in " ".join((
                                str(p.get("uin", "")),
                                author_remark,
                                str(p.get("name", "")),
                                str(p.get("text", "")),
                                str(p.get("time", "")),
                            )).casefold()
                        ]
                else:
                    post_rows = author_posts
            elif query and self.db:
                q_cf = query.casefold()
                post_rows = [
                    p for p in all_posts
                    if q_cf in " ".join((
                        str(p.get("uin", "")),
                        remark_by_uin.get(str(p.get("uin", "")), ""),
                        str(p.get("name", "")),
                        str(p.get("text", "")),
                        str(p.get("time", "")),
                    )).casefold()
                ]
            else:
                post_rows = all_posts if self.db else []

            total_posts = len(post_rows)
            total_pages = max(1, (total_posts + page_size - 1) // page_size)
            page = min(page, total_pages)
            start = (page - 1) * page_size
            posts_payload = [self._serialize_post(p, remark_by_uin) for p in post_rows[start:start + page_size]]

        stats = {
            "friends": len(all_friends),
            "accessible": sum(all(row.get(s) in ("开放", "空") for s in STATES) for row in all_friends),
            "restricted": sum(any(row.get(s) == "拒绝" for s in STATES) for row in all_friends),
            "pending": sum(any(row.get(s) in ("未知", "待检测", "未检测", None, "") for s in STATES) for row in all_friends),
            "posts": len(all_posts) if include_posts else (self.db.stats()["posts"] if self.db else 0),
            "events": len(events),
        }

        has_session = bool(self.account and self.sessions.has(self.data, self.account))
        timer_remaining = max(0, int(self._timer_next_run - time.monotonic())) if self._timer_enabled else 0

        return {
            "accounts": self._accounts(),
            "account": self.account,
            "account_avatar_url": self._avatar_url(self.account) if self.account else "",
            "online": self._online(),
            "has_saved_session": has_session,
            "save_session": self.save_session,
            "busy": self.busy,
            "busy_label": self.busy_label,
            "mood_running": self.busy and self.mood_queue is not None,
            "mood_paused": self._mood_paused,
            "status": self.status_text,
            "timer": {
                "enabled": self._timer_enabled,
                "minutes": self._timer_minutes,
                "pages": self._timer_pages,
                "media": self._timer_media,
                "remaining_seconds": timer_remaining,
            },
            "stats": stats,
            "restrict_rules": list(rules),
            "group_choices": group_choices,
            "friends": enriched_friends,
            "posts": posts_payload,
            "posts_total": total_posts,
            "posts_page": page,
            "posts_total_pages": total_pages,
            "author_choices": author_choices,
            "events": filtered_events[:500],
            "events_total": len(filtered_events),
        }

    # ------------------------------------------------------------------
    # JS API Methods
    # ------------------------------------------------------------------
    def bootstrap(self) -> dict:
        return self._build_state()

    def restore_last_if_idle(self) -> dict:
        if self.closed or self.busy or self.account:
            return {"started": False}
        try:
            account = self.sessions.last_account(self.data)
            if account and str(account).isdigit():
                return self.open_account(str(account), restore=True)
        except (OSError, ValueError):
            self._set_status("保存的登录状态无法读取，请重新授权或扫码")
        return {"started": False}

    def get_state(
        self,
        query: str = "",
        only_star: bool = False,
        kpi_filter: str = "all",
        author_uin: str = "",
        page: int = 1,
        page_size: int = 10,
        only_archived: bool = False,
        group_filter: str = "",
    ) -> dict:
        return self._build_state(
            query=query,
            only_star=bool(only_star),
            only_archived=bool(only_archived),
            kpi_filter=str(kpi_filter or "all"),
            group_filter=str(group_filter or ""),
            author_uin=str(author_uin or ""),
            page=int(page or 1),
            page_size=int(page_size or 10),
        )

    def set_save_session(self, enabled: bool) -> dict:
        if self.busy:
            return {"ok": False, "error": "任务进行中无法修改"}
        self.save_session = bool(enabled)
        return {"ok": True, "save_session": self.save_session}

    def open_account(self, account: str, restore: bool = True, *, _internal: bool = False) -> dict:
        if self.busy and not _internal:
            return {"ok": False, "error": "任务正在运行，请先停止"}
        account = str(account or "").strip()
        if not account.isdigit():
            return {"ok": False, "error": "无效的本地账号"}
        if self.archive_factory is None:
            from qzonewatch.core.archive import Archive
            self.archive_factory = Archive
        same_account = account == self.account and self.db is not None
        if not same_account:
            old_db = self.db
            self.db = self.archive_factory(self.data, account)
            if old_db is not None and hasattr(old_db, "close"):
                try:
                    old_db.close()
                except Exception:
                    pass
        self.account = account
        self._cancel_timer()
        self._stop_auto_avatars(wait=False)
        self._set_status(f"本地账号 {account} · " + ("已登录" if self._online() else "离线浏览"))
        self._emit("refresh", {"account": account})
        self._schedule_auto_avatars()
        if restore and not self._online() and self.sessions.has(self.data, account):
            self.restore_session()
        return {"ok": True, "state": self._build_state()}

    def _start(self, label: str, work: Callable, on_done: Callable | None = None, *, task_account: str | None = None) -> bool:
        with self._lock:
            if self.busy or self.closed:
                return False
            if task_account is None:
                task_account = self.account
            self.busy = True
            self.busy_label = label
            self.stop = threading.Event()
            stop = self.stop
        self._set_status(label)
        self._emit("busy", {"busy": True, "label": label})

        def run():
            result = None
            error = None
            try:
                result = work(stop)
            except Exception as exc:
                # Never leak exception text (may contain URLs or cookies).
                error = type(exc).__name__
            cancelled = stop.is_set()
            try:
                self._emit("qr_close", {})
                if cancelled:
                    self._set_status("任务已停止 · 已保存的结果保留")
                elif error == "SessionExpired" and task_account:
                    if self.online_account == task_account:
                        self.online_account = ""
                        self._cancel_timer()
                    self._set_status("登录已过期，请重新本机授权或扫码")
                    self._emit("notice", {"message": "当前账号 CK 已失效，请重新本机授权或扫码登录"})
                    if self.account == task_account:
                        try:
                            self.sessions.forget(self.data, task_account)
                        except OSError:
                            pass
                elif error:
                    self._set_status(f"任务失败（{error}）· 本地已保存数据仍可浏览")
                elif on_done is not None:
                    on_done(result)
                else:
                    self._set_status(str(result or "任务完成"))

                if self.mood_queue is not None:
                    self.mood_queue = None
                    self._mood_paused = False
                    self._emit("mood_done", {"status": self.status_text})

                if self._restore_context is not None:
                    if error and error != "SessionExpired" and not cancelled and self.account == self._restore_context:
                        if self.online_account == self._restore_context:
                            self.online_account = ""
                        self._set_status("保存的登录状态暂时无法验证 · 可重试恢复或重新授权")
                    self._restore_context = None
            finally:
                with self._lock:
                    self.busy = False
                    self.busy_label = ""
                self._emit("busy", {"busy": False, "label": ""})
                self._emit("refresh", {"full": True})

        threading.Thread(target=run, daemon=True, name="qzone-webui-task").start()
        return True

    def _persist_login(self, client, account: str, save_session: bool, saved_state: dict):
        if save_session:
            try:
                self.sessions.save(client, self.data)
            except Exception:
                pass
            else:
                saved_state["saved"] = True
        else:
            try:
                self.sessions.forget(self.data, str(account))
            except Exception:
                pass
            else:
                saved_state["cleared"] = True

    @staticmethod
    def _login_suffix(save_session: bool, saved_state: dict) -> str:
        if save_session:
            return " · 登录状态已加密保存" if saved_state["saved"] else " · 登录状态保存失败，退出后需重新登录"
        if saved_state["cleared"]:
            return " · 本次未保存，已清除该账号旧登录状态"
        return " · 本次未保存，旧登录状态清除失败，请稍后手动处理"

    def _finish_login(
        self,
        client,
        account: str,
        previous_account: str,
        save_session: bool,
        saved_state: dict,
        success_label: str = "登录成功",
        invalid_message: str = "登录未完成，请重试",
    ):
        if not str(account).isdigit():
            self._set_status(invalid_message)
            return
        self._install_client(client, str(account))
        self.open_account(str(account), restore=False, _internal=True)
        if previous_account == self.account:
            msg = success_label + " · 已保留筛选与选择，可继续检测或抓取"
        else:
            msg = success_label + " · 请更新好友名单并选择操作对象"
        self._set_status(msg + self._login_suffix(save_session, saved_state))
        self._emit("login_success", {"account": self.account, "message": self.status_text})

    def login_qr(self) -> dict:
        if self.busy:
            return {"ok": False, "error": "已有任务正在运行"}
        previous_account = self.account
        if self.client_factory is None:
            from qzonewatch.core.provider import Client
            self.client_factory = Client
        client = self.client_factory()
        save_session = bool(self.save_session)
        saved_state = {"saved": False, "cleared": False}

        def show_qr(png: bytes):
            if self.stop.is_set():
                return
            try:
                data_uri = _encode_qr_png(png)
            except Exception:
                self._set_status("二维码生成失败，请停止后重试")
                return
            self._emit("qr", {"data_uri": data_uri})

        def work(stop):
            account = client.login(show_qr, stop)
            if not stop.is_set():
                self._persist_login(client, account, save_session, saved_state)
            return account

        def done(account):
            self._finish_login(client, account, previous_account, save_session, saved_state,
                               success_label="扫码登录成功", invalid_message="扫码未完成，请重试")

        started = self._start("等待手机 QQ 扫码确认", work, done, task_account="")
        return {"ok": started}

    def login_local(self) -> dict:
        if self.busy:
            return {"ok": False, "error": "已有任务正在运行"}
        previous_account = self.account
        if self.client_factory is None:
            from qzonewatch.core.provider import Client
            self.client_factory = Client
        client = self.client_factory()
        save_session = bool(self.save_session)
        saved_state = {"saved": False, "cleared": False}
        preferred = previous_account

        def work(stop):
            try:
                account = client.local_login(stop, preferred_uin=preferred)
            except LocalLoginUnavailable as exc:
                return {"error": str(exc)}
            if not stop.is_set():
                self._persist_login(client, account, save_session, saved_state)
            return {"account": account}

        def done(result):
            if "error" in result:
                self._set_status(result["error"])
                self._emit("notice", {"title": "本机 QQ 授权", "message": result["error"], "level": "warn"})
                return
            self._finish_login(client, result["account"], previous_account, save_session, saved_state,
                               success_label="本机 QQ 授权成功", invalid_message="本机 QQ 授权未完成，请重试")

        started = self._start("正在读取本机 QQ 登录状态", work, done, task_account="")
        return {"ok": started}

    def restore_session(self) -> dict:
        if self.busy or not self.account:
            return {"ok": False, "error": "当前无法恢复会话"}
        account = self.account
        if not self.sessions.has(self.data, account):
            self._set_status("当前账号没有保存的登录状态，请授权或扫码登录")
            return {"ok": False, "error": "未找到已保存的登录状态"}
        if self.client_factory is None:
            from qzonewatch.core.provider import Client
            self.client_factory = Client
        client = self.client_factory()
        self._restore_context = account

        def work(stop):
            return self.sessions.restore(client, self.data, account, stop)

        def done(restored):
            if str(restored) != account or self.account != account:
                self._set_status("保存的账号与当前账号不符，请重新授权或扫码")
                return
            self._install_client(client, account)
            self._set_status("已恢复保存的登录状态 · 可以执行无痕检测或抓取")

        started = self._start("正在验证已保存的登录状态", work, done)
        return {"ok": started}

    def verify_session(self) -> dict:
        if self.busy:
            return {"ok": False, "error": "任务正在运行，请先停止后再检测"}
        if not self.account:
            return {"ok": False, "error": "请先选择或登录本地账号"}
        if not self._online():
            if self.sessions.has(self.data, self.account):
                return self.restore_session()
            return {"ok": False, "error": "当前离线且无已保存会话，请先授权或扫码登录"}

        client = self.client
        account = self.account

        def work(stop):
            friends = client.friends()
            if stop.is_set():
                return None
            try:
                modules = client.probe(account, stop=stop)
            except TypeError:
                modules = client.probe(account)
            return {"friends_count": len(friends or {}), "modules": dict(modules or {})}

        def done(result):
            if not isinstance(result, dict):
                return
            modules = result.get("modules") or {}
            ok_modules = [m for m in STATES if modules.get(m) and modules.get(m) != "未知"]
            unknown_modules = [m for m in STATES if m not in ok_modules]
            if len(ok_modules) == len(STATES):
                if self.save_session and self._online():
                    try:
                        self.sessions.save(client, self.data)
                    except OSError:
                        pass
                msg = "CK 有效 · 好友接口与三项权限探测通道均正常"
            elif ok_modules:
                msg = f"CK 有效 · {'/'.join(ok_modules)} 探测正常，{'/'.join(unknown_modules)} 返回未知（可能轻微限频）"
            else:
                msg = "CK 登录态仍有效，但三项探测接口均返回未知（疑似限频），建议切到「稳健」档位稍后再测"
            self._set_status(msg)
            self._emit("notice", {"message": msg})

        started = self._start("正在检测当前账号 CK 与探测通道有效性", work, done)
        return {"ok": started}

    def forget_session(self) -> dict:
        if self.busy or not self.account:
            return {"ok": False, "error": "当前无法退出登录"}
        try:
            self.sessions.forget(self.data, self.account)
        except OSError:
            self._set_status("登录状态清除失败，请检查本地文件权限")
            return {"ok": False, "error": "清除失败"}
        self.cancel_task()
        self._cancel_timer()
        self.online_account = ""
        if self.client is not None:
            close = getattr(self.client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        self.client = None
        self._set_status("已退出并清除本机保存的登录状态 · 本地归档保留")
        self._emit("refresh", {"full": True})
        return {"ok": True}

    def remove_account(self, account: str = "", delete_archive: bool = False) -> dict:
        if self.busy:
            return {"ok": False, "error": "任务正在运行，请先停止后再移除账号"}
        target = str(account or self.account or "").strip()
        if not target or not target.isdigit():
            return {"ok": False, "error": "未找到可移除的有效本地账号"}

        try:
            self.sessions.forget(self.data, target)
        except OSError:
            self._set_status("登录状态清除失败，请检查本地文件权限")
            return {"ok": False, "error": "登录状态清除失败，请检查本地文件权限"}

        if target == self.online_account or target == self.account:
            self._cancel_timer()
            if self.online_account == target:
                self.online_account = ""
                if self.client is not None:
                    close = getattr(self.client, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            pass
                    self.client = None

        if not delete_archive:
            self._set_status(f"已清除账号 {target} 的登录信息 · 本地归档已保留")
            self._emit("refresh", {"full": True})
            return {"ok": True, "removed": target, "deleted_archive": False, "state": self._build_state()}

        data_root = self.data.resolve()
        target_dir = (self.data / target).resolve()
        if target_dir == data_root or not target_dir.is_relative_to(data_root):
            return {"ok": False, "error": "无效的账号目录路径"}

        if target == self.account and self.db is not None:
            self._stop_auto_avatars(wait=True)
            old_db = self.db
            self.db = None
            close_db = getattr(old_db, "close", None)
            if callable(close_db):
                try:
                    close_db()
                except Exception:
                    pass
            gc.collect()

        if target_dir.exists():
            try:
                shutil.rmtree(target_dir)
            except OSError:
                # Re-open if this was the active account so UI remains consistent.
                if target == self.account and (target_dir / "archive.sqlite3").exists():
                    self.open_account(target, False, _internal=True)
                self._set_status(f"账号 {target} 的本地文件正被占用，无法删除")
                return {"ok": False, "error": "账号目录正被其他程序占用，请关闭后再试"}

        remaining = self._accounts()
        if target == self.account:
            if remaining:
                self.account = ""
                self.open_account(remaining[0], False, _internal=True)
                self._set_status(f"已彻底移除账号 {target} · 已切换到本地账号 {remaining[0]}")
            else:
                self.account = ""
                self.db = None
                self._set_status(f"已彻底移除账号 {target} · 当前尚无本地账号")
        else:
            self._set_status(f"已彻底移除账号 {target} 的登录信息与本地归档")

        self._emit("refresh", {"full": True})
        return {"ok": True, "removed": target, "deleted_archive": True, "state": self._build_state()}

    def sync_friends(self) -> dict:
        if not self._online() or self.busy:
            return {"ok": False, "error": "请先在线登录后再更新好友名单"}
        client, db = self.client, self.db

        def work(stop):
            friends = client.friends()
            if stop.is_set():
                return "已停止"
            groups = getattr(client, "friend_groups", None)
            db.sync(friends, groups=groups)
            group_count = len({v for v in (groups or {}).values() if v})
            if group_count:
                return f"好友名单已更新 · 共 {len(friends)} 位好友，{group_count} 个分组"
            return f"好友名单已更新 · 共 {len(friends)} 位好友"

        def done(summary):
            if summary:
                self._set_status(str(summary))
            self._schedule_auto_avatars()

        return {"ok": self._start("正在更新好友名单", work, done)}

    def _rows_by_uins(self, uins: list[str] | None) -> list[dict]:
        if not self.db:
            return []
        all_rows = self.db.friends("")
        if not uins:
            return []
        wanted = {str(u) for u in uins}
        by_uin = {r["uin"]: r for r in all_rows}
        return [by_uin[u] for u in uins if str(u) in by_uin and str(u) in wanted]

    def probe_friends(
        self,
        uins: list[str],
        delay: float = 0.8,
        concurrency: int = 2,
        auto_restrict: bool = False,
    ) -> dict:
        if self.busy:
            return {"ok": False, "error": "已有任务正在运行"}
        if not self._online():
            return {"ok": False, "need_login": True, "error": "请先登录当前账号再执行检测"}
        rows = self._rows_by_uins(uins)
        if not rows:
            return {"ok": False, "error": "请先选择至少一位好友"}
        try:
            delay_s = max(0.3, min(120.0, float(delay)))
            workers = max(1, min(4, int(concurrency)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "并发需为 1–4，间隔需在 0.3–120 秒之间"}

        client, db, account = self.client, self.db, self.account
        before = len(db.events())
        auto_mode = bool(auto_restrict)
        rules = self._current_restrict_rules()

        try:
            supports_parallel = "parallel" in inspect.signature(client.probe).parameters
        except (TypeError, ValueError):
            supports_parallel = False

        def work(stop):
            from qzonewatch.core.provider import Cancelled, SessionExpired
            total = len(rows)
            started_at = time.monotonic()
            state_lock = threading.Lock()
            pace_lock = threading.Lock()
            next_launch = 0.0
            effective_delay = delay_s
            done_count = 0
            consecutive_unknown = 0
            throttled_hits = 0
            rate_limited_abort = False
            denied_targets: list[dict] = []
            fatal_error: list[BaseException] = []

            def run_probe_call(uin: str):
                if supports_parallel:
                    return client.probe(uin, stop=stop, parallel=True)
                return client.probe(uin, stop=stop)

            def probe_one(row: dict):
                nonlocal next_launch, effective_delay, done_count, consecutive_unknown, throttled_hits, rate_limited_abort
                if stop.is_set() or fatal_error or rate_limited_abort:
                    return
                with pace_lock:
                    now = time.monotonic()
                    wait_for = next_launch - now
                    jitter = random.uniform(0.85, 1.2)
                    next_launch = max(now, next_launch) + effective_delay * jitter
                if wait_for > 0 and stop.wait(wait_for):
                    return
                if stop.is_set() or fatal_error or rate_limited_abort:
                    return
                try:
                    states = run_probe_call(row["uin"])
                    # Brief single retry if all three endpoints transiently returned unknown.
                    if all(states.get(k) == "未知" for k in STATES) and not stop.is_set():
                        if not stop.wait(1.2):
                            states = run_probe_call(row["uin"])
                except Cancelled:
                    return
                except SessionExpired as exc:
                    with state_lock:
                        if not fatal_error:
                            fatal_error.append(exc)
                    stop.set()
                    return

                if stop.is_set() or rate_limited_abort:
                    return

                all_unknown = all(states.get(k) == "未知" for k in STATES)
                has_known_prev = any(row.get(k) in ("开放", "空", "拒绝") for k in STATES)
                cooldown = 0.0
                trip_fuse = False
                with state_lock:
                    if all_unknown:
                        consecutive_unknown += 1
                        if consecutive_unknown >= 3:
                            trip_fuse = True
                            rate_limited_abort = True
                        elif consecutive_unknown >= 2:
                            throttled_hits += 1
                            cooldown = 3.0
                    else:
                        consecutive_unknown = 0

                if trip_fuse:
                    self._emit("notice", {
                        "title": "接口限流保护已触发",
                        "message": "连续 3 位好友全部返回未知，已自动中止本次检测并保留原有状态，请等待 3–5 分钟后再复查",
                        "level": "warn",
                    })
                    return

                # Preserve existing known state if a transient all-unknown wave occurs.
                if not (all_unknown and has_known_prev):
                    db.record(row["uin"], states)

                with state_lock:
                    done_count += 1
                    current_done = done_count
                    if all(states.get(k) == "拒绝" for k in rules):
                        updated = dict(row)
                        updated.update(states)
                        denied_targets.append(updated)

                if cooldown > 0:
                    with pace_lock:
                        effective_delay = min(5.0, effective_delay + 0.6)
                        next_launch = max(next_launch, time.monotonic() + cooldown)

                elapsed = max(0.05, time.monotonic() - started_at)
                speed = current_done / elapsed
                eta = int(round((total - current_done) / speed)) if speed > 0 and current_done < total else 0
                pct = int(round(current_done * 100 / total))
                suffix = " · 触发限流已自动减速" if cooldown > 0 else ""
                status_msg = (
                    f"检测 {current_done}/{total} ({pct}%) · {row['name']}"
                    f" · {speed:.1f} 人/秒" + (f" · 剩 {eta}s" if eta > 0 else "") + suffix
                )
                self._set_status(status_msg)
                self._emit("detection", {
                    "account": account,
                    "uin": row["uin"],
                    "done": current_done,
                    "total": total,
                    "percent": pct,
                    "speed": round(speed, 1),
                    "eta": eta,
                })
                if cooldown > 0:
                    stop.wait(cooldown)

            worker_count = min(workers, total)
            with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="qzone-probe") as pool:
                futures = [pool.submit(probe_one, row) for row in rows]
                for fut in as_completed(futures):
                    fut.result()

            if fatal_error:
                raise fatal_error[0]

            # Optional post-scan automatic counter-restriction for all 3-denied friends.
            restrict_summary = ""
            if auto_mode and not stop.is_set() and not rate_limited_abort and denied_targets:
                from qzonewatch.core.privacy import reciprocate
                # Preserve original list order and deduplicate by uin.
                order = {r["uin"]: idx for idx, r in enumerate(rows)}
                unique_targets = list({t["uin"]: t for t in denied_targets}.values())
                unique_targets.sort(key=lambda r: order.get(r["uin"], 0))
                self._set_status(f"检测完成，3 秒后自动对 {len(unique_targets)} 位明确拒绝好友执行对等反制")
                if not stop.wait(3.0):
                    r_done = 0
                    r_ok = 0
                    r_stop_reason = ""
                    fatal_tokens = (
                        "所有人可见",
                        "未能确认本人空间的访问范围",
                        "未能完整读取本人空间禁访名单",
                        "当前登录凭据无效",
                        "当前登录账号发生变化",
                    )
                    for idx, target in enumerate(unique_targets, 1):
                        if stop.is_set():
                            break
                        self._set_status(f"自动对等反制 {idx}/{len(unique_targets)} · {target['name']}")
                        states = {k: target[k] for k in STATES}
                        outcome = reciprocate(client, target["uin"], states, stop, required_modules=rules)
                        if outcome:
                            db.note(target["uin"], outcome)
                            if "已核实" in outcome or "已在本人空间限制名单" in outcome:
                                r_ok += 1
                        self._emit("detection", {
                            "account": account,
                            "uin": target["uin"],
                            "done": idx,
                            "total": len(unique_targets),
                            "percent": int(round(idx * 100 / len(unique_targets))),
                        })
                        r_done += 1
                        if outcome and any(tok in outcome for tok in fatal_tokens):
                            r_stop_reason = outcome
                            self._emit("notice", {"title": "自动对等反制已停止", "message": outcome, "level": "warn"})
                            break
                        if idx < len(unique_targets) and stop.wait(2.0):
                            break
                    if r_stop_reason:
                        restrict_summary = f" · 自动反制中止（{r_stop_reason}）"
                    else:
                        restrict_summary = f" · 自动反制已处理 {r_done}/{len(unique_targets)} 位（生效/已在名单 {r_ok} 位）"

            elapsed = max(0.05, time.monotonic() - started_at)
            return done_count, max(0, len(db.events()) - before), elapsed, throttled_hits, rate_limited_abort, restrict_summary

        def done(result):
            count, changes, elapsed, throttled, aborted, restrict_summary = result
            rate = count / elapsed if elapsed > 0 else 0.0
            if aborted:
                self._set_status(
                    f"检测已触发限流保护中止 · 已完成 {count} 位 · 原有状态已保护，请等待几分钟后复查"
                )
                return
            extra = " · 期间触发限流已自动降速" if throttled else ""
            msg = (
                f"检测完成 · {count} 位好友 · 用时 {elapsed:.1f}s（{rate:.1f} 人/秒）· 新增 {changes} 条变化"
                f"{extra}{restrict_summary}"
            )
            self._set_status(msg)
            if restrict_summary:
                self._emit("notice", {"title": "检测与自动反制完成", "message": msg, "level": "info"})

        label = (
            f"安全并发检测已启动（{workers} 并发 · 间隔 {delay_s:g}s · 完成后自动对等反制）"
            if auto_mode
            else f"安全并发检测已启动（{workers} 并发 · 间隔 {delay_s:g}s）"
        )
        return {"ok": self._start(label, work, done)}

    def toggle_star(self, uins: list[str]) -> dict:
        if not self.db or self.busy:
            return {"ok": False, "error": "当前无法修改关注状态"}
        rows = self._rows_by_uins(uins)
        for row in rows:
            self.db.star(row["uin"], not bool(row.get("star")))
        self._emit("refresh", {"full": False})
        return {"ok": True, "count": len(rows)}

    def get_restriction_candidates(self, uins: list[str]) -> dict:
        if not self._online():
            return {"ok": False, "need_login": True, "error": "请先登录当前账号"}
        rules = self._current_restrict_rules()
        rows = self._rows_by_uins(uins)
        eligible = [dict(row) for row in rows if all(row.get(k) == "拒绝" for k in rules)]
        return {"ok": True, "account": self.account, "rules": rules, "candidates": eligible}

    def apply_restrictions(self, uins: list[str]) -> dict:
        if self.busy:
            return {"ok": False, "error": "已有任务正在运行"}
        if not self._online():
            return {"ok": False, "need_login": True, "error": "请先登录当前账号"}
        rules = self._current_restrict_rules()
        rows = [dict(row) for row in self._rows_by_uins(uins) if all(row.get(k) == "拒绝" for k in rules)]
        if not rows:
            rule_text = "、".join(rules)
            return {"ok": False, "error": f"没有满足当前规则（{rule_text}均明确拒绝）的好友"}

        client, db, account = self.client, self.db, self.account

        def work(stop):
            from qzonewatch.core.privacy import reciprocate
            count = 0
            for row in rows:
                if stop.is_set():
                    break
                self._set_status(f"空间访问限制 {count + 1}/{len(rows)} · {row['name']}（{row['uin']}）")
                states = {k: row[k] for k in STATES}
                outcome = reciprocate(client, row["uin"], states, stop, required_modules=rules)
                if outcome:
                    db.note(row["uin"], outcome)
                    self._set_status(f"{row['name']} · {outcome}")
                self._emit("detection", {"account": account, "uin": row["uin"]})
                count += 1
                fatal_prefixes = (
                    "所有人可见",
                    "未能确认本人空间的访问范围",
                    "未能完整读取本人空间禁访名单",
                    "当前登录凭据无效",
                    "当前登录账号发生变化",
                )
                if outcome and (any(token in outcome for token in fatal_prefixes) or len(rows) == 1):
                    if any(token in outcome for token in fatal_prefixes):
                        self._emit("notice", {"title": "对等限制已停止", "message": outcome, "level": "warn"})
                    return f"{row['name']} · {outcome}"
                if count < len(rows) and stop.wait(2):
                    break
            return f"空间限制处理结束 · 已处理 {count}/{len(rows)} 位，请在变化历史查看结果"

        return {"ok": self._start("正在执行空间访问限制", work)}

    def start_moods(self, uins: list[str], mode: str = "recent", limit: int = 10, media: bool = True) -> dict:
        if not self._online() or self.busy:
            return {"ok": False, "error": "请先在线登录并确保没有运行中的任务"}
        rows = self._rows_by_uins(uins)
        if not rows:
            return {"ok": False, "error": "请先选择至少一位好友"}
        limit_val = 0
        if mode == "recent":
            try:
                limit_val = int(limit)
                if not 1 <= limit_val <= 1_000_000:
                    raise ValueError
            except (TypeError, ValueError):
                return {"ok": False, "error": "条数需在 1 到 1000000 之间"}
        from qzonewatch.core.moods import MoodQueue
        runner = self.mood_queue = MoodQueue()
        self._mood_paused = False
        client, db = self.client, self.db
        selected = [dict(r) for r in rows]

        def report(message: str):
            self._set_status(message)
            self._emit("mood_status", {"text": message, "paused": self._mood_paused})

        def on_progress(info: dict):
            self._emit("mood_progress", info)
            if isinstance(info.get("percent"), int):
                self._emit("detection", {"percent": info["percent"]})

        started = self._start(
            "正在抓取好友说说",
            lambda stop: runner.run(
                client, db, selected, stop, report,
                limit=limit_val, media=bool(media), incremental=(mode == "incremental"),
                progress=on_progress,
            ),
        )
        if not started:
            self.mood_queue = None
        return {"ok": started}

    def pause_moods(self) -> dict:
        if self.mood_queue is None or not self.busy:
            return {"ok": False}
        self._mood_paused = not self._mood_paused
        if self._mood_paused:
            self.mood_queue.pause()
            text = "已请求暂停 · 等待当前页保存完毕"
        else:
            self.mood_queue.resume()
            text = "继续抓取好友说说"
        self._set_status(text)
        self._emit("mood_status", {"text": text, "paused": self._mood_paused})
        return {"ok": True, "paused": self._mood_paused, "text": text}

    def skip_moods(self) -> dict:
        if self.mood_queue is None or not self.busy:
            return {"ok": False}
        accepted = self.mood_queue.skip()
        if self._mood_paused and not accepted:
            text = "已暂停，继续后将读取下一位好友"
        else:
            text = "当前页保存后转下一人" + (" · 已暂停，点击继续后读取" if self._mood_paused else "")
        self._set_status(text)
        self._emit("mood_status", {"text": text, "paused": self._mood_paused})
        return {"ok": True, "text": text}

    def archive_now(self, pages: int = 5, media: bool = True, scheduled: bool = False) -> dict:
        if not self._online() or self.busy:
            return {"ok": False, "error": "请先在线登录并确保没有运行中的任务"}
        try:
            page_count = max(1, min(100, int(pages)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "归档页数需在 1 到 100 之间"}
        save_media = bool(media)
        client, db = self.client, self.db

        def work(stop):
            total = new = 0

            def download_unless_cancelled(url, path):
                if stop.is_set():
                    raise InterruptedError("任务已停止")
                return client.download(url, path)

            for page in range(page_count):
                if stop.is_set():
                    break
                self._set_status(f"正在归档个人中心动态 · 第 {page + 1}/{page_count} 页")
                posts = client.feed(page)
                if not posts:
                    break
                for post in posts:
                    if stop.is_set():
                        break
                    new += bool(db.save(post, download_unless_cancelled if save_media else None))
                    total += 1
                if page + 1 < page_count and stop.wait(3):
                    break
            return f"归档完成 · 读取 {total} 条，新增 {new} 条；历史归档已保留"

        def done(summary):
            if summary:
                self._set_status(str(summary))
            self._schedule_auto_avatars()

        return {"ok": self._start("正在归档个人中心动态", work, done)}

    def toggle_timer(self, enabled: bool, minutes: int = 30, pages: int = 5, media: bool = True) -> dict:
        if not enabled:
            self._cancel_timer()
            self._set_status("定时归档已关闭")
            return {"ok": True, "enabled": False}
        if not self._online() or self.busy:
            return {"ok": False, "error": "请先在线登录并等待当前任务结束"}
        try:
            mins = int(minutes)
            pgs = int(pages)
            if not (10 <= mins <= 1440 and 1 <= pgs <= 100):
                raise ValueError
        except (TypeError, ValueError):
            return {"ok": False, "error": "定时间隔需为 10–1440 分钟，页数为 1–100 页"}

        self._cancel_timer()
        self._timer_enabled = True
        self._timer_minutes = mins
        self._timer_pages = pgs
        self._timer_media = bool(media)
        self._timer_next_run = time.monotonic() + mins * 60
        self._timer_stop = threading.Event()
        stop_ev = self._timer_stop

        def loop():
            while not stop_ev.wait(1.0):
                if self.closed or not self._timer_enabled:
                    break
                if not self._online():
                    self._timer_enabled = False
                    self._emit("refresh", {"full": False})
                    break
                if time.monotonic() >= self._timer_next_run and not self.busy:
                    self.archive_now(pages=self._timer_pages, media=self._timer_media, scheduled=True)
                    self._timer_next_run = time.monotonic() + self._timer_minutes * 60

        self._timer_thread = threading.Thread(target=loop, daemon=True, name="qzone-timer")
        self._timer_thread.start()
        self._set_status(f"定时归档已开启 · 每 {mins} 分钟运行一次（仅程序运行时生效）")
        return {"ok": True, "enabled": True, "minutes": mins}

    def _cancel_timer(self):
        self._timer_enabled = False
        self._timer_stop.set()

    def _stop_auto_avatars(self, wait: bool = False):
        with self._auto_avatar_lock:
            self._auto_avatar_stop.set()
            thread = self._auto_avatar_thread
        if wait and thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)

    def _schedule_auto_avatars(self, extra_uins: list[str] | None = None):
        if not self.auto_avatars or self.closed or not self.account or self.db is None:
            return
        account = self.account
        directory = self.data / account
        raw_uins: list[str] = [account]
        try:
            raw_uins.extend(str(r["uin"]) for r in self.db.friends(""))
        except Exception:
            pass
        if extra_uins:
            raw_uins.extend(str(u) for u in extra_uins)
        candidates = list(dict.fromkeys(u for u in raw_uins if u.isdigit()))
        pending: list[str] = []
        for uin in candidates:
            if (account, uin) in self._auto_avatar_failed:
                continue
            existing = _local(directory / "avatars" / f"{uin}.png", directory)
            if existing is None or _kind(existing) != "image":
                pending.append(uin)
        if not pending:
            return

        with self._auto_avatar_lock:
            if self._auto_avatar_thread is not None and self._auto_avatar_thread.is_alive():
                self._auto_avatar_stop.set()
            stop_ev = threading.Event()
            self._auto_avatar_stop = stop_ev

            def run():
                from qzonewatch.core.avatar_cache import cache_avatar
                saved = 0
                workers = min(4, len(pending))

                def fetch_one(target_uin: str) -> tuple[str, bool]:
                    if stop_ev.is_set() or self.closed or self.account != account:
                        return target_uin, False
                    try:
                        return target_uin, bool(cache_avatar(target_uin, directory, stop_ev))
                    except Exception:
                        return target_uin, False

                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(fetch_one, u) for u in pending]
                    for fut in as_completed(futures):
                        if stop_ev.is_set() or self.closed or self.account != account:
                            break
                        try:
                            uin_done, ok = fut.result()
                        except Exception:
                            continue
                        if ok:
                            saved += 1
                            if saved == 1 or saved % 6 == 0:
                                self._emit("refresh", {"full": False})
                        else:
                            self._auto_avatar_failed.add((account, uin_done))
                if saved > 0 and not self.closed and self.account == account:
                    self._emit("refresh", {"full": False})

            t = threading.Thread(target=run, daemon=True, name="qzone-auto-avatars")
            self._auto_avatar_thread = t
            t.start()

    def cache_avatars(self, uins: list[str] | None = None, force: bool = False) -> dict:
        if self.busy or not self.db or not self.account:
            return {"ok": False, "error": "当前无法提取头像"}
        raw_uins = [self.account] + [str(u) for u in (uins or [])]
        if not uins:
            raw_uins.extend(str(r["uin"]) for r in self.db.friends(""))
        authors = list(dict.fromkeys(u for u in raw_uins if u.isdigit()))
        if not authors:
            return {"ok": False, "error": "当前列表没有可提取的头像"}
        from qzonewatch.core.avatar_cache import cache_avatar
        directory = self.data / self.account
        force_refresh = bool(force)

        def work(stop):
            pending: list[str] = []
            skipped = 0
            for uin in authors:
                existing = _local(directory / "avatars" / f"{uin}.png", directory)
                if not force_refresh and existing is not None and _kind(existing) == "image":
                    skipped += 1
                else:
                    pending.append(uin)
            if not pending:
                return f"头像已是最新 · 本地已有 {skipped} 个头像"

            saved = failed = done_count = 0
            total = len(pending)
            lock = threading.Lock()
            workers = min(4, total)

            def fetch_one(target_uin: str) -> bool:
                if stop.is_set():
                    return False
                return bool(cache_avatar(target_uin, directory, stop))

            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {pool.submit(fetch_one, u): u for u in pending}
                for fut in as_completed(future_map):
                    if stop.is_set():
                        break
                    ok = False
                    try:
                        ok = bool(fut.result())
                    except Exception:
                        ok = False
                    with lock:
                        done_count += 1
                        if ok:
                            saved += 1
                        else:
                            failed += 1
                        pct = int(done_count * 100 / total)
                        self._set_status(f"无凭据提取公开头像 · {done_count}/{total}（已保存 {saved}）")
                        self._emit("detection", {"percent": pct})
                        if done_count % 8 == 0 or done_count == total:
                            self._emit("refresh", {"full": False})
            return f"头像提取完成 · 新增 {saved} 个，已有 {skipped} 个，失败 {failed} 个"

        return {"ok": self._start("正在提取本人与好友公开头像", work)}

    def cancel_task(self) -> dict:
        if not self.busy:
            return {"ok": False}
        self.stop.set()
        self._emit("qr_close", {})
        self._set_status("正在停止，等待当前请求结束")
        return {"ok": True}

    def open_local_video(self, path_str: str) -> dict:
        if not self.account:
            return {"ok": False, "error": "未选择本地账号"}
        account_dir = (self.data / self.account).resolve()
        try:
            playable = _prepare_video(path_str, account_dir)
            os.startfile(str(playable))
            return {"ok": True}
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc) or "无法打开本地视频"}

    def open_post_media_dir(self, files: list[str]) -> dict:
        if not self.account or not files:
            return {"ok": False, "error": "该动态暂无已下载媒体"}
        base = (self.data / self.account).resolve()
        for value in files:
            path = _local(value, base)
            if path is not None:
                try:
                    os.startfile(str(path.parent))
                    return {"ok": True}
                except OSError:
                    return {"ok": False, "error": "无法打开本地媒体目录"}
        return {"ok": False, "error": "找不到该动态的本地媒体文件"}

    def export_csv(self, tab: str = "friends", query: str = "", only_star: bool = False,
                   kpi_filter: str = "all", author_uin: str = "", group_filter: str = "") -> dict:
        if not self.db:
            return {"ok": False, "error": "请先打开本地账号"}
        tab_map = {"friends": "好友权限", "posts": "动态归档", "events": "变化历史"}
        if tab not in tab_map:
            return {"ok": False, "error": "未知的导出视图"}

        if tab == "friends":
            rows = self.db.friends(query)
            if only_star:
                rows = [r for r in rows if r.get("star")]
            group_filter = str(group_filter or "").strip()
            if group_filter == "__ungrouped__":
                rows = [r for r in rows if not str(r.get("group_name") or "").strip()]
            elif group_filter:
                rows = [r for r in rows if str(r.get("group_name") or "").strip() == group_filter]
            if kpi_filter == "accessible":
                rows = [r for r in rows if all(r.get(s) in ("开放", "空") for s in STATES)]
            elif kpi_filter == "restricted":
                rows = [r for r in rows if any(r.get(s) == "拒绝" for s in STATES)]
            elif kpi_filter == "pending":
                rows = [r for r in rows if any(r.get(s) in ("未知", "待检测", "未检测", None, "") for s in STATES)]
        elif tab == "posts":
            if author_uin and str(author_uin).isdigit():
                rows = self.db.posts(query=query if query != author_uin else "", uin=str(author_uin))
            else:
                rows = self.db.posts(query)
        else:
            rows = self.db.events()
            if query:
                q_cf = query.casefold()
                rows = [r for r in rows if q_cf in " ".join(str(v) for v in r.values()).casefold()]

        if not rows:
            return {"ok": False, "error": "当前列表没有可导出的数据"}

        initial_dir = str(self.db.export_dir())
        default_name = f"{tab_map[tab]}.csv"
        if self._save_dialog_fn is None:
            return {"ok": False, "error": "当前窗口不支持保存对话框"}
        target = self._save_dialog_fn("导出当前列表", initial_dir, default_name)
        if not target:
            return {"ok": False, "cancelled": True}

        from qzonewatch.core.archive import export
        try:
            export(Path(target), rows)
            self.db.remember_export(Path(target))
        except OSError:
            return {"ok": False, "error": "文件无法写入，请检查路径或关闭占用程序"}
        self._set_status(f"已导出 {len(rows)} 条记录到 CSV，可用 Excel 直接打开")
        return {"ok": True, "path": str(target), "count": len(rows)}

    def open_export_dir(self) -> dict:
        if not self.db:
            return {"ok": False, "error": "请先打开本地账号"}
        try:
            folder = Path(self.db.export_dir())
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
            return {"ok": True, "path": str(folder)}
        except OSError:
            return {"ok": False, "error": "目录无法打开，请检查路径与权限"}

    def shutdown(self):
        self.closed = True
        self.stop.set()
        self._cancel_timer()
        self._stop_auto_avatars(wait=True)
        if self.client is not None:
            close = getattr(self.client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        if self.db is not None and hasattr(self.db, "close"):
            try:
                self.db.close()
            except Exception:
                pass
