"""Serial, interruptible archive queue for each friend's visible moods."""
from __future__ import annotations

import threading
import time

from qzonewatch.core.provider import ProviderError, SessionExpired


class MoodQueue:
    def __init__(self, delay=2.0):
        self._condition = threading.Condition()
        self._paused = False
        self._paused_skip = False
        self._skip = False
        self._running = False
        self._delay = max(0.0, float(delay))

    def pause(self):
        with self._condition:
            self._paused = True
            self._condition.notify_all()

    def resume(self):
        with self._condition:
            self._paused = False
            self._paused_skip = False
            self._condition.notify_all()

    def skip(self):
        with self._condition:
            if not self._running:
                return False
            # A paused queue moves to the next friend without requesting it.
            # Ignore repeated clicks until resume so they don't silently skip
            # friends that were never visited.
            if self._paused:
                if self._paused_skip:
                    return False
                self._paused_skip = True
            self._skip = True
            self._condition.notify_all()
            return True

    def _gate(self, stop, earliest=0.0):
        with self._condition:
            while not stop.is_set() and not self._skip:
                remaining = earliest - time.monotonic()
                if not self._paused and remaining <= 0:
                    return True
                self._condition.wait(min(0.1, remaining) if not self._paused and remaining > 0 else 0.1)
            return False

    def run(self, client, db, rows, stop, report, limit=0, media=False, incremental=False):
        """Archive each selected friend, retaining complete pages before pause/skip.

        A successful run stores its newest non-pinned mood as an incremental
        boundary. Feed-only data, failed pages and interrupted friends never
        advance that boundary. Skip also wakes a paused worker, which then waits
        on the next friend until resume is selected.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ValueError("每人条数须为非负整数，0 表示全部")
        rows = list(rows)
        with self._condition:
            if self._running:
                raise RuntimeError("说说抓取任务正在运行")
            self._running = True
            self._paused_skip = False
        completed = skipped = denied = failed = total = new = media_failed = 0
        earliest = 0.0
        try:
            for number, row in enumerate(rows, 1):
                if stop.is_set():
                    break
                uin = str(row["uin"])
                name = str(row.get("name") or uin)
                with self._condition:
                    self._skip = False
                report(f"说说抓取 {number}/{len(rows)} · {name}（{uin}）· 从最新开始")
                boundary = db.mood_boundary(uin) if incremental else ""
                newest = ""
                seen = set()
                missing_media = {}
                count = position = 0
                outcome = ""
                try:
                    while True:
                        if not self._gate(stop, earliest):
                            outcome = "跳过" if self._skip else "停止"
                            break
                        request_num = min(20, limit - count) if limit else 20
                        try:
                            posts, more = client.mood_page(uin, position, request_num)
                        except ProviderError as exc:
                            # Single cooldown retry when Tencent WAF briefly returns HTTP 501.
                            if "501" in str(exc) and not stop.is_set() and not stop.wait(3.0):
                                posts, more = client.mood_page(uin, position, request_num)
                            else:
                                raise
                        finally:
                            earliest = time.monotonic() + self._delay
                        if stop.is_set():
                            outcome = "停止"
                            break
                        if not isinstance(posts, list) or type(more) is not bool:
                            raise ProviderError("说说分页格式无效")
                        if not posts and more:
                            raise ProviderError("空页仍有后续内容，未标记抓取完成")
                        added = 0
                        boundary_found = False
                        prepared = []
                        for post in posts:
                            if stop.is_set():
                                outcome = "停止"
                                break
                            if (not isinstance(post, dict) or str(post.get("uin")) != uin
                                    or not isinstance(post.get("id"), str) or not post["id"]):
                                raise ProviderError("说说条目缺少有效作者或 ID")
                            identifier = post["id"]
                            if not post.get("pinned"):
                                if not newest:
                                    newest = identifier
                                if boundary and identifier == boundary:
                                    boundary_found = True
                                    break
                            if identifier in seen:
                                continue
                            seen.add(identifier)
                            if limit and count >= limit:
                                break
                            new += bool(db.save(post))
                            prepared.append(post)
                            count += 1
                            total += 1
                            added += 1
                        if media and not outcome:
                            def download(url, path):
                                if not self._gate(stop):
                                    raise InterruptedError("任务已停止或跳过")
                                return client.download(url, path)
                            for post in prepared:
                                if not self._gate(stop):
                                    outcome = "跳过" if self._skip else "停止"
                                    break
                                db.save(post, download)
                                if not stop.is_set() and not self._skip:
                                    missing_media[post["id"]] = db.pending_media(uin, post["id"])
                        if stop.is_set():
                            outcome = "停止"
                        report(f"说说抓取 {number}/{len(rows)} · {name} · 已保存 {count} 条 · 总新增 {new} 条")
                        if outcome:
                            break
                        if self._skip:
                            outcome = "跳过"
                            break
                        if boundary_found or not more or (limit and count >= limit):
                            outcome = "完成"
                            break
                        if not added:
                            raise ProviderError("分页重复，已停止当前好友以避免反复请求")
                        # The service counts hidden slots in the requested page.
                        position += request_num
                except SessionExpired:
                    db.note(uin, "说说抓取因登录失效中止，已保存内容保留")
                    raise
                except PermissionError:
                    denied += 1
                    outcome = "无权限"
                    db.note(uin, "说说抓取遇到不可访问或封存内容，已保存部分保留")
                except ProviderError as exc:
                    failed += 1
                    outcome = "失败"
                    reason = str(exc).strip()
                    safe = reason and "http://" not in reason.lower() and "https://" not in reason.lower() and "cookie" not in reason.lower()
                    detail = f"（{reason}）" if safe else ""
                    db.note(uin, f"说说抓取未完成，接口或保存异常{detail}，已保存部分保留")
                except (ValueError, TypeError, OSError):
                    failed += 1
                    outcome = "失败"
                    db.note(uin, "说说抓取未完成，接口或保存异常，已保存部分保留")
                if outcome == "完成" and any(missing_media.values()):
                    failed += 1
                    missing = sum(missing_media.values())
                    media_failed += missing
                    outcome = f"媒体未完成 {missing} 项"
                    db.note(uin, f"说说正文已保存，媒体下载失败或文件无效 {missing} 项，未更新增量边界，下次可重试")
                elif outcome == "完成":
                    completed += 1
                    if newest:
                        db.remember_mood_boundary(uin, newest)
                elif outcome == "跳过":
                    skipped += 1
                report(f"{name} · {outcome} · 已保存 {count} 条")
                if stop.is_set():
                    break
            state = "已停止" if stop.is_set() else "抓取结束"
            return f"{state} · 完成 {completed} 人，跳过 {skipped} 人，无权限 {denied} 人，失败 {failed} 人 · 保存 {total} 条，新增 {new} 条，媒体失败 {media_failed} 项"
        finally:
            with self._condition:
                self._running = False
                self._condition.notify_all()
