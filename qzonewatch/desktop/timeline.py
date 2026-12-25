"""Offline, paged QQ Space style archive timeline."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from pathlib import Path

from qzonewatch.desktop.timeline_media import MediaGrid, avatar_photo


BG = "#f3f6fb"
INK = "#25334a"
MUTED = "#738196"
BLUE = "#2858b5"
SOCIAL = "#f1f6fc"


def _text(value, fallback=""):
    return value if isinstance(value, str) else fallback


def _items(value):
    if isinstance(value, dict):
        value = value.get("items", [])
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _count(value):
    count = value.get("count") if isinstance(value, dict) else len(value) if isinstance(value, list) else None
    return count if type(count) is int and count >= 0 else None


def _comment_rows(value):
    rows = []
    def add(items, depth=0):
        for item in _items(items):
            if len(rows) >= 1000:
                return
            name = _text(item.get("name")) or _text(item.get("uin")) or "空间好友"
            content = _text(item.get("text")) or _text(item.get("content"))
            if content:
                rows.append((depth, name, content, _text(item.get("time"))))
            if depth < 3:
                add(item.get("replies", item.get("replys", [])), depth + 1)
    add(value)
    return rows


class Timeline(ttk.Frame):
    """Render at most ten posts per page and never request remote content."""

    PAGE_SIZE = 10

    def __init__(self, parent, on_author=None):
        super().__init__(parent)
        self.on_author = on_author
        self.posts = []
        self.account_dir = None
        self.page = 0
        self.cards = []
        self._wrap_labels = []
        self._photos = []
        self._resize_job = None
        self._destroyed = False
        self._wheel_bindings = []
        style = ttk.Style(self)
        style.configure("Timeline.TFrame", background=BG)
        style.configure("Timeline.Nav.TButton", padding=(7, 4), font=("Microsoft YaHei UI", 9))
        self.configure(style="Timeline.TFrame")
        controls = ttk.Frame(self, style="Timeline.TFrame")
        controls.pack(fill="x", pady=(0, 8))
        self.summary = ttk.Label(controls, text="本地动态", foreground=MUTED)
        self.summary.pack(side="left")
        self.top_button = ttk.Button(controls, text="回到顶部", command=self.scroll_top, style="Timeline.Nav.TButton")
        self.top_button.pack(side="right")
        self.next_button = ttk.Button(controls, text="下一页", command=lambda: self.go_page(self.page + 1), style="Timeline.Nav.TButton")
        self.next_button.pack(side="right", padx=(4, 8))
        self.page_label = ttk.Label(controls, text="", anchor="center", foreground=MUTED, font=("Microsoft YaHei UI", 9))
        self.page_label.pack(side="right", padx=4)
        self.previous_button = ttk.Button(controls, text="上一页", command=lambda: self.go_page(self.page - 1), style="Timeline.Nav.TButton")
        self.previous_button.pack(side="right", padx=4)
        area = ttk.Frame(self)
        area.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(area, background=BG, highlightthickness=0, borderwidth=0, takefocus=1)
        self.scrollbar = ttk.Scrollbar(area, orient="vertical", command=self.canvas.yview)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = tk.Frame(self.canvas, background=BG)
        self._window = self.canvas.create_window(0, 0, window=self.body, anchor="n")
        self.canvas.bind("<Configure>", self._canvas_configure)
        self.body.bind("<Configure>", self._region)
        for key, movement in (("<Up>", -1), ("<Down>", 1), ("<Prior>", -6), ("<Next>", 6)):
            self.canvas.bind(key, lambda event, amount=movement: self._key_scroll(amount))
        self.canvas.bind("<Home>", lambda event: self._key_edge(0))
        self.canvas.bind("<End>", lambda event: self._key_edge(1))
        self.canvas.bind("<Button-1>", lambda event: self.canvas.focus_set(), add="+")
        root = self.winfo_toplevel()
        self._wheel_root = root
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            token = root.bind(sequence, self._wheel, add="+")
            self._wheel_bindings.append((sequence, token))
        self.bind("<Destroy>", self._on_destroy, add="+")
        self.set_posts([], None)

    def set_posts(self, posts, account_dir: Path | None = None):
        self.posts = [post for post in posts if isinstance(post, dict)]
        self.account_dir = Path(account_dir) if account_dir is not None else None
        self.page = 0
        self._render()

    def go_page(self, number):
        count = max(1, (len(self.posts) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        if 0 <= number < count and number != self.page:
            self.page = number
            self._render()
            self.canvas.focus_set()

    def _render(self):
        for child in self.body.winfo_children():
            child.destroy()
        self.cards.clear()
        self._wrap_labels.clear()
        self._photos.clear()
        count = len(self.posts)
        pages = max(1, (count + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.summary.configure(text=f"共 {count} 条  ·  从新到旧")
        self.page_label.configure(text=f"第 {self.page + 1} / {pages} 页" if count else "")
        self.previous_button.configure(state="normal" if self.page else "disabled")
        self.next_button.configure(state="normal" if self.page + 1 < pages else "disabled")
        if not count:
            empty = tk.Frame(self.body, background="white", padx=25, pady=35)
            empty.pack(fill="x", pady=(4, 14))
            tk.Label(empty, text="这里还没有动态", background="white", foreground=INK,
                     font=("Microsoft YaHei UI", 16, "bold")).pack(pady=(0, 10))
            label = self._label(empty, "先抓取好友说说，或清空搜索条件查看已归档的动态。", color=MUTED)
            label.pack(fill="x")
        for post in self.posts[self.page * self.PAGE_SIZE:(self.page + 1) * self.PAGE_SIZE]:
            self._card(post)
        self._layout()
        self.canvas.yview_moveto(0)

    def _label(self, parent, text, *, color=INK, background="white", font=None, indent=0):
        label = tk.Label(parent, text=text, background=background, foreground=color, anchor="w",
                         justify="left", font=font or ("Microsoft YaHei UI", 10), wraplength=650)
        self._wrap_labels.append((label, indent))
        return label

    def _card(self, post):
        shell = tk.Frame(self.body, background="#e2e9f3", padx=1, pady=1)
        shell.pack(fill="x", pady=(4, 12))
        card = tk.Frame(shell, background="white", padx=20, pady=18)
        card.pack(fill="both", expand=True)
        self.cards.append(card)
        header = tk.Frame(card, background="white")
        header.pack(fill="x")
        photo = avatar_photo(self, post, self.account_dir, size=44)
        self._photos.append(photo)
        tk.Label(header, image=photo, background="white").pack(side="left", anchor="n", padx=(0, 12))
        info = tk.Frame(header, background="white")
        info.pack(side="left", fill="x", expand=True)
        name = _text(post.get("name")) or _text(post.get("uin")) or "空间好友"
        uin = _text(post.get("uin"))
        author = tk.Button(info, text=name, command=lambda: self._author(uin), background="white",
                           activebackground="white", foreground=BLUE, activeforeground="#173a7b",
                           borderwidth=0, padx=0, pady=0, anchor="w", cursor="hand2",
                           font=("Microsoft YaHei UI", 11, "bold"), takefocus=1, wraplength=570, justify="left")
        author.pack(anchor="w", fill="x")
        self._wrap_labels.append((author, 56))
        timestamp = _text(post.get("time")) or "发布时间未记录"
        if post.get("pinned"):
            timestamp += "   ·   置顶说说"
        self._label(info, timestamp, color=MUTED, font=("Microsoft YaHei UI", 9), indent=56).pack(fill="x", pady=(4, 0))
        content = _text(post.get("text"))
        if content:
            text_frame = tk.Frame(card, background="white")
            text_frame.pack(fill="x", pady=(14, 4))
            self._expand_text(text_frame, content)
        else:
            self._label(card, "分享了一条动态", color=MUTED).pack(fill="x", pady=(13, 4))
        if post.get("text_truncated"):
            self._label(card, "当前正文可能不完整，归档接口仅返回了部分内容。", color="#996214").pack(fill="x", pady=(3, 7))
        if post.get("files") or post.get("media"):
            MediaGrid(card, post, self.account_dir).pack(fill="x", anchor="w", pady=(10, 7))
        tk.Frame(card, height=1, background="#edf1f6").pack(fill="x", pady=(14, 10))
        likes = _items(post.get("likes"))
        like_count, comment_count = _count(post.get("likes")), _count(post.get("comments"))
        liked = "赞 " + (str(like_count) if like_count is not None else "未记录")
        commented = "评论 " + (str(comment_count) if comment_count is not None else "未记录")
        self._label(card, liked + "     ·     " + commented, color=MUTED, font=("Microsoft YaHei UI", 9)).pack(fill="x")
        rows = _comment_rows(post.get("comments"))
        if likes or rows:
            social = tk.Frame(card, background=SOCIAL, padx=12, pady=10)
            social.pack(fill="x", pady=(9, 0))
            names = [_text(item.get("name")) or _text(item.get("uin")) or "空间好友" for item in likes]
            if names:
                shown = "、".join(names[:12])
                if len(names) > 12:
                    shown += f" 等 {len(names)} 人"
                self._label(social, shown + " 赞了这条动态", color=BLUE, background=SOCIAL, indent=24).pack(fill="x", pady=(0, 5) if rows else 0)
            if rows:
                self._comments(social, rows)

    def _expand_text(self, parent, text):
        limited = len(text) > 600 or text.count("\n") > 9
        preview = text[:600].splitlines()[:10]
        preview = "\n".join(preview)
        label = self._label(parent, preview.rstrip() + "…" if limited else text)
        label.pack(fill="x")
        if limited:
            expanded = False
            def toggle():
                nonlocal expanded
                expanded = not expanded
                label.configure(text=text if expanded else preview.rstrip() + "…")
                button.configure(text="收起正文" if expanded else "展开全文")
                self._region()
            button = tk.Button(parent, text="展开全文", command=toggle, background="white", activebackground="white",
                               foreground=BLUE, borderwidth=0, padx=0, cursor="hand2", font=("Microsoft YaHei UI", 10))
            button.pack(anchor="w", pady=(5, 0))

    def _comments(self, parent, rows):
        frame = tk.Frame(parent, background=SOCIAL)
        frame.pack(fill="x")
        shown = 0
        button = tk.Button(parent, background=SOCIAL, activebackground=SOCIAL, foreground=BLUE,
                           borderwidth=0, padx=0, cursor="hand2", font=("Microsoft YaHei UI", 9))
        def more(batch=10):
            nonlocal shown
            end = min(len(rows), shown + batch)
            for depth, name, content, timestamp in rows[shown:end]:
                item = tk.Frame(frame, background=SOCIAL)
                item.pack(fill="x", pady=3, padx=(depth * 14, 0))
                title = name + ("  回复" if depth else "")
                self._label(item, title, color=BLUE, background=SOCIAL, indent=24 + depth * 14,
                            font=("Microsoft YaHei UI", 9, "bold")).pack(fill="x")
                self._label(item, content, background=SOCIAL, indent=24 + depth * 14).pack(fill="x", pady=(2, 0))
                if timestamp:
                    self._label(item, timestamp, color=MUTED, background=SOCIAL, indent=24 + depth * 14,
                                font=("Microsoft YaHei UI", 8)).pack(fill="x", pady=(2, 0))
            shown = end
            if shown < len(rows):
                button.configure(text=f"查看更多评论（剩余 {len(rows) - shown} 条）")
                button.pack(anchor="w", pady=(6, 0))
            else:
                button.pack_forget()
            self._layout()
        button.configure(command=more)
        more(3)

    def _author(self, uin):
        if self.on_author and uin:
            self.on_author(uin)

    def _canvas_configure(self, event=None):
        if self._resize_job is not None:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after_idle(self._finish_layout)

    def _finish_layout(self):
        self._resize_job = None
        self._layout()

    def _layout(self):
        if self._destroyed:
            return
        viewport = max(1, self.canvas.winfo_width())
        width = max(160, min(850, viewport - 28))
        self.canvas.itemconfigure(self._window, width=width)
        self.canvas.coords(self._window, viewport / 2, 0)
        for label, indent in self._wrap_labels:
            if label.winfo_exists():
                label.configure(wraplength=max(80, width - 42 - indent))
        self._region()

    def _region(self, event=None):
        if not self._destroyed:
            bounds = self.canvas.bbox(self._window)
            if bounds:
                self.canvas.configure(scrollregion=bounds)

    def _wheel(self, event):
        widget = event.widget
        while widget is not None and widget != self:
            widget = getattr(widget, "master", None)
        if widget != self or not self.winfo_ismapped():
            return None
        if getattr(event, "num", None) in (4, 5):
            direction = -1 if event.num == 4 else 1
        else:
            delta = getattr(event, "delta", 0)
            if not delta:
                return None
            direction = -max(1, abs(delta) // 120) if delta > 0 else max(1, abs(delta) // 120)
        self.canvas.yview_scroll(direction * 3, "units")
        return "break"

    def _key_scroll(self, amount):
        self.canvas.yview_scroll(amount, "units")
        return "break"

    def _key_edge(self, end):
        self.canvas.yview_moveto(end)
        return "break"

    def scroll_top(self):
        self.canvas.yview_moveto(0)
        self.canvas.focus_set()

    def _on_destroy(self, event):
        if event.widget != self or self._destroyed:
            return
        self._destroyed = True
        if self._resize_job is not None:
            self.after_cancel(self._resize_job)
            self._resize_job = None
        for sequence, token in self._wheel_bindings:
            try:
                self._wheel_root.unbind(sequence, token)
            except tk.TclError:
                pass
        self._wheel_bindings.clear()
        self._photos.clear()
