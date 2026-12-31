"""Serial, interruptible archive queue for each friend's visible moods."""
from __future__ import annotations

import threading
import time

from qzonewatch.core.provider import ProviderError, SessionExpired, WafBlocked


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

    def run(self, client, db, rows, stop, report, limit=0, media=False, incremental=False, progress=None):
        """Archive each selected friend, retaining complete pages before pause/skip.

        A successful run stores its newest non-pinned mood as an incremental
        boundary. Feed-only data, failed pages and interrupted friends never
        advance that boundary. Skip also wakes a paused worker, which then waits
        on the next friend until resume is selected.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ValueError("每人条数须为非负整数，0 表示全部")
        rows = list(rows)
        total_friends = len(rows)
        with self._condition:
            if self._running:
                raise RuntimeError("说说抓取任务正在运行")
            self._running = True
            self._paused_skip = False
        completed = skipped = denied = failed = total = new = media_failed = 0
        blocked = False
        earliest = 0.0

        def resolve_item_target(uin: str, count: int) -> int:
            totals = getattr(client, "last_mood_total", None)
            known = totals.get(uin) if isinstance(totals, dict) else None
            if isinstance(known, int) and known >= 0:
                if limit > 0:
                    return max(count, min(limit, known)) if known > 0 else limit
                return max(count, known)
            return limit if limit > 0 else 0

        def emit_progress(
            number: int,
            uin: str,
            name: str,
            count: int,
            item_target: int,
            stage: str,
            *,
            media_done: int = 0,
            media_total: int = 0,
            finished_friend: bool = False,
        ):
            if progress is None:
                return
            if total_friends <= 0:
                pct = 100
            elif stage == "done":
                pct = 100
            else:
                done_friends = max(0, number - (0 if finished_friend else 1))
                if finished_friend:
                    frac = 0.0
                elif item_target > 0:
                    frac = min(0.95, count / item_target)
                elif count > 0:
                    frac = min(0.85, count / (count + 20.0))
                else:
                    frac = 0.05 if stage == "fetching" else 0.0
                pct = min(99, max(1, int(((done_friends + frac) / total_friends) * 100)))
            progress({
                "friend_index": number,
                "friend_total": total_friends,
                "uin": uin,
                "name": name,
                "item_done": count,
                "item_target": item_target,
                "media_done": media_done,
                "media_total": media_total,
                "stage": stage,
                "total_saved": total,
                "total_new": new,
                "completed": completed,
                "skipped": skipped,
                "denied": denied,
                "failed": failed,
                "percent": pct,
            })

        try:
            for number, row in enumerate(rows, 1):
                if stop.is_set():
                    break
                uin = str(row["uin"])
                name = str(row.get("name") or uin)
                with self._condition:
                    self._skip = False
                item_target = limit if limit > 0 else 0
                count_label = f"0/{item_target} 条" if item_target > 0 else "从最新开始"
                report(f"说说抓取 · 好友 {number}/{total_friends} · {name}（{uin}）· {count_label}")
                emit_progress(number, uin, name, 0, item_target, "fetching")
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
                        except WafBlocked:
                            raise
                        except ProviderError as exc:
                            # Retain one cooldown retry for an unclassified HTTP 501.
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
                        item_target = resolve_item_target(uin, count)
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
                            item_target = resolve_item_target(uin, count)
                            count_text = f"{count}/{item_target} 条" if item_target > 0 else f"已抓 {count} 条"
                            report(f"说说抓取 · 好友 {number}/{total_friends} · {name} · {count_text} · 总新增 {new} 条")
                            emit_progress(number, uin, name, count, item_target, "saving")
                        if media and not outcome:
                            def download(url, path):
                                if not self._gate(stop):
                                    raise InterruptedError("任务已停止或跳过")
                                return client.download(url, path)
                            media_total = len(prepared)
                            for media_idx, post in enumerate(prepared, 1):
                                if not self._gate(stop):
                                    outcome = "跳过" if self._skip else "停止"
                                    break
                                if post.get("media"):
                                    count_text = f"{count}/{item_target} 条" if item_target > 0 else f"已抓 {count} 条"
                                    report(f"说说抓取 · 好友 {number}/{total_friends} · {name} · {count_text} · 媒体 {media_idx}/{media_total}")
                                    emit_progress(
                                        number, uin, name, count, item_target, "media",
                                        media_done=media_idx, media_total=media_total,
                                    )
                                db.save(post, download)
                                if not stop.is_set() and not self._skip:
                                    missing_media[post["id"]] = db.pending_media(uin, post["id"])
                        if stop.is_set():
                            outcome = "停止"
                        count_text = f"{count}/{item_target} 条" if item_target > 0 else f"已保存 {count} 条"
                        report(f"说说抓取 · 好友 {number}/{total_friends} · {name} · {count_text} · 总新增 {new} 条")
                        emit_progress(number, uin, name, count, item_target, "saving")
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
                except WafBlocked as exc:
                    failed += 1
                    blocked = True
                    outcome = "HTTP 501 拦截，已停止"
                    db.note(uin, f"{exc}，已保存内容保留，未更新增量边界")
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
                final_count = f"{count}/{item_target} 条" if item_target > 0 else f"{count} 条"
                report(f"好友 {number}/{total_friends} · {name} · {outcome} · 已保存 {final_count}")
                emit_progress(number, uin, name, count, item_target,
                              "blocked" if blocked else "friend_done", finished_friend=not blocked)
                if blocked or stop.is_set():
                    break
            if blocked:
                remaining = total_friends - number
                pending = f" · 剩余 {remaining} 人未处理" if remaining else ""
                return (f"HTTP 501 拦截，已停止，请稍后再试{pending} · 完成 {completed} 人，"
                        f"跳过 {skipped} 人，无权限 {denied} 人，失败 {failed} 人 · "
                        f"已保存 {total} 条，新增 {new} 条，媒体失败 {media_failed} 项")
            state = "已停止" if stop.is_set() else "抓取结束"
            emit_progress(total_friends, "", "", 0, 0, "done", finished_friend=True)
            return f"{state} · 完成 {completed} 人，跳过 {skipped} 人，无权限 {denied} 人，失败 {failed} 人 · 保存 {total} 条，新增 {new} 条，媒体失败 {media_failed} 项"
        finally:
            with self._condition:
                self._running = False
                self._condition.notify_all()
