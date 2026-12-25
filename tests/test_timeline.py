"""Real Tk acceptance tests for local archive cards, navigation and cleanup."""
import gc
import tempfile
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from qzonewatch.desktop.timeline import Timeline


def labels(parent):
    output = []
    for widget in parent.winfo_children():
        try:
            output.append(str(widget.cget("text")))
        except tk.TclError:
            pass
        output.extend(labels(widget))
    return output


def buttons(parent, text):
    found = []
    for widget in parent.winfo_children():
        if isinstance(widget, tk.Button) and widget.cget("text") == text:
            found.append(widget)
        found.extend(buttons(widget, text))
    return found


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.attributes("-alpha", 0)
        self.root.geometry("900x480")
        self.author = Mock()
        self.view = Timeline(self.root, on_author=self.author)
        self.view.pack(fill="both", expand=True)
        self.root.update()

    def tearDown(self):
        self.root.destroy()
        self.view = None
        self.root = None
        gc.collect()
        self.tmp.cleanup()

    def post(self, index=0, **kwargs):
        return {"uin": "12345", "id": f"12345:{index}", "name": "测试好友", "time": "2026-12-23 12:30:00",
                "text": "今天的风景很好。\n转发自 好友\n一起看海。", "files": [], "media": [],
                "comments": {"count": 1, "items": [{"name": "小明", "text": "一起去！", "replies": [{"name": "测试好友", "text": "好呀"}]}]},
                "likes": {"count": 2, "items": [{"name": "小红"}, {"uin": "22334"}]}, **kwargs}

    def test_cards_show_readable_social_content_and_author_filter(self):
        self.view.set_posts([self.post(pinned=True, text_truncated=True)], Path(self.tmp.name))
        self.root.update()
        text = "\n".join(labels(self.view))
        for expected in ("测试好友", "置顶说说", "当前正文可能不完整", "赞 2", "评论 1", "小红、22334", "小明", "一起去！", "测试好友  回复", "好呀"):
            self.assertIn(expected, text)
        self.assertNotIn("'items'", text)
        buttons(self.view, "测试好友")[0].invoke()
        self.author.assert_called_once_with("12345")

    def test_long_body_and_comments_expand_without_changing_post_data(self):
        content = "长文" * 500
        comments = [{"name": f"留言人{i}", "text": f"评论正文{i}"} for i in range(24)]
        post = self.post(text=content, comments={"count": 24, "items": comments})
        self.view.set_posts([post], Path(self.tmp.name))
        self.root.update()
        self.assertNotIn(content, labels(self.view))
        buttons(self.view, "展开全文")[0].invoke()
        self.root.update()
        self.assertIn(content, labels(self.view))
        self.assertIn("评论正文2", labels(self.view))
        self.assertNotIn("评论正文3", labels(self.view))
        buttons(self.view, "查看更多评论（剩余 21 条）")[0].invoke()
        self.assertIn("评论正文12", labels(self.view))
        self.assertNotIn("评论正文13", labels(self.view))
        buttons(self.view, "收起正文")[0].invoke()
        self.assertEqual(post["text"], content)

    def test_large_archive_creates_bounded_cards_and_preserves_input_order(self):
        posts = [self.post(i, text=f"第{i}条", comments=[], likes=[]) for i in range(1005)]
        self.view.set_posts(posts, Path(self.tmp.name))
        self.root.update()
        self.assertEqual(len(self.view.cards), 10)
        self.assertIn("第0条", labels(self.view))
        self.assertNotIn("第10条", labels(self.view))
        self.view.next_button.invoke()
        self.root.update()
        self.assertIn("第10条", labels(self.view))
        self.assertNotIn("第0条", labels(self.view))
        self.view.go_page(100)
        self.root.update()
        self.assertEqual(len(self.view.cards), 5)
        self.assertTrue(self.view.next_button.instate(["disabled"]))
        self.assertIn("101 / 101", self.view.page_label.cget("text"))

    def test_wheel_from_card_children_keyboard_and_top(self):
        self.view.set_posts([self.post(i) for i in range(10)], Path(self.tmp.name))
        self.root.update()
        origin = self.view.canvas.yview()[0]
        self.view._wheel(SimpleNamespace(widget=self.view.cards[0], delta=-120, num=0))
        self.assertGreater(self.view.canvas.yview()[0], origin)
        self.view._key_edge(1)
        self.assertGreater(self.view.canvas.yview()[0], .5)
        self.view.top_button.invoke()
        self.assertLessEqual(self.view.canvas.yview()[0], .001)
        other = tk.Label(self.root)
        self.assertIsNone(self.view._wheel(SimpleNamespace(widget=other, delta=-120, num=0)))
        other.destroy()

    def test_refresh_clears_old_cards_photos_and_resets_page(self):
        self.view.set_posts([self.post(i) for i in range(12)], Path(self.tmp.name))
        self.view.go_page(1)
        old = list(self.view.cards)
        self.view.set_posts([self.post(99, name="新账号好友")], Path(self.tmp.name) / "new")
        self.root.update()
        self.assertEqual(self.view.page, 0)
        self.assertEqual(len(self.view._photos), 1)
        self.assertTrue(all(not widget.winfo_exists() for widget in old))
        text = labels(self.view)
        self.assertIn("新账号好友", text)
        self.assertNotIn("测试好友", text)
        self.view.set_posts([], None)
        self.assertEqual(self.view.cards, [])
        self.assertEqual(self.view._photos, [])
        self.assertIn("这里还没有动态", labels(self.view))

    def test_minimum_height_and_narrow_width_keep_navigation_visible(self):
        self.root.geometry("530x280")
        self.view.set_posts([self.post(0, name="很长的好友名称" * 30)], Path(self.tmp.name))
        self.root.update()
        self.assertGreater(self.view.canvas.winfo_height(), 160)
        for widget in (self.view.top_button, self.view.next_button, self.view.previous_button):
            self.assertTrue(widget.winfo_ismapped())
            self.assertLessEqual(widget.winfo_rootx() + widget.winfo_width(), self.root.winfo_rootx() + 530)
            self.assertLessEqual(widget.winfo_rooty() + widget.winfo_height(), self.root.winfo_rooty() + 280)
        width = int(float(self.view.canvas.itemcget(self.view._window, "width")))
        self.assertLessEqual(width, self.view.canvas.winfo_width())

    def test_destroy_removes_only_its_wheel_handlers(self):
        called = []
        external = self.root.bind("<MouseWheel>", lambda event: called.append(True), add="+")
        own_tokens = [token for _, token in self.view._wheel_bindings]
        self.view.destroy()
        script = self.root.bind("<MouseWheel>")
        self.assertIn(external, script)
        self.assertTrue(all(token not in script for token in own_tokens))

    def test_malformed_social_values_never_render_python_dicts(self):
        self.view.set_posts([self.post(text={"bad": "value"}, likes={"count": "oops", "items": ["bad", {}]}, comments={"items": [None, {"name": {}, "text": "可读评论"}]})], None)
        self.root.update()
        output = "\n".join(labels(self.view))
        self.assertIn("可读评论", output)
        self.assertNotIn("{'", output)


if __name__ == "__main__":
    unittest.main()
