"""Offline acceptance checks using real Tk widgets and a simulated network."""
import sys
import io
import gc
import tempfile
import threading
import time
import tkinter as tk
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from PIL import Image

from app import App, STATES


class FakeArchive:
    def __init__(self, root, account):
        self.root = root
        self.account = account
        self.rows = [{"uin": "12345", "name": "测试好友", "star": False, "status": "待检测", "time": "", **{s: "未知" for s in STATES}}]
        self.records = []
        self.notes = []
        self.saved = []

    def friends(self, query=""):
        return [dict(r) for r in self.rows if query in r["uin"] or query in r["name"]]

    def posts(self, query=""):
        return [dict(p) for p in self.saved if query in p["uin"] or query in p["text"]]

    def events(self):
        return list(self.notes)

    def record(self, uin, states):
        self.records.append((uin, states))

    def note(self, uin, message):
        self.notes.append({"time": "2026-12-23", "uin": uin, "name": "测试好友", "event": message})

    def sync(self, rows):
        if not rows:
            raise ValueError("empty")

    def star(self, uin, value):
        next(r for r in self.rows if r["uin"] == uin)["star"] = value

    def save(self, post, download=None):
        self.saved.append(post)
        return True


class FakeClient:
    def __init__(self):
        self.probe = Mock(return_value={s: "开放" for s in STATES})
        self.friends = Mock(return_value={"12345": "测试好友"})
        self.feed = Mock(return_value=[])
        self.download = Mock()

    def login(self, show_qr, stop):
        return "998877"


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.client = FakeClient()
        self.ui = App(self.root, data=Path(self.tmp.name), client_factory=lambda: self.client, archive_factory=FakeArchive)
        self.root.update()

    def tearDown(self):
        # Tcl objects must be finalized on the thread that created the interpreter.
        # Finish workers before breaking callback/Mock cycles and collecting them.
        self.ui.stop.set()
        for worker in threading.enumerate():
            if worker.name == "qzone-task":
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive(), "desktop worker survived test teardown")
        if not self.ui.closed:
            self.ui._close()
        self.client.probe.side_effect = None
        self.client = None
        self.ui = None
        self.root = None
        gc.collect()
        self.tmp.cleanup()

    def finish(self):
        deadline = time.monotonic() + 3
        while self.ui.busy and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.root.update()
        self.assertFalse(self.ui.busy, "background task did not complete")

    def login(self):
        self.ui.login()
        self.finish()

    def test_friend_table_contains_only_three_permission_columns(self):
        self.assertEqual(STATES, ("主页", "说说", "留言板"))
        columns = self.ui.friend_tree["columns"]
        self.assertNotIn("相册", columns)
        for column in STATES:
            self.assertIn(column, columns)
        self.assertEqual(self.ui.friend_tree.heading("status")["text"], "综合状态")
        self.assertEqual(self.ui.friend_tree.column("last_post_time")["width"], 160)

    def test_startup_and_login_have_no_friend_visits(self):
        self.assertFalse(self.ui.timer_var.get())
        self.assertFalse(self.ui.reciprocal_var.get())
        self.client.probe.assert_not_called()
        self.login()
        self.assertEqual(self.ui.account, "998877")
        self.client.friends.assert_not_called()
        self.client.probe.assert_not_called()
        self.client.feed.assert_not_called()

    def test_probe_requires_explicit_confirmation(self):
        self.login()
        self.ui.friend_tree.selection_set("0")
        with patch("app.messagebox.askyesno", return_value=False) as ask:
            self.ui.probe()
        ask.assert_called_once()
        self.client.probe.assert_not_called()
        self.assertFalse(self.ui.busy)
        with patch("app.messagebox.askyesno", return_value=True):
            self.ui.probe()
        self.finish()
        self.client.probe.assert_called_once_with("12345", stop=self.ui.stop)
        self.assertEqual(len(self.ui.db.records), 1)

    def test_reciprocal_is_one_round_and_requires_second_confirmation(self):
        self.login()
        self.ui.reciprocal_var.set(True)
        apply = Mock(return_value="已加入禁止访问名单")
        with patch("app.messagebox.askyesno", side_effect=[True, False]):
            self.ui.probe(True)
        self.client.probe.assert_not_called()
        with patch.dict(sys.modules, {"privacy": types.SimpleNamespace(reciprocate=apply)}):
            with patch("app.messagebox.askyesno", side_effect=[True, True]):
                self.ui.probe(True)
            self.finish()
        self.assertFalse(self.ui.reciprocal_var.get())
        apply.assert_called_once()
        self.assertEqual(len(self.ui.db.notes), 1)

    def test_cancel_and_concurrent_jobs(self):
        self.login()
        self.ui.db.rows.append({"uin": "56789", "name": "第二好友", "star": False})
        self.ui._refresh()
        def probe(uin, *, stop):
            stop.set()
            return {s: "开放" for s in STATES}
        self.client.probe.side_effect = probe
        with patch("app.messagebox.askyesno", return_value=True):
            self.ui.probe(True)
            self.ui.sync_friends()
        self.finish()
        self.client.probe.assert_called_once()
        self.client.friends.assert_not_called()
        self.assertEqual(self.ui.db.records, [])
        self.assertIn("停止", self.ui.status_var.get())

    def test_cancelled_probe_does_not_record_or_apply_privacy(self):
        self.login()
        self.ui.reciprocal_var.set(True)
        def probe(uin, *, stop):
            stop.set()
            raise InterruptedError("request cancelled")
        self.client.probe.side_effect = probe
        apply = Mock()
        with patch.dict(sys.modules, {"privacy": types.SimpleNamespace(reciprocate=apply)}):
            with patch("app.messagebox.askyesno", return_value=True):
                self.ui.probe(True)
            self.finish()
        self.assertEqual(self.ui.db.records, [])
        apply.assert_not_called()
        self.assertIn("停止", self.ui.status_var.get())
        self.assertNotIn("失败", self.ui.status_var.get())

    def test_media_callback_stops_before_next_download(self):
        self.login()
        post = {"uin": "12345", "text": "two media"}
        self.client.feed.return_value = [post]
        self.ui.pages_var.set(1)
        errors = []
        def save(post, download=None):
            download("https://qq.com/one", Path(self.tmp.name) / "one")
            self.ui.stop.set()
            try:
                download("https://qq.com/two", Path(self.tmp.name) / "two")
            except InterruptedError:
                errors.append("stopped")
            return True
        self.ui.db.save = save
        with patch("app.messagebox.askyesno", return_value=True):
            self.ui.archive_now()
        self.finish()
        self.client.download.assert_called_once()
        self.assertEqual(errors, ["stopped"])

    def test_archive_and_timer_confirmation(self):
        self.login()
        with patch("app.messagebox.askyesno", return_value=False):
            self.ui.archive_now()
            self.ui.timer_var.set(True)
            self.ui._toggle_timer()
        self.client.feed.assert_not_called()
        self.assertFalse(self.ui.timer_var.get())
        with patch("app.messagebox.askyesno", return_value=True):
            self.ui.archive_now()
        self.finish()
        self.client.feed.assert_called_once_with(0)
        with patch("app.messagebox.askyesno", return_value=True):
            self.ui.timer_var.set(True)
            self.ui._toggle_timer()
        self.assertIsNotNone(self.ui._timer_id)
        self.ui.cancel()
        self.assertFalse(self.ui.timer_var.get())
        self.assertIsNone(self.ui._timer_id)

    def test_offline_browsing_filter_star_and_resize(self):
        self.ui.open_account("123456")
        self.assertFalse(self.ui._online())
        self.assertEqual(self.ui.friend_tree.get_children(), ("0",))
        self.ui.friend_tree.selection_set("0")
        self.ui.toggle_star()
        self.assertTrue(self.ui.db.rows[0]["star"])
        self.ui.search_var.set("不存在")
        self.ui._refresh()
        self.assertEqual(self.ui.friend_tree.get_children(), ())
        self.root.geometry("1000x680")
        self.root.update()
        self.assertGreater(self.ui.notebook.winfo_height(), 200)
        self.root.geometry("1440x900")
        self.root.update()
        self.assertGreater(self.ui.notebook.winfo_width(), 1300)

    def test_qr_is_scaled_by_integer_factor(self):
        png = io.BytesIO()
        Image.new("RGB", (111, 111), "white").save(png, format="PNG")
        self.ui._show_qr(png.getvalue())
        self.root.update()
        self.assertEqual(self.ui._qr_image.width(), 333)
        self.assertEqual(self.ui._qr_image.height(), 333)
        self.ui._hide_qr()

    def test_pending_card_counts_archive_untested_state(self):
        self.ui.open_account("123456")
        self.ui.db.rows[0].update({s: "未检测" for s in STATES})
        self.ui._refresh()
        self.assertEqual(self.ui.card_values["pending"].get(), "1")
        self.ui.db.rows[0].update({s: "开放" for s in STATES})
        self.ui._refresh()
        self.assertEqual(self.ui.card_values["pending"].get(), "0")


if __name__ == "__main__":
    unittest.main()
