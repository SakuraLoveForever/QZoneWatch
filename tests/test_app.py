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

from qzonewatch.app import App, STATES


class FakeArchive:
    def __init__(self, root, account):
        self.root = root
        self.export_path = Path(root)
        self.account = account
        self.rows = [{"uin": "12345", "name": "测试好友", "star": False, "status": "待检测", "time": "", **{s: "未知" for s in STATES}}]
        self.records = []
        self.notes = []
        self.saved = []

    def friends(self, query=""):
        return [dict(r) for r in self.rows if query in r["uin"] or query in r["name"]]

    def posts(self, query="", uin=""):
        return [dict(p) for p in self.saved if (not uin or p["uin"] == uin) and (query in p["uin"] or query in p["text"])]

    def export_dir(self):
        return self.export_path

    def remember_export(self, path):
        self.export_path = Path(path).parent

    def events(self):
        return list(self.notes)

    def record(self, uin, states):
        self.records.append((uin, states))
        row = next((r for r in self.rows if r["uin"] == uin), None)
        if row:
            row.update(states)
            row["time"] = "2026-12-23 16:00:00"
            row["status"] = "拒绝访问" if all(states.get(k) == "拒绝" for k in STATES) else "正常开放"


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
        self.local_login = Mock(return_value="998877")

    def login(self, show_qr, stop):
        return "998877"


class FakeSessions:
    def __init__(self):
        self.save = Mock()
        self.last_account = Mock(return_value="")
        self.has = Mock(return_value=False)
        self.restore = Mock(return_value="998877")
        self.forget = Mock()


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.client = FakeClient()
        self.sessions = FakeSessions()
        self.ui = App(self.root, data=Path(self.tmp.name), client_factory=lambda: self.client, archive_factory=FakeArchive, session_backend=self.sessions)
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
        with patch("qzonewatch.app.messagebox.askyesno", return_value=False) as ask:
            self.ui.probe()
        ask.assert_called_once()
        self.client.probe.assert_not_called()
        self.assertFalse(self.ui.busy)
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            self.ui.probe()
        self.finish()
        self.client.probe.assert_called_once_with("12345", stop=self.ui.stop)
        self.assertEqual(len(self.ui.db.records), 1)

    def test_detection_is_read_only_and_separate_button_requires_confirmation(self):
        self.login()
        self.ui.reciprocal_var.set(True)
        self.client.probe.return_value = dict.fromkeys(STATES, "拒绝")
        apply = Mock(return_value="已核实空间限制")
        with patch.dict(sys.modules, {"qzonewatch.core.privacy": types.SimpleNamespace(reciprocate=apply)}):
            with patch("qzonewatch.app.messagebox.askyesno", return_value=True) as ask:
                self.ui.probe(True)
                self.finish()
            self.assertEqual(ask.call_count, 1)
            apply.assert_not_called()
            with patch.object(self.ui, "_confirm_space_restrictions", return_value=False) as confirm:
                self.ui.apply_restrictions()
            confirm.assert_called_once()
            apply.assert_not_called()
            with patch.object(self.ui, "_confirm_space_restrictions", return_value=True):
                self.ui.apply_restrictions()
                self.finish()
        apply.assert_called_once()
        self.client.probe.assert_called_once()
        self.assertEqual(len(self.ui.db.notes), 1)

    def test_cancel_and_concurrent_jobs(self):
        self.login()
        self.ui.db.rows.append({"uin": "56789", "name": "第二好友", "star": False})
        self.ui._refresh()
        def probe(uin, *, stop):
            stop.set()
            return {s: "开放" for s in STATES}
        self.client.probe.side_effect = probe
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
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
        with patch.dict(sys.modules, {"qzonewatch.core.privacy": types.SimpleNamespace(reciprocate=apply)}):
            with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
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
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            self.ui.archive_now()
        self.finish()
        self.client.download.assert_called_once()
        self.assertEqual(errors, ["stopped"])

    def test_archive_and_timer_confirmation(self):
        self.login()
        with patch("qzonewatch.app.messagebox.askyesno", return_value=False):
            self.ui.archive_now()
            self.ui.timer_var.set(True)
            self.ui._toggle_timer()
        self.client.feed.assert_not_called()
        self.assertFalse(self.ui.timer_var.get())
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            self.ui.archive_now()
        self.finish()
        self.client.feed.assert_called_once_with(0)
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            self.ui.timer_var.set(True)
            self.ui._toggle_timer()
        self.assertIsNotNone(self.ui._timer_id)
        self.ui.timer_var.set(False)
        self.ui._cancel_timer()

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
        self.assertGreater(self.ui.notebook.winfo_height(), 100)
        self.assertLessEqual(self.ui.cancel_button.winfo_rooty() + self.ui.cancel_button.winfo_height(), self.root.winfo_rooty() + self.root.winfo_height())
        self.assertGreater(self.ui.cancel_button.winfo_height(), 20)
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

    def test_open_export_dir_and_success_remembers_destination(self):
        self.ui.open_account("123456")
        with patch("qzonewatch.app.os.startfile") as opener:
            self.ui.open_export_dir()
        opener.assert_called_once_with(str(Path(self.tmp.name)))
        destination = Path(self.tmp.name) / "exports" / "friends.csv"
        destination.parent.mkdir()
        with patch("qzonewatch.app.filedialog.asksaveasfilename", return_value=str(destination)) as dialog:
            self.ui.export()
        self.assertEqual(self.ui.db.export_dir(), destination.parent)
        self.assertEqual(dialog.call_args.kwargs["initialdir"], self.tmp.name)
        self.assertTrue(destination.exists())
        with patch("qzonewatch.app.os.startfile") as opener:
            self.ui.open_export_dir()
        opener.assert_called_once_with(str(destination.parent))

    def test_friend_double_click_filters_exact_account(self):
        self.ui.open_account("123456")
        self.ui.db.saved = [{"uin": "12345", "text": "first"}, {"uin": "912345", "text": "12345"}]
        self.ui.friend_tree.selection_set("0")
        self.ui.friend_posts()
        self.assertEqual([p["uin"] for p in self.ui.post_rows], ["12345"])
        self.ui.search()
        self.assertEqual(len(self.ui.post_rows), 2)

    def test_mood_dialog_defaults_all_and_requires_confirmation(self):
        self.login()
        self.ui.friend_tree.selection_set("0")
        self.ui.open_mood_dialog()
        self.root.update()
        self.assertEqual(self.ui.mood_mode_var.get(), "all")
        self.assertFalse(self.ui.busy)
        with patch("qzonewatch.app.messagebox.askyesno", return_value=False):
            self.assertFalse(self.ui.start_moods(self.ui.friend_rows))
        self.assertIsNone(self.ui.mood_queue)
        self.assertEqual(str(self.ui.mood_start_button.cget("state")), "normal")
        for button in (self.ui.mood_start_button, self.ui.mood_pause_button, self.ui.mood_skip_button, self.ui.mood_stop_button):
            self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), self.ui._mood_window.winfo_rooty() + self.ui._mood_window.winfo_height())

    def test_mood_controls_queue_order_options_and_no_concurrent_network(self):
        self.login()
        self.ui.db.rows.append({"uin": "56789", "name": "second", "star": False})
        self.ui._refresh()
        self.ui.open_mood_dialog(True)
        self.ui.mood_mode_var.set("incremental")
        entered = threading.Event()
        def run(client, db, rows, stop, report, **options):
            entered.set()
            report("正在读取第一个好友")
            stop.wait(2)
            return "done"
        runner = Mock()
        runner.run.side_effect = run
        factory = Mock(return_value=runner)
        with patch.dict(sys.modules, {"qzonewatch.core.moods": types.SimpleNamespace(MoodQueue=factory)}):
            with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
                self.assertTrue(self.ui.start_moods(self.ui.friend_rows))
            self.assertTrue(entered.wait(1))
            self.ui.sync_friends()
            self.client.friends.assert_not_called()
            self.ui.pause_moods()
            runner.pause.assert_called_once()
            self.assertEqual(self.ui.mood_pause_button.cget("text"), "继续")
            self.ui.skip_moods()
            runner.skip.assert_called_once()
            self.ui.pause_moods()
            runner.resume.assert_called_once()
            self.ui.cancel()
            self.finish()
        args = runner.run.call_args
        self.assertEqual([r["uin"] for r in args.args[2]], ["12345", "56789"])
        self.assertEqual(args.kwargs, {"limit": 0, "media": True, "incremental": True})
        self.assertIsNone(self.ui.mood_queue)
        self.assertEqual(str(self.ui.mood_start_button.cget("state")), "normal")
        self.assertFalse(self.ui.reciprocal_var.get())

    def test_recent_mood_limit_validation_and_selected_scope(self):
        self.login()
        self.ui.db.rows.append({"uin": "56789", "name": "second", "star": False})
        self.ui._refresh()
        self.ui.friend_tree.selection_set("1")
        self.ui.open_mood_dialog()
        self.ui.mood_mode_var.set("recent")
        self.ui.mood_count_var.set(0)
        with patch("qzonewatch.app.messagebox.showinfo") as info:
            self.assertFalse(self.ui.start_moods(self.ui._selected_friends()))
        info.assert_called_once()
        runner = Mock()
        runner.run.return_value = "completed"
        self.ui.mood_count_var.set(7)
        with patch.dict(sys.modules, {"qzonewatch.core.moods": types.SimpleNamespace(MoodQueue=lambda: runner)}):
            with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
                self.ui.start_moods(self.ui._selected_friends())
            self.finish()
        self.assertEqual([r["uin"] for r in runner.run.call_args.args[2]], ["56789"])
        self.assertEqual(runner.run.call_args.kwargs["limit"], 7)
        self.assertFalse(runner.run.call_args.kwargs["incremental"])

    def test_mood_dialog_account_change_closes_old_selection(self):
        self.login()
        self.ui.friend_tree.selection_set("0")
        self.ui.open_mood_dialog()
        old = self.ui._mood_window
        self.ui.open_account("556677")
        self.assertIsNone(self.ui._mood_window)
        self.assertFalse(old.winfo_exists())
        self.assertFalse(self.ui._online())

    def test_long_name_mood_dialog_controls_visible_at_minimum_size(self):
        self.login()
        self.ui.db.rows[0]["name"] = "好友长备注" * 40
        self.ui._refresh()
        self.ui.friend_tree.selection_set("0")
        self.ui.open_mood_dialog()
        self.ui._mood_window.geometry("540x450")
        self.root.update()
        window = self.ui._mood_window
        for button in (self.ui.mood_start_button, self.ui.mood_pause_button, self.ui.mood_skip_button, self.ui.mood_stop_button):
            self.assertGreater(button.winfo_height(), 20)
            self.assertGreaterEqual(button.winfo_rootx(), window.winfo_rootx())
            self.assertLessEqual(button.winfo_rootx() + button.winfo_width(), window.winfo_rootx() + window.winfo_width())
            self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), window.winfo_rooty() + window.winfo_height())

    def test_truncated_mood_displays_warning(self):
        self.ui.open_account("123456")
        self.ui.db.saved = [{"uin": "12345", "text": "partial", "text_truncated": True}]
        self.ui._refresh()
        self.ui.post_tree.selection_set("0")
        self.ui.show_post()
        self.assertIn("当前正文可能不完整", self.ui.detail.get("1.0", "end"))


    def test_same_checked_friend_can_be_checked_twice_without_reselection(self):
        self.login()
        self.ui.db.rows[0].update(status="正常开放", **dict.fromkeys(STATES, "开放"))
        self.ui._refresh()
        self.ui.friend_tree.selection_set("0")
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True), patch("qzonewatch.app.messagebox.showinfo") as info:
            for _ in range(2):
                self.ui.single_button.invoke()
                self.finish()
                self.assertFalse(self.ui.single_button.instate(["disabled"]))
                self.assertEqual([r["uin"] for r in self.ui._selected_friends()], ["12345"])
        self.assertEqual(self.client.probe.call_count, 2)
        self.assertEqual(len(self.ui.db.records), 2)
        info.assert_not_called()

    def test_checked_current_list_can_be_checked_twice(self):
        self.login()
        self.ui.db.rows[0].update(status="拒绝访问", **dict.fromkeys(STATES, "拒绝"))
        self.ui._refresh()
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            for _ in range(2):
                self.ui.batch_button.invoke()
                self.finish()
                self.assertFalse(self.ui.batch_button.instate(["disabled"]))
        self.assertEqual(self.client.probe.call_count, 2)

    def test_multiselect_recheck_retains_targets_when_rows_reorder(self):
        self.login()
        self.ui.db.rows.append({"uin": "56789", "name": "第二好友", "star": False,
                                "status": "正常开放", **dict.fromkeys(STATES, "开放")})
        self.ui._refresh()
        self.ui.friend_tree.selection_set("0", "1")
        self.ui.friend_tree.focus("1")
        class QuickEvent(threading.Event):
            def wait(self, timeout=None):
                return self.is_set() if timeout == 5 else super().wait(timeout)
        with patch("qzonewatch.app.threading.Event", QuickEvent), patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            self.ui.single_button.invoke()
            self.finish()
            self.ui.db.rows.reverse()
            self.ui._refresh()
            self.assertEqual({r["uin"] for r in self.ui._selected_friends()}, {"12345", "56789"})
            self.assertEqual(self.ui.friend_rows[int(self.ui.friend_tree.focus())]["uin"], "56789")
            self.ui.single_button.invoke()
            self.finish()
        self.assertEqual([call.args[0] for call in self.client.probe.call_args_list],
                         ["12345", "56789", "56789", "12345"])

    def test_offline_detection_guides_login_then_requires_a_new_confirmation(self):
        self.ui.open_account("998877")
        db = self.ui.db
        self.ui.db.rows[0]["star"] = True
        self.ui.only_star_var.set(True)
        self.ui.search_var.set("测试")
        self.ui._refresh()
        self.ui.friend_tree.selection_set("0")
        self.ui.reciprocal_var.set(True)
        self.assertFalse(self.ui.single_button.instate(["disabled"]))
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True) as ask:
            self.ui.single_button.invoke()
            self.finish()
        self.assertEqual(ask.call_count, 1)
        self.assertIs(self.ui.db, db)
        self.assertEqual(self.ui.search_var.get(), "测试")
        self.assertTrue(self.ui.only_star_var.get())
        self.assertEqual([r["uin"] for r in self.ui._selected_friends()], ["12345"])
        self.assertFalse(self.ui.reciprocal_var.get())
        self.client.probe.assert_not_called()
        self.client.friends.assert_not_called()
        with patch("qzonewatch.app.messagebox.askyesno", return_value=False):
            self.ui.single_button.invoke()
        self.client.probe.assert_not_called()
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            self.ui.single_button.invoke()
            self.finish()
        self.client.probe.assert_called_once()

    def test_startup_detection_buttons_offer_login_without_visiting(self):
        for button in (self.ui.single_button, self.ui.batch_button):
            self.assertFalse(button.instate(["disabled"]))
            with patch("qzonewatch.app.messagebox.askyesno", return_value=False) as ask:
                button.invoke()
            ask.assert_called_once()
            self.assertFalse(self.ui.busy)
        self.client.probe.assert_not_called()

    def test_login_different_account_clears_old_targets_filters_and_authorization(self):
        self.ui.open_account("123456")
        self.ui.db.rows[0]["star"] = True
        self.ui.search_var.set("测试")
        self.ui.only_star_var.set(True)
        self.ui._refresh()
        self.ui.friend_tree.selection_set("0")
        self.ui.reciprocal_var.set(True)
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            self.ui.single_button.invoke()
            self.finish()
        self.assertEqual(self.ui.account, "998877")
        self.assertEqual(self.ui.friend_tree.selection(), ())
        self.assertEqual(self.ui.search_var.get(), "")
        self.assertFalse(self.ui.only_star_var.get())
        self.assertFalse(self.ui.reciprocal_var.get())
        self.client.probe.assert_not_called()

    def test_cancel_and_error_allow_same_selection_to_be_checked_again(self):
        self.login()
        self.ui.friend_tree.selection_set("0")
        def cancelled(uin, *, stop):
            stop.set()
            return dict.fromkeys(STATES, "开放")
        self.client.probe.side_effect = cancelled
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            self.ui.single_button.invoke()
            self.finish()
            self.assertFalse(self.ui.single_button.instate(["disabled"]))
            self.assertEqual(self.ui.friend_tree.selection(), ("0",))
            self.client.probe.side_effect = OSError("network")
            self.ui.single_button.invoke()
            self.finish()
            self.assertFalse(self.ui.single_button.instate(["disabled"]))
            self.assertEqual(self.ui.friend_tree.selection(), ("0",))
            self.client.probe.side_effect = None
            self.ui.single_button.invoke()
            self.finish()
        self.assertEqual(self.client.probe.call_count, 3)
        self.assertEqual(len(self.ui.db.records), 1)

    def test_same_account_refresh_keeps_scroll_and_focus_by_qq(self):
        self.login()
        self.ui.db.rows = [{"uin": str(10000 + i), "name": "好友" + str(i), "star": False}
                           for i in range(60)]
        self.ui._refresh()
        self.root.update()
        self.ui.friend_tree.selection_set("35")
        self.ui.friend_tree.focus("35")
        self.ui.friend_tree.yview_moveto(.5)
        self.root.update()
        previous = self.ui.friend_tree.yview()[0]
        self.ui._refresh()
        self.root.update()
        self.assertEqual([r["uin"] for r in self.ui._selected_friends()], ["10035"])
        self.assertEqual(self.ui.friend_rows[int(self.ui.friend_tree.focus())]["uin"], "10035")
        self.assertAlmostEqual(self.ui.friend_tree.yview()[0], previous, delta=.02)


    def test_timeline_is_default_and_tab_gives_browsing_space(self):
        self.ui.open_account("123456")
        self.ui.db.saved = [{"id": "12345:a", "uin": "12345", "name": "好友", "text": "正文", "time": "2026-12-23 12:00:00"}]
        self.ui._refresh()
        with patch.object(self.ui.timeline, "set_posts", wraps=self.ui.timeline.set_posts) as render:
            self.ui.notebook.select(1)
            self.root.geometry("1000x680")
            self.root.update()
            self.assertEqual(self.ui.post_view_var.get(), "timeline")
            self.assertTrue(self.ui.timeline.winfo_ismapped())
            self.assertFalse(self.ui.post_list_panes.winfo_ismapped())
            self.assertFalse(self.ui.cards_frame.winfo_ismapped())
            self.assertFalse(self.ui.risk_label.winfo_ismapped())
            self.assertGreater(self.ui.timeline.winfo_height(), 280)
            render.assert_called_once()
            self.ui.notebook.select(0)
            self.root.update()
            self.assertTrue(self.ui.cards_frame.winfo_ismapped())
            self.assertTrue(self.ui.risk_label.winfo_ismapped())
            render.reset_mock()
            self.ui._refresh()
            render.assert_not_called()
        self.client.feed.assert_not_called()
        self.client.probe.assert_not_called()

    def test_timeline_list_switch_author_filter_and_all(self):
        self.ui.open_account("123456")
        self.ui.db.saved = [{"id": "12345:a", "uin": "12345", "name": "同名", "text": "first"},
                            {"id": "912345:b", "uin": "912345", "name": "同名", "text": "second"}]
        self.ui._refresh()
        self.ui.filter_author("12345")
        self.root.update()
        self.assertEqual([post["uin"] for post in self.ui.post_rows], ["12345"])
        self.assertIn("12345", self.ui.author_var.get())
        self.ui.post_view_var.set("list")
        self.ui._post_view_changed()
        self.root.update()
        self.assertTrue(self.ui.post_list_panes.winfo_ismapped())
        self.assertFalse(self.ui.timeline.winfo_ismapped())
        self.ui.all_post_authors()
        self.assertEqual(len(self.ui.post_rows), 2)
        self.assertEqual(self.ui.author_var.get(), "全部好友")
        self.ui.filter_author("88888")
        self.assertEqual(self.ui.post_rows, [])
        self.assertIn("88888", self.ui.author_var.get())
        self.assertEqual(self.ui.post_view_var.get(), "timeline")

    def test_timeline_account_change_clears_old_cards_even_when_hidden(self):
        self.ui.open_account("123456")
        self.ui.db.saved = [{"id": "12345:a", "uin": "12345", "text": "private"}]
        self.ui.filter_author("12345")
        self.root.update()
        self.ui.notebook.select(0)
        self.root.update()
        with patch.object(self.ui.timeline, "set_posts", wraps=self.ui.timeline.set_posts) as render:
            self.ui.open_account("667788")
            render.assert_called_once_with([], Path(self.tmp.name) / "667788")
        self.assertEqual(self.ui.post_rows, [])
        self.assertEqual(self.ui.author_var.get(), "全部好友")

    def test_cache_avatars_requires_explicit_action_and_uses_current_scope(self):
        self.ui.open_account("123456")
        self.ui.db.saved = [{"id": "12345:a", "uin": "12345", "text": "a"},
                            {"id": "912345:b", "uin": "912345", "text": "b"}]
        self.ui.filter_author("12345")
        with patch("qzonewatch.core.avatar_cache.cache_avatar", return_value=True) as cache:
            with patch("qzonewatch.app.messagebox.askyesno", return_value=False):
                self.ui.cache_avatars()
            cache.assert_not_called()
            with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
                self.ui.cache_avatars()
                self.finish()
        cache.assert_called_once_with("12345", Path(self.tmp.name) / "123456", self.ui.stop)
        self.client.feed.assert_not_called()
        self.client.probe.assert_not_called()
    def test_login_saves_by_default_and_opt_out_forgets_old_ck(self):
        self.login()
        self.sessions.save.assert_called_once_with(self.client, self.ui.data)
        self.assertIn("加密保存", self.ui.status_var.get())
        self.ui.save_session_var.set(False)
        self.login()
        self.sessions.forget.assert_called_once_with(self.ui.data, "998877")
        self.assertEqual(self.sessions.save.call_count, 1)
        self.assertIn("已清除", self.ui.status_var.get())

    def test_local_qq_authorization_uses_existing_login_and_saves(self):
        self.login()
        self.client.local_login.reset_mock()
        self.ui.login_local()
        self.finish()
        self.client.local_login.assert_called_once()
        self.assertEqual(self.client.local_login.call_args.kwargs["preferred_uin"], "998877")
        self.assertEqual(self.ui.account, "998877")
        self.assertTrue(self.ui._online())
        self.assertEqual(self.sessions.save.call_count, 2)
        self.assertIn("本机 QQ 授权成功", self.ui.status_var.get())

    def test_local_qq_authorization_unavailable_keeps_existing_login(self):
        from qzonewatch.core.local_auth import LocalLoginUnavailable
        self.login()
        self.client.local_login.side_effect = LocalLoginUnavailable("未检测到本机已登录的 QQ")
        with patch("qzonewatch.app.messagebox.showinfo") as info:
            self.ui.login_local()
            self.finish()
        info.assert_called_once()
        self.assertIn("未检测到本机", self.ui.status_var.get())
        self.assertEqual(self.ui.account, "998877")
        self.assertTrue(self.ui._online())
        self.assertEqual(self.sessions.save.call_count, 1)

    def test_saved_login_restores_on_account_switch_and_logout_keeps_archive(self):
        self.sessions.has.return_value = True
        self.ui.open_account("998877")
        self.finish()
        self.sessions.restore.assert_called_once()
        self.assertTrue(self.ui._online())
        self.client.probe.assert_not_called()
        db = self.ui.db
        self.ui.forget_session()
        self.sessions.forget.assert_called_once_with(self.ui.data, "998877")
        self.assertFalse(self.ui._online())
        self.assertIsNone(self.ui.client)
        self.assertIs(self.ui.db, db)
        self.assertTrue(self.ui.single_button.instate(["!disabled"]))

    def test_startup_restores_last_saved_account_without_friend_requests(self):
        self.ui._close()
        self.sessions.last_account.return_value = "998877"
        self.sessions.has.return_value = True
        self.root = tk.Tk()
        self.ui = App(self.root, data=Path(self.tmp.name), client_factory=lambda: self.client,
                      archive_factory=FakeArchive, session_backend=self.sessions)
        self.root.update()
        self.finish()
        self.assertEqual(self.ui.account, "998877")
        self.assertTrue(self.ui._online())
        self.sessions.restore.assert_called_once()
        self.client.probe.assert_not_called()
        self.client.friends.assert_not_called()

    def test_restore_expired_and_network_failure_recover_buttons(self):
        from qzonewatch.core.provider import ProviderError, SessionExpired
        self.sessions.has.return_value = True
        self.sessions.restore.side_effect = ProviderError("private")
        self.ui.open_account("998877")
        self.finish()
        self.assertFalse(self.ui._online())
        self.assertFalse(self.ui.restore_button.instate(["disabled"]))
        self.sessions.forget.assert_not_called()
        self.sessions.restore.side_effect = SessionExpired("private")
        self.ui.restore_session()
        self.finish()
        self.sessions.forget.assert_called_once_with(self.ui.data, "998877")
        self.assertIn("过期", self.ui.status_var.get())
        self.assertFalse(self.ui.login_button.instate(["disabled"]))

    def test_restore_failure_preserves_other_account_and_only_forgets_target(self):
        from qzonewatch.core.provider import ProviderError, SessionExpired
        self.login()
        self.sessions.has.side_effect = lambda _data, account: account == "556677"
        self.sessions.restore.side_effect = [SessionExpired("private"), ProviderError("private")]
        self.ui.open_account("556677")
        self.finish()
        self.assertEqual(self.ui.online_account, "998877")
        self.assertFalse(self.ui._online())
        self.sessions.forget.assert_called_once_with(self.ui.data, "556677")
        self.ui.open_account("998877")
        self.assertTrue(self.ui._online())
        self.ui.open_account("556677")
        self.finish()
        self.assertEqual(self.ui.online_account, "998877")
        self.assertIn("暂时无法验证", self.ui.status_var.get())
        self.assertEqual(self.sessions.forget.call_count, 1)

    def test_login_save_expiry_does_not_turn_success_into_expired_session(self):
        from qzonewatch.core.provider import SessionExpired
        self.login()
        self.client.login = Mock(return_value="556677")
        self.sessions.save.side_effect = SessionExpired("private")
        self.ui.login()
        self.finish()
        self.assertEqual(self.ui.account, "556677")
        self.assertTrue(self.ui._online())
        self.assertEqual(self.sessions.save.call_count, 2)
        self.sessions.forget.assert_not_called()
        self.assertIn("保存失败", self.ui.status_var.get())

    def test_login_opt_out_forget_failure_keeps_successful_sign_in(self):
        self.client.login = Mock(return_value="556677")
        self.ui.save_session_var.set(False)
        self.sessions.forget.side_effect = OSError("disk")
        self.ui.login()
        self.finish()
        self.assertEqual(self.ui.account, "556677")
        self.assertTrue(self.ui._online())
        self.sessions.save.assert_not_called()
        self.assertIn("清除失败", self.ui.status_var.get())

    def test_filtered_live_refresh_keeps_the_archived_post_count(self):
        self.login()
        self.ui.db.saved = [{"uin": "12345", "text": "kept", "time": "2026-01-02 03:04:05"}]
        self.ui.search_var.set("不存在")
        self.ui._refresh()
        self.assertEqual(self.ui.friend_rows, [])
        self.ui.db.record("12345", dict.fromkeys(STATES, "拒绝"))
        self.ui.search_var.set("")
        self.ui._refresh(detection_only=True)
        self.assertEqual([row["uin"] for row in self.ui.friend_rows], ["12345"])
        self.assertEqual(self.ui.friend_rows[0]["archived_posts"], 1)
        self.assertEqual(self.ui.friend_rows[0]["last_post_time"], "2026-01-02 03:04:05")
        self.assertEqual(self.ui.friend_tree.set("0", "archived_posts"), "1")

    def test_idle_mood_dialog_does_not_block_scheduled_archive(self):
        self.login()
        self.ui.friend_tree.selection_set("0")
        self.ui.open_mood_dialog()
        self.ui.timer_var.set(True)
        self.ui._timer_seconds = 60
        self.ui._next_run = 0
        self.ui._tick()
        self.assertTrue(self.ui.busy)
        self.client.feed.assert_called_once_with(0)
        self.ui.timer_var.set(False)
        self.ui._cancel_timer()
        self.finish()

    def test_escape_without_active_task_keeps_timer_running(self):
        self.login()
        with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
            self.ui.timer_var.set(True)
            self.ui._toggle_timer()
        self.assertIsNotNone(self.ui._timer_id)
        self.ui.cancel()
        self.assertTrue(self.ui.timer_var.get())
        self.assertIsNotNone(self.ui._timer_id)

    def test_live_batch_result_updates_before_next_friend_finishes(self):
        self.login()
        self.ui.db.rows.append({"uin":"56789", "name":"second", "star":False, **dict.fromkeys(STATES,"未知")})
        self.ui.db.saved = [{"uin":"12345", "text":"already saved", "time":"2026-01-01"}]
        self.ui._refresh()
        self.ui.friend_tree.selection_set("0")
        arrived = threading.Event()
        release = threading.Event()
        def probe(uin, *, stop):
            if uin == "56789":
                arrived.set()
                release.wait(3)
            return dict.fromkeys(STATES,"拒绝")
        self.client.probe.side_effect = probe
        before = Mock(wraps=self.ui.db.posts)
        self.ui.db.posts = before
        try:
            with patch("qzonewatch.app.messagebox.askyesno", return_value=True):
                self.ui.probe(True)
            end = time.monotonic()+2
            while time.monotonic()<end and self.ui.friend_tree.set("0", "主页") != "拒绝":
                self.root.update()
                time.sleep(.01)
            self.root.update()
            self.assertTrue(self.ui.busy)
            self.assertEqual(self.ui.friend_tree.set("0", "主页"), "拒绝")
            self.assertEqual(self.ui.friend_tree.set("0", "归档条数") if "归档条数" in self.ui.friend_tree["columns"] else self.ui.friend_tree.set("0", "archived_posts"), "1")
            self.assertEqual(self.ui.card_values["restricted"].get(), "1")
            self.assertEqual(self.ui.friend_tree.selection(), ("0",))
            before.assert_not_called()
        finally:
            self.ui.stop.set()
            release.set()
            self.finish()

    def test_restriction_uses_only_current_selected_denied_result_and_never_probes(self):
        self.login()
        self.ui.db.rows[0].update(dict.fromkeys(STATES,"拒绝"))
        self.ui.db.rows.append({"uin":"56789", "name":"second", "star":False, **dict.fromkeys(STATES,"拒绝")})
        self.ui._refresh()
        self.ui.friend_tree.selection_set("1")
        operation = Mock(return_value="空间限制结果已记录")
        with patch.dict(sys.modules, {"qzonewatch.core.privacy":types.SimpleNamespace(reciprocate=operation)}):
            with patch.object(self.ui,"_confirm_space_restrictions",return_value=True) as confirm:
                self.ui.apply_restrictions()
                self.finish()
        self.assertEqual([r["uin"] for r in confirm.call_args.args[0]], ["56789"])
        self.assertEqual(operation.call_args.args[1],"56789")
        self.client.probe.assert_not_called()
        self.assertEqual(len(self.ui.db.notes),1)
        self.assertIn("空间",self.ui.status_var.get())

    def test_restriction_public_space_stops_batch_and_shows_reason(self):
        self.login()
        self.ui.db.rows[0].update(dict.fromkeys(STATES,"拒绝"))
        self.ui.db.rows.append({"uin":"56789", "name":"second", "star":False, **dict.fromkeys(STATES,"拒绝")})
        self.ui._refresh()
        operation = Mock(return_value="未执行，当前空间所有人可见，请先在QQ设置")
        with patch.dict(sys.modules,{"qzonewatch.core.privacy":types.SimpleNamespace(reciprocate=operation)}):
            with patch.object(self.ui,"_confirm_space_restrictions",return_value=True):
                self.ui.apply_restrictions()
                self.finish()
        operation.assert_called_once()
        self.assertIn("所有人可见",self.ui.status_var.get())
        self.client.probe.assert_not_called()

    def test_live_detection_reuses_row_widgets_and_never_reads_posts(self):
        self.login()
        self.ui.friend_tree.selection_set("0")
        with patch.object(self.ui.friend_tree,"delete",wraps=self.ui.friend_tree.delete) as delete, \
                patch.object(self.ui.db,"posts",wraps=self.ui.db.posts) as posts:
            self.ui.db.record("12345",dict.fromkeys(STATES,"拒绝"))
            self.ui._refresh(detection_only=True)
        delete.assert_not_called()
        posts.assert_not_called()
        self.assertEqual(self.ui.friend_tree.selection(),("0",))
        self.assertEqual(self.ui.friend_tree.set("0","主页"),"拒绝")

    def test_session_controls_and_restriction_confirmation_visible_at_small_size(self):
        self.login()
        self.root.geometry("1000x680")
        self.root.update()
        for button in (self.ui.login_button, self.ui.local_login_button, self.ui.restore_button, self.ui.forget_button,
                       self.ui.restrict_button, self.ui.cancel_button, self.ui.single_button):
            self.assertTrue(button.winfo_ismapped())
            self.assertGreater(button.winfo_height(), 20)
            self.assertLessEqual(button.winfo_rootx()+button.winfo_width(), self.root.winfo_rootx()+self.root.winfo_width())
            self.assertLessEqual(button.winfo_rooty()+button.winfo_height(), self.root.winfo_rooty()+self.root.winfo_height())
        rows = [{"uin":"12345", "name":"测试好友", "time":"2026-12-23 16:00:00", **dict.fromkeys(STATES,"拒绝")}]
        errors = []
        def inspect():
            window = self.ui._restriction_window
            try:
                listing = next(w for frame in window.winfo_children() for holder in frame.winfo_children()
                               for w in holder.winfo_children() if isinstance(w,tk.ttk.Treeview))
                self.assertEqual(listing.item(listing.get_children()[0],"values")[-1], rows[0]["time"])
                self.assertGreater(listing.winfo_height(), 50)
            except Exception as exc:
                errors.append(exc)
            finally:
                window.destroy()
        self.root.after(150,inspect)
        self.assertFalse(self.ui._confirm_space_restrictions(rows))
        self.assertFalse(errors,errors)
        self.assertIsNone(self.ui._restriction_window)


if __name__ == "__main__":
    unittest.main()
