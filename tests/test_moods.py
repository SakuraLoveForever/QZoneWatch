import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from qzonewatch.core.archive import Archive
from qzonewatch.core.moods import MoodQueue
from qzonewatch.core.provider import ProviderError, SessionExpired, WafBlocked


def post(identifier, uin="20001", **values):
    return {"uin": uin, "id": uin + ":" + identifier, "name": "好友",
            "time": "2026-12-23 12:00:00", "text": identifier, "media": [], **values}


class MoodQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Archive(Path(self.temp.name), "10001")
        self.queue = MoodQueue(delay=0)
        self.stop = threading.Event()
        self.messages = []
        self.client = SimpleNamespace(mood_page=Mock(), download=Mock())
        self.rows = [{"uin": "20001", "name": "甲"}, {"uin": "20002", "name": "乙"}]
        self.worker = None

    def tearDown(self):
        self.stop.set()
        self.queue.resume()
        if self.worker:
            self.worker.join(3)
            self.assertFalse(self.worker.is_alive())
        self.db.close()
        self.temp.cleanup()

    def run_queue(self, **options):
        return self.queue.run(self.client, self.db, self.rows, self.stop, self.messages.append, **options)

    def start(self, report=None, **options):
        self.result, self.errors = [], []
        def work():
            try:
                self.result.append(self.queue.run(self.client, self.db, self.rows, self.stop,
                                                 report or self.messages.append, **options))
            except Exception as error:
                self.errors.append(error)
        self.worker = threading.Thread(target=work)
        self.worker.start()

    def test_default_all_uses_requested_page_slots_and_advances_people(self):
        self.client.mood_page.side_effect = [([post("new"), post("middle")], True),
                                            ([post("old")], False),
                                            ([post("other", "20002")], False)]
        result = self.run_queue()
        self.assertEqual(self.client.mood_page.call_args_list,
                         [(("20001", 0, 20),), (("20001", 20, 20),), (("20002", 0, 20),)])
        self.assertEqual(len(self.db.posts()), 4)
        self.assertIn("完成 2 人", result)
        self.assertEqual(self.db.mood_boundary("20001"), "20001:new")

    def test_recent_limit_moves_to_next_friend(self):
        self.client.mood_page.side_effect = [([post("1"), post("2"), post("3")], True),
                                            ([post("1", "20002"), post("2", "20002")], True)]
        result = self.run_queue(limit=2)
        self.assertEqual([c.args for c in self.client.mood_page.call_args_list],
                         [("20001", 0, 2), ("20002", 0, 2)])
        self.assertEqual(len(self.db.posts()), 4)
        self.assertIn("完成 2 人", result)

    def test_repeated_page_and_empty_more_are_incomplete(self):
        self.client.mood_page.side_effect = [([post("1")], True), ([post("1")], True), ([], True)]
        result = self.run_queue()
        self.assertIn("失败 2 人", result)
        self.assertEqual(self.db.mood_boundary("20001"), "")
        self.assertEqual(len(self.db.posts()), 1)
        self.assertEqual(len(self.db.events()), 2)

    def test_permission_failure_are_distinct_and_expired_session_stops(self):
        self.client.mood_page.side_effect = [PermissionError("private"), ProviderError("bad")]
        result = self.run_queue()
        self.assertIn("无权限 1 人，失败 1 人", result)
        self.client.mood_page.reset_mock()
        self.client.mood_page.side_effect = SessionExpired("expired")
        with self.assertRaises(SessionExpired):
            self.run_queue()
        self.assertEqual(self.client.mood_page.call_count, 1)

    def test_waf_block_stops_without_retry_or_requests_for_later_friends(self):
        self.client.mood_page.side_effect = WafBlocked()
        progress = []
        with patch.object(self.stop, "wait", return_value=False) as wait:
            result = self.run_queue(progress=progress.append)
        self.client.mood_page.assert_called_once_with("20001", 0, 20)
        wait.assert_not_called()
        self.assertIn("HTTP 501 拦截，已停止，请稍后再试", result)
        self.assertIn("剩余 1 人未处理", result)
        self.assertIn("已保存 0 条", result)
        self.assertIn("完成 0 人", result)
        self.assertIn("失败 1 人", result)
        self.assertEqual(progress[-1]["stage"], "blocked")
        self.assertLess(progress[-1]["percent"], 100)
        self.assertFalse(any(item["stage"] == "done" for item in progress))
        self.assertFalse(self.queue._running)

    def test_waf_after_a_saved_page_preserves_posts_history_and_boundaries(self):
        self.db.save(post("old"))
        self.db.note("20001", "已有历史")
        self.db.remember_mood_boundary("20001", "20001:old")
        self.db.remember_mood_boundary("20002", "20002:old")
        self.client.mood_page.side_effect = [([post("fresh")], True), WafBlocked()]
        progress = []
        result = self.run_queue(incremental=True, progress=progress.append)
        self.assertEqual([call.args for call in self.client.mood_page.call_args_list],
                         [("20001", 0, 20), ("20001", 20, 20)])
        self.assertEqual({item["id"] for item in self.db.posts()}, {"20001:old", "20001:fresh"})
        self.assertEqual(self.db.mood_boundary("20001"), "20001:old")
        self.assertEqual(self.db.mood_boundary("20002"), "20002:old")
        events = [item["event"] for item in self.db.events()]
        self.assertIn("已有历史", events)
        self.assertTrue(any("HTTP 501" in event and "拦截" in event for event in events))
        self.assertIn("已保存 1 条", result)
        self.assertIn("剩余 1 人未处理", result)
        self.assertEqual(progress[-1]["total_saved"], 1)
        self.assertEqual(progress[-1]["item_done"], 1)
        self.assertEqual(progress[-1]["completed"], 0)
        self.assertLess(progress[-1]["percent"], 100)

    def test_waf_on_last_friend_retains_completed_friends_without_full_progress(self):
        self.client.mood_page.side_effect = [([post("first")], False), WafBlocked()]
        progress = []
        result = self.run_queue(progress=progress.append)
        self.assertEqual(self.client.mood_page.call_count, 2)
        self.assertIn("完成 1 人", result)
        self.assertIn("已保存 1 条", result)
        self.assertNotIn("剩余", result)
        self.assertEqual(self.db.mood_boundary("20001"), "20001:first")
        self.assertEqual(self.db.mood_boundary("20002"), "")
        self.assertEqual(progress[-1]["completed"], 1)
        self.assertLess(progress[-1]["percent"], 100)

    def test_unclassified_501_keeps_one_retry_and_continues_the_queue(self):
        error = ProviderError("接口请求未成功（HTTP 501）")
        self.client.mood_page.side_effect = [error, error, ([post("other", "20002")], False)]
        with patch.object(self.stop, "wait", return_value=False) as wait:
            result = self.run_queue()
        wait.assert_called_once_with(3.0)
        self.assertEqual([call.args[0] for call in self.client.mood_page.call_args_list],
                         ["20001", "20001", "20002"])
        self.assertIn("完成 1 人", result)
        self.assertIn("失败 1 人", result)
        self.assertNotIn("拦截", result)
        self.assertEqual(self.db.mood_boundary("20002"), "20002:other")

    def test_unclassified_501_retry_can_complete_normally(self):
        self.client.mood_page.side_effect = [ProviderError("HTTP 501"), ([post("first")], False),
                                            ([post("other", "20002")], False)]
        progress = []
        with patch.object(self.stop, "wait", return_value=False) as wait:
            result = self.run_queue(progress=progress.append)
        wait.assert_called_once_with(3.0)
        self.assertEqual(self.client.mood_page.call_count, 3)
        self.assertIn("完成 2 人", result)
        self.assertIn("失败 0 人", result)
        self.assertEqual(progress[-1]["stage"], "done")
        self.assertEqual(progress[-1]["percent"], 100)

    def test_waf_on_unclassified_501_retry_stops_the_queue(self):
        self.client.mood_page.side_effect = [ProviderError("HTTP 501"), WafBlocked()]
        with patch.object(self.stop, "wait", return_value=False) as wait:
            result = self.run_queue()
        wait.assert_called_once_with(3.0)
        self.assertEqual([call.args[0] for call in self.client.mood_page.call_args_list],
                         ["20001", "20001"])
        self.assertIn("HTTP 501 拦截", result)
        self.assertIn("剩余 1 人未处理", result)

    def test_skip_during_request_saves_whole_page_then_next_friend(self):
        def page(uin, pos, num):
            if uin == "20001":
                self.queue.skip()
                return [post("a"), post("b")], True
            return [post("c", uin)], False
        self.client.mood_page.side_effect = page
        result = self.run_queue()
        self.assertEqual([c.args[:2] for c in self.client.mood_page.call_args_list],
                         [("20001", 0), ("20002", 0)])
        self.assertEqual(len(self.db.posts()), 3)
        self.assertEqual(self.db.mood_boundary("20001"), "")
        self.assertIn("跳过 1 人", result)

    def test_pause_finishes_page_and_skip_can_switch_people_while_paused(self):
        first_saved, next_friend = threading.Event(), threading.Event()
        def page(uin, pos, num):
            self.queue.pause()
            return [post("a"), post("b")], True
        self.client.mood_page.side_effect = page
        def report(message):
            self.messages.append(message)
            if "已保存 2 条" in message:
                first_saved.set()
            if "乙（20002）" in message:
                next_friend.set()
        self.start(report)
        self.assertTrue(first_saved.wait(2))
        self.assertEqual(len(self.db.posts()), 2)
        self.assertEqual(self.client.mood_page.call_count, 1)
        self.queue.skip()
        self.assertTrue(next_friend.wait(2))
        self.assertEqual(self.client.mood_page.call_count, 1)
        self.client.mood_page.side_effect = lambda uin, pos, num: ([post("c", uin)], False)
        self.queue.resume()
        self.worker.join(3)
        self.assertEqual(self.errors, [])
        self.assertFalse(self.worker.is_alive())
        self.assertEqual(len(self.db.posts()), 3)

    def test_repeated_skip_while_paused_does_not_consume_next_friend(self):
        self.rows.append({"uin": "20003", "name": "丙"})
        first_saved, next_friend = threading.Event(), threading.Event()
        def page(uin, pos, num):
            if uin == "20001":
                self.queue.pause()
                return [post("p-" + uin, uin)], True
            return [post("p-" + uin, uin)], False
        self.client.mood_page.side_effect = page
        def report(message):
            self.messages.append(message)
            if "已保存 1 条" in message:
                first_saved.set()
            if "乙（20002）" in message:
                next_friend.set()
        self.start(report)
        self.assertTrue(first_saved.wait(2))
        self.assertTrue(self.queue.skip())
        self.assertTrue(next_friend.wait(2))
        self.assertFalse(self.queue.skip())
        time.sleep(.05)
        self.assertEqual(self.client.mood_page.call_count, 1)
        self.queue.resume()
        self.worker.join(3)
        self.assertEqual(self.errors, [])
        self.assertEqual([call.args[0] for call in self.client.mood_page.call_args_list],
                         ["20001", "20002", "20003"])
        self.assertIn("跳过 1 人", self.result[0])

    def test_stop_while_paused_does_not_start_request(self):
        self.queue.pause()
        self.start()
        self.stop.set()
        self.worker.join(2)
        self.assertFalse(self.worker.is_alive())
        self.assertEqual(self.errors, [])
        self.client.mood_page.assert_not_called()
        self.assertIn("已停止", self.result[0])

    def test_stop_after_inflight_request_retains_old_data(self):
        self.db.save(post("old"))
        def page(uin, pos, num):
            self.stop.set()
            return [post("new")], True
        self.client.mood_page.side_effect = page
        result = self.run_queue()
        self.assertIn("已停止", result)
        self.assertEqual([p["id"] for p in self.db.posts()], ["20001:old"])
        self.assertEqual(self.db.mood_boundary("20001"), "")

    def test_incremental_uses_only_successful_boundary_and_ignores_pinned_match(self):
        self.rows = self.rows[:1]
        self.db.save(post("random"))
        self.db.remember_mood_boundary("20001", "20001:known")
        self.client.mood_page.side_effect = [([post("known", pinned=True), post("fresh"), post("random")], True),
                                            ([post("known"), post("older")], True)]
        result = self.run_queue(incremental=True)
        self.assertIn("完成 1 人", result)
        self.assertEqual(self.client.mood_page.call_count, 2)
        self.assertEqual(self.db.mood_boundary("20001"), "20001:fresh")
        self.assertNotIn("20001:older", [p["id"] for p in self.db.posts()])

    def test_incremental_without_marker_keeps_going_and_failure_preserves_marker(self):
        self.rows = self.rows[:1]
        self.db.save(post("already_saved"))
        self.client.mood_page.side_effect = [([post("already_saved")], True), ([post("older")], False)]
        self.run_queue(incremental=True)
        self.assertEqual(self.client.mood_page.call_count, 2)
        self.db.remember_mood_boundary("20001", "20001:old-marker")
        self.client.mood_page.side_effect = [([post("fresh")], True), ProviderError("error")]
        self.run_queue(incremental=True)
        self.assertEqual(self.db.mood_boundary("20001"), "20001:old-marker")

    def test_media_uses_download_and_cancellation_prevents_next_request(self):
        self.rows = self.rows[:1]
        self.client.mood_page.return_value = ([post("a", media=["https://qpic.cn/a.jpg", "https://qpic.cn/b.jpg"])], True)
        def download(url, path):
            path.write_bytes(b"image")
            self.stop.set()
        self.client.download.side_effect = download
        self.run_queue(media=True)
        self.assertEqual(self.client.download.call_count, 1)
        self.assertEqual(self.client.mood_page.call_count, 1)
        self.assertEqual(self.db.mood_boundary("20001"), "")

    def test_failed_requests_are_throttled_between_people(self):
        self.queue = MoodQueue(delay=0.06)
        calls = []
        def denied(uin, pos, num):
            calls.append(time.monotonic())
            raise PermissionError("private")
        self.client.mood_page.side_effect = denied
        self.run_queue()
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(calls[1] - calls[0], 0.055)

    def test_pause_and_skip_between_media_preserve_the_whole_page_text(self):
        first_media, switched = threading.Event(), threading.Event()
        self.client.mood_page.side_effect = [([post("a", media=["https://qpic.cn/a.jpg", "https://qpic.cn/b.jpg"]),
                                              post("b", media=["https://qpic.cn/c.jpg"])], True), ([], False)]
        def download(url, path):
            path.write_bytes(b"image")
            self.queue.pause()
            first_media.set()
        self.client.download.side_effect = download
        def report(message):
            if "乙（20002）" in message:
                switched.set()
        self.start(report, media=True)
        self.assertTrue(first_media.wait(2))
        self.assertEqual(len(self.db.posts()), 2)
        self.assertEqual(self.client.download.call_count, 1)
        self.queue.skip()
        self.assertTrue(switched.wait(2))
        self.assertEqual(self.client.download.call_count, 1)
        self.assertEqual(self.client.mood_page.call_count, 1)
        self.queue.resume()
        self.worker.join(3)
        self.assertFalse(self.worker.is_alive())
        self.assertEqual(self.errors, [])
        self.assertEqual(self.db.mood_boundary("20001"), "")

    def test_failed_media_preserves_boundary_and_incremental_retry_recovers(self):
        self.rows = self.rows[:1]
        self.db.remember_mood_boundary("20001", "20001:baseline")
        fresh = post("fresh", media=["https://qpic.cn/a.jpg", "https://qpic.cn/b.jpg"])
        self.client.mood_page.return_value = ([fresh, post("baseline")], False)
        self.client.download.side_effect = OSError("download failed")
        result = self.run_queue(media=True, incremental=True)
        self.assertIn("完成 0 人", result)
        self.assertIn("失败 1 人", result)
        self.assertIn("媒体失败 2 项", result)
        self.assertEqual(self.db.mood_boundary("20001"), "20001:baseline")
        self.assertEqual(len(self.db.posts()), 1)
        self.assertIn("媒体下载失败", self.db.events()[0]["event"])
        self.client.download.side_effect = lambda url, path: path.write_bytes(b"image")
        self.client.download.reset_mock()
        retried = self.run_queue(media=True, incremental=True)
        self.assertEqual(self.client.download.call_count, 2)
        self.assertIn("完成 1 人", retried)
        self.assertIn("媒体失败 0 项", retried)
        self.assertEqual(self.db.mood_boundary("20001"), "20001:fresh")

    def test_partial_or_zero_byte_media_is_incomplete(self):
        self.rows = self.rows[:1]
        fresh = post("fresh", media=["https://qpic.cn/a.jpg", "https://qpic.cn/b.jpg"])
        self.client.mood_page.return_value = ([fresh], False)
        def download(url, path):
            path.write_bytes(b"image" if url.endswith("a.jpg") else b"")
        self.client.download.side_effect = download
        result = self.run_queue(media=True)
        self.assertIn("完成 0 人", result)
        self.assertIn("媒体失败 1 项", result)
        self.assertEqual(self.db.pending_media("20001", fresh["id"]), 1)
        self.assertEqual(self.db.mood_boundary("20001"), "")

    def test_skipped_and_stopped_media_are_not_reported_as_failure(self):
        self.rows = self.rows[:1]
        self.client.mood_page.return_value = ([post("a", media=["https://qpic.cn/a.jpg", "https://qpic.cn/b.jpg"])], False)
        self.client.download.side_effect = lambda url, path: self.queue.skip()
        skipped = self.run_queue(media=True)
        self.assertIn("跳过 1 人", skipped)
        self.assertIn("失败 0 人", skipped)
        self.assertIn("媒体失败 0 项", skipped)
        self.client.download.side_effect = lambda url, path: self.stop.set()
        stopped = self.run_queue(media=True)
        self.assertIn("已停止", stopped)
        self.assertIn("失败 0 人", stopped)
        self.assertEqual(self.db.mood_boundary("20001"), "")

    def test_enabling_media_after_text_only_incremental_fetches_only_new_posts(self):
        self.rows = self.rows[:1]
        old = post("old", media=["https://qpic.cn/old.jpg"])
        self.client.mood_page.return_value = ([old], False)
        self.run_queue(media=False)
        self.assertEqual(self.db.mood_boundary("20001"), old["id"])
        fresh = post("fresh", media=["https://qpic.cn/new.jpg"])
        self.client.mood_page.return_value = ([fresh, old], False)
        self.client.download.side_effect = lambda url, path: path.write_bytes(b"image")
        result = self.run_queue(media=True, incremental=True)
        self.assertIn("完成 1 人", result)
        self.assertEqual([c.args[0] for c in self.client.download.call_args_list], ["https://qpic.cn/new.jpg"])
        self.assertEqual(self.db.pending_media("20001", old["id"]), 1)


if __name__ == "__main__":
    unittest.main()
