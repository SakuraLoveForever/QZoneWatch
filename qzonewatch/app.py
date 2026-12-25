"""QZoneWatch desktop. No network requests run until an explicit user action."""
from __future__ import annotations

import io
import os
from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from typing import Callable

from PIL import Image, ImageTk
from qzonewatch.desktop.timeline import Timeline
from qzonewatch.core.local_auth import LocalLoginUnavailable

BASE = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "QZoneWatch" / "data"
STATES = ("主页", "说说", "留言板")
RISK = "无痕请求边界：仅调用白名单数据接口，不打开对方主页、说说详情页或相册页。\n\n继续将读取当前账号可见的数据，是否开始？"


class App:
    def __init__(self, root: tk.Tk, *, data: Path = DATA,
                 client_factory: Callable | None = None, archive_factory: Callable | None = None, session_backend=None):
        self.root, self.data = root, Path(data)
        self.client_factory, self.archive_factory = client_factory, archive_factory
        if session_backend is None:
            from qzonewatch.core import session_store as session_backend
        self.sessions = session_backend
        self._startup_id = None
        self._restriction_window = None
        self._restore_context = None
        self.client = None
        self.db = None
        self.account = ""
        self.online_account = ""
        self.busy = False
        self.closed = False
        self.stop = threading.Event()
        self.messages: queue.Queue = queue.Queue()
        self._pump_id = None
        self._timer_id = None
        self._next_run = 0.0
        self._qr_window = None
        self._qr_image = None
        self.mood_queue = None
        self._mood_window = None
        self._mood_paused = False
        self._post_uin = ""
        self._friend_view_account = ""
        self._timeline_dirty = True
        self._timeline_account = ""
        self._author_choices = {"全部好友": ""}
        self.friend_rows = []
        self._activity_by_uin = {}
        self.post_rows = []
        self.event_rows = []
        self.account_var = tk.StringVar()
        self.search_var = tk.StringVar()
        self.status_var = tk.StringVar(value="离线模式 · 请扫码登录或打开本地账号")
        self.limit_var = tk.IntVar(value=5)
        self.interval_var = tk.IntVar(value=30)
        self.pages_var = tk.IntVar(value=5)
        self.timer_var = tk.BooleanVar(value=False)
        self.media_var = tk.BooleanVar(value=True)
        self.only_star_var = tk.BooleanVar(value=False)
        self.reciprocal_var = tk.BooleanVar(value=False)  # Compatibility with old in-process callers.
        self.save_session_var = tk.BooleanVar(value=True)
        self.post_view_var = tk.StringVar(value="timeline")
        self.author_var = tk.StringVar(value="全部好友")
        self._style()
        self._build()
        self._refresh_accounts()
        self._refresh()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.root.bind("<Escape>", lambda _: self.cancel())
        self.root.bind("<Control-f>", self._focus_search)
        # Drain worker updates promptly even while the next network request runs.
        self._pump_id = self.root.after(10, self._pump)
        self._startup_id = self.root.after_idle(self._restore_last)

    def _style(self):
        self.root.title("QZoneWatch · 空间归档与访问记录")
        _bundle_root = Path(sys._MEIPASS) if getattr(sys, "_MEIPASS", None) else Path(__file__).resolve().parents[1]
        icon_ico = _bundle_root / "ui" / "icon.ico"
        if icon_ico.is_file():
            try:
                self.root.iconbitmap(default=str(icon_ico))
            except tk.TclError:
                pass
        self.root.geometry("1220x810")
        self.root.minsize(1000, 680)
        self.root.configure(background="#f3f6fb")
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(".", font=("Microsoft YaHei UI", 10), background="#f3f6fb", foreground="#25334a")
        style.configure("TFrame", background="#f3f6fb")
        style.configure("Card.TFrame", background="white")
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 23, "bold"), foreground="#20345c")
        style.configure("Sub.TLabel", foreground="#64748b")
        style.configure("Card.TLabel", background="white", foreground="#64748b")
        style.configure("Number.TLabel", background="white", foreground="#2858b5", font=("Microsoft YaHei UI", 23, "bold"))
        style.configure("TButton", padding=(13, 7), borderwidth=0)
        style.configure("Accent.TButton", background="#2858b5", foreground="white")
        style.map("Accent.TButton", background=[("active", "#1e4695"), ("disabled", "#9caac3")])
        style.configure("TNotebook", borderwidth=0)
        style.configure("TNotebook.Tab", padding=(20, 10))
        style.configure("Treeview", background="white", fieldbackground="white", rowheight=33, borderwidth=0)
        style.configure("Treeview.Heading", background="#e9eef7", padding=(8, 8), font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Treeview", background=[("selected", "#dbe8ff")], foreground=[("selected", "#173a7b")])

    def _build(self):
        main = ttk.Frame(self.root, padding=(26, 20))
        main.pack(fill="both", expand=True)
        header = ttk.Frame(main)
        header.pack(fill="x")
        ttk.Label(header, text="QZoneWatch", style="Title.TLabel").pack(side="left")
        ttk.Label(header, text="空间归档与访问记录", style="Sub.TLabel").pack(side="left", padx=18, pady=(9, 0))
        self.login_button = ttk.Button(header, text="扫码登录", style="Accent.TButton", command=self.login)
        self.login_button.pack(side="right")
        self.local_login_button = ttk.Button(header, text="本机 QQ 授权", command=self.login_local)
        self.local_login_button.pack(side="right", padx=(0, 6))
        self.account_box = ttk.Combobox(header, textvariable=self.account_var, width=17, state="readonly")
        self.account_box.pack(side="right", padx=10)
        self.account_box.bind("<<ComboboxSelected>>", lambda _: self.open_account(self.account_var.get()))
        ttk.Label(header, text="本地账号", style="Sub.TLabel").pack(side="right")
        sessions = ttk.Frame(main)
        sessions.pack(fill="x", pady=(6, 0))
        self.save_session_check = ttk.Checkbutton(sessions, text="加密保存登录状态（本机 Windows 用户）", variable=self.save_session_var)
        self.save_session_check.pack(side="left")
        self.restore_button = ttk.Button(sessions, text="恢复已保存登录", command=self.restore_session)
        self.restore_button.pack(side="right")
        self.forget_button = ttk.Button(sessions, text="退出并忘记登录", command=self.forget_session)
        self.forget_button.pack(side="right", padx=5)
        self.risk_label = ttk.Label(main, text="无痕模式：仅调用数据接口；目标主页、详情页和相册页会在发送前被拦截。拒绝访问只代表当前账号读不到，不代表对方单独屏蔽。",
                  foreground="#955b17", padding=(0, 12))
        self.risk_label.pack(fill="x")
        cards = self.cards_frame = ttk.Frame(main)
        cards.pack(fill="x", pady=(0, 15))
        self.card_values = {}
        for index, (key, name) in enumerate((("friends", "当前好友"), ("restricted", "存在明确拒绝"), ("pending", "待检测 / 复查"), ("posts", "已归档动态"), ("events", "变化记录"))):
            cards.columnconfigure(index, weight=1)
            card = ttk.Frame(cards, style="Card.TFrame", padding=(17, 12))
            card.grid(row=0, column=index, sticky="ew", padx=(0 if index == 0 else 10, 0))
            value = tk.StringVar(value="0")
            self.card_values[key] = value
            ttk.Label(card, textvariable=value, style="Number.TLabel").pack(anchor="w")
            ttk.Label(card, text=name, style="Card.TLabel").pack(anchor="w")
        toolbar = self.toolbar = ttk.Frame(main)
        toolbar.pack(fill="x", pady=(0, 12))
        self.search_entry = ttk.Entry(toolbar, textvariable=self.search_var, width=30)
        self.search_entry.pack(side="left")
        self.search_entry.bind("<Return>", lambda _: self.search())
        ttk.Button(toolbar, text="搜索", command=self.search).pack(side="left", padx=6)
        ttk.Label(toolbar, text="备注、QQ号、动态关键词", style="Sub.TLabel").pack(side="left")
        self.export_button = ttk.Button(toolbar, text="导出当前列表", command=self.export)
        self.export_button.pack(side="right")
        self.export_dir_button = ttk.Button(toolbar, text="打开导出目录", command=self.open_export_dir)
        self.export_dir_button.pack(side="right", padx=5)
        bottom = ttk.Frame(main)
        bottom.pack(side="bottom", fill="x", pady=(13, 0))
        self.progress = ttk.Progressbar(bottom, mode="indeterminate", length=90)
        self.progress.pack(side="left", padx=(0, 10))
        self.cancel_button = ttk.Button(bottom, text="停止任务", command=self.cancel, state="disabled")
        self.cancel_button.pack(side="right")
        self.status_label = ttk.Label(bottom, textvariable=self.status_var, style="Sub.TLabel", wraplength=660)
        self.status_label.pack(side="left", fill="x", expand=True)
        self.notebook = ttk.Notebook(main)
        self.notebook.pack(fill="both", expand=True)
        friends = ttk.Frame(self.notebook, padding=(0, 12, 0, 0))
        posts = ttk.Frame(self.notebook, padding=(0, 12, 0, 0))
        events = ttk.Frame(self.notebook, padding=(0, 12, 0, 0))
        self.notebook.add(friends, text="好友与权限")
        self.notebook.add(posts, text="动态归档")
        self.notebook.add(events, text="变化历史")
        self.notebook.bind("<<NotebookTabChanged>>", self._post_tab_changed)
        controls = ttk.Frame(friends)
        controls.pack(fill="x", pady=(0, 10))
        self.sync_button = ttk.Button(controls, text="更新好友名单", command=self.sync_friends)
        self.sync_button.pack(side="left")
        self.single_button = ttk.Button(controls, text="检测选中好友", command=lambda: self.probe(False))
        self.single_button.pack(side="left", padx=6)
        self.batch_button = ttk.Button(controls, text="检测当前列表", command=lambda: self.probe(True))
        self.batch_button.pack(side="left")
        ttk.Button(controls, text="关注 / 取消关注", command=self.toggle_star).pack(side="left", padx=6)
        ttk.Label(controls, text="间隔（秒）").pack(side="left", padx=(16, 3))
        ttk.Spinbox(controls, from_=5, to=120, textvariable=self.limit_var, width=5).pack(side="left")
        ttk.Checkbutton(controls, text="仅看关注", variable=self.only_star_var, command=self._refresh).pack(side="right")
        privacy_bar = ttk.Frame(friends)
        privacy_bar.pack(fill="x", pady=(0, 9))
        self.restrict_button = ttk.Button(privacy_bar, text="不让对方看我的空间…", command=self.apply_restrictions)
        self.restrict_button.pack(side="left")
        ttk.Label(privacy_bar, text="根据当前结果单独执行 · 优先选中好友，否则使用当前列表", style="Sub.TLabel").pack(side="left", padx=10)
        moods_bar = ttk.Frame(friends)
        moods_bar.pack(fill="x", pady=(0, 9))
        self.mood_selected_button = ttk.Button(moods_bar, text="抓取选中好友说说…", command=self.open_mood_dialog)
        self.mood_selected_button.pack(side="left")
        self.mood_list_button = ttk.Button(moods_bar, text="抓取当前列表说说…", command=lambda: self.open_mood_dialog(True))
        self.mood_list_button.pack(side="left", padx=6)
        ttk.Label(moods_bar, text="从新到旧 · 默认全部 · 可暂停或转下一人", style="Sub.TLabel").pack(side="left", padx=6)
        self.friend_tree = self._tree(friends, ("star", "name", "uin", *STATES, "status", "time", "archived_posts", "last_post_time"),
                                     ("关注", "备注", "QQ号", *STATES, "综合状态", "检测时间", "归档条数", "最新归档发布时间"),
                                     (50, 140, 115, 65, 65, 65, 110, 155, 85, 160))
        self.friend_tree.bind("<Double-1>", self.friend_posts)
        self.friend_tree.bind("<Return>", self.friend_posts)
        pcontrols = ttk.Frame(posts)
        pcontrols.pack(fill="x", pady=(0, 10))
        self.archive_button = ttk.Button(pcontrols, text="归档个人中心动态", style="Accent.TButton", command=self.archive_now)
        self.archive_button.pack(side="left")
        ttk.Label(pcontrols, text="每次页数").pack(side="left", padx=(12, 3))
        ttk.Spinbox(pcontrols, from_=1, to=100, textvariable=self.pages_var, width=5).pack(side="left")
        ttk.Checkbutton(pcontrols, text="保存媒体", variable=self.media_var).pack(side="left", padx=10)
        self.timer_check = ttk.Checkbutton(pcontrols, text="定时归档", variable=self.timer_var, command=self._toggle_timer)
        self.timer_check.pack(side="left")
        ttk.Spinbox(pcontrols, from_=10, to=1440, textvariable=self.interval_var, width=5).pack(side="left", padx=3)
        ttk.Label(pcontrols, text="分钟 · 仅程序运行时生效", style="Sub.TLabel").pack(side="left")
        browse = ttk.Frame(posts)
        browse.pack(fill="x", pady=(0, 8))
        ttk.Radiobutton(browse, text="时间线", variable=self.post_view_var, value="timeline", command=self._post_view_changed).pack(side="left")
        ttk.Radiobutton(browse, text="列表", variable=self.post_view_var, value="list", command=self._post_view_changed).pack(side="left", padx=(3, 16))
        self.author_box = ttk.Combobox(browse, textvariable=self.author_var, state="readonly", width=25, values=("全部好友",))
        self.author_box.pack(side="left")
        self.author_box.bind("<<ComboboxSelected>>", self._author_selected)
        ttk.Button(browse, text="全部好友", command=self.all_post_authors).pack(side="left", padx=5)
        self.avatar_button = ttk.Button(browse, text="缓存头像", command=self.cache_avatars)
        self.avatar_button.pack(side="right")
        self.posts_body = ttk.Frame(posts)
        self.posts_body.pack(fill="both", expand=True)
        self.timeline = Timeline(self.posts_body, on_author=self.filter_author)
        self.timeline.pack(fill="both", expand=True)
        panes = self.post_list_panes = ttk.Panedwindow(self.posts_body, orient="vertical")
        upper = ttk.Frame(panes)
        lower = ttk.Frame(panes)
        panes.add(upper, weight=3)
        panes.add(lower, weight=2)
        self.post_tree = self._tree(upper, ("name", "uin", "time", "text"), ("好友", "QQ号", "发布时间", "内容"), (140, 110, 160, 600))
        self.post_tree.bind("<<TreeviewSelect>>", self.show_post)
        detail_frame = ttk.Frame(lower)
        detail_frame.pack(fill="both", expand=True)
        self.detail = tk.Text(detail_frame, height=6, wrap="word", state="disabled", background="white", foreground="#25334a", relief="flat", padx=12, pady=10, font=("Microsoft YaHei UI", 10))
        detail_scroll = ttk.Scrollbar(detail_frame, orient="vertical", command=self.detail.yview)
        self.detail.configure(yscrollcommand=detail_scroll.set)
        detail_scroll.pack(side="right", fill="y")
        self.detail.pack(fill="both", expand=True)
        ttk.Button(lower, text="打开此动态的本地媒体", command=self.open_media).pack(anchor="e", pady=5)
        ttk.Label(events, text="检测时间仅表示观察到变化的时间。列表消失和动态不可见均不能单独证明被删除或屏蔽。", style="Sub.TLabel").pack(anchor="w", pady=(0, 10))
        self.event_tree = self._tree(events, ("time", "name", "uin", "event"), ("观察时间", "好友", "QQ号", "变化"), (170, 140, 110, 600))

    @staticmethod
    def _tree(parent, columns, headings, widths):
        holder = ttk.Frame(parent)
        holder.pack(fill="both", expand=True)
        holder.rowconfigure(0, weight=1)
        holder.columnconfigure(0, weight=1)
        tree = ttk.Treeview(holder, columns=columns, show="headings", selectmode="extended")
        for col, heading, width in zip(columns, headings, widths):
            tree.heading(col, text=heading)
            tree.column(col, width=width, minwidth=50, stretch=col in ("name", "text", "event"))
        vs = ttk.Scrollbar(holder, orient="vertical", command=tree.yview)
        hs = ttk.Scrollbar(holder, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=vs.set, xscrollcommand=hs.set)
        tree.grid(row=0, column=0, sticky="nsew")
        vs.grid(row=0, column=1, sticky="ns")
        hs.grid(row=1, column=0, sticky="ew")
        return tree

    def _focus_search(self, _=None):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, "end")
        return "break"

    def _refresh_accounts(self):
        accounts = sorted(p.name for p in self.data.glob("*") if p.is_dir() and p.name.isdigit() and (p / "archive.sqlite3").exists())
        self.account_box.configure(values=accounts)

    def open_account(self, account, *, restore=True):
        if self.busy:
            self.account_var.set(self.account)
            return
        if not account.isdigit():
            return
        if self.archive_factory is None:
            from qzonewatch.core.archive import Archive
            self.archive_factory = Archive
        same_account = account == self.account and self.db is not None
        self._close_mood_dialog()
        if not same_account:
            self.db = self.archive_factory(self.data, account)
        self.account = account
        self.account_var.set(account)
        self.timer_var.set(False)
        self._cancel_timer()
        if not same_account:
            self.search_var.set("")
            self.only_star_var.set(False)
            self._post_uin = ""
            self.author_var.set("全部好友")
            self.reciprocal_var.set(False)
        self.status_var.set(f"本地账号 {account} · " + ("已登录" if self._online() else "离线浏览"))
        self._refresh_accounts()
        self._refresh()
        if restore and not self._online() and self.sessions.has(self.data, account):
            self.restore_session()

    def _online(self):
        return self.client is not None and bool(self.account) and self.online_account == self.account

    def _install_client(self, client, account):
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

    def _controls(self):
        network_state = "normal" if self._online() and not self.busy else "disabled"
        for button in (self.sync_button, self.archive_button, self.timer_check, self.mood_selected_button, self.mood_list_button):
            button.configure(state=network_state)
        # Offline detection stays discoverable and offers login when invoked.
        for button in (self.single_button, self.batch_button):
            button.configure(state="disabled" if self.busy else "normal")
        self.login_button.configure(state="disabled" if self.busy else "normal")
        self.local_login_button.configure(state="disabled" if self.busy else "normal")
        self.save_session_check.configure(state="disabled" if self.busy else "normal")
        self.restore_button.configure(state="normal" if not self.busy and self.account and self.sessions.has(self.data, self.account) else "disabled")
        self.forget_button.configure(state="normal" if not self.busy and self.account else "disabled")
        self.restrict_button.configure(state=network_state)
        self.account_box.configure(state="disabled" if self.busy else "readonly")
        self.cancel_button.configure(state="normal" if self.busy else "disabled")
        self.export_dir_button.configure(state="normal" if self.db else "disabled")
        self.avatar_button.configure(state="normal" if self.db and self.post_rows and not self.busy else "disabled")
        if self._mood_window is not None:
            running = self.busy and self.mood_queue is not None
            for button in (self.mood_pause_button, self.mood_skip_button):
                button.configure(state="normal" if running else "disabled")
            self.mood_stop_button.configure(state="normal" if running else "disabled")
            self.mood_start_button.configure(state="normal" if self._online() and not self.busy else "disabled")
            def enable_options(parent):
                for child in parent.winfo_children():
                    if isinstance(child, (ttk.Radiobutton, ttk.Spinbox, ttk.Checkbutton)):
                        child.configure(state="disabled" if running else "normal")
                    enable_options(child)
            enable_options(self._mood_options)

    def _start(self, label, work, on_done=None, *, task_account=None):
        if self.busy or self.closed:
            return False
        if task_account is None:
            task_account = self.account
        self.busy = True
        self.stop = threading.Event()
        stop = self.stop
        self.status_var.set(label)
        self.progress.start(16)
        self._controls()

        def run():
            result = None
            error = None
            try:
                result = work(stop)
            except Exception as exc:
                # Exceptions may contain request URLs or cookies. Never display their text.
                error = type(exc).__name__
            self.messages.put(("done", (result, error, on_done, stop.is_set(), task_account)))

        threading.Thread(target=run, daemon=True, name="qzone-task").start()
        return True

    def _pump(self):
        if self.closed:
            return
        try:
            while True:
                kind, payload = self.messages.get_nowait()
                if kind == "status":
                    self.status_var.set(payload)
                    if self._mood_window is not None and self.mood_queue is not None:
                        self.mood_status_var.set(payload)
                elif kind == "detection":
                    if payload == self.account:
                        self._refresh(detection_only=True)
                elif kind == "qr":
                    self._show_qr(payload)
                elif kind == "done":
                    result, error, on_done, cancelled, task_account = payload
                    self.busy = False
                    self.progress.stop()
                    self._hide_qr()
                    if cancelled:
                        self.status_var.set("任务已停止 · 已保存的结果保留")
                    elif error == "SessionExpired" and task_account:
                        if self.online_account == task_account:
                            self.online_account = ""
                            self.timer_var.set(False)
                            self._cancel_timer()
                        self.status_var.set("登录已过期，请重新扫码")
                        if self.account == task_account:
                            try:
                                self.sessions.forget(self.data, task_account)
                            except OSError:
                                pass
                    elif error:
                        self.status_var.set(f"任务失败（{error}）· 本地已保存数据仍可浏览")
                    elif on_done:
                        on_done(result)
                    else:
                        self.status_var.set(str(result or "任务完成"))
                    if self.mood_queue is not None:
                        self.mood_queue = None
                        self._mood_paused = False
                        if self._mood_window is not None:
                            self.mood_status_var.set(self.status_var.get())
                            self.mood_pause_button.configure(text="暂停")
                    if self._restore_context is not None:
                        if error and error != "SessionExpired" and not cancelled and self.account == self._restore_context:
                            if self.online_account == self._restore_context:
                                self.online_account = ""
                            self.status_var.set("保存的登录状态暂时无法验证 · 可重试恢复或重新扫码")
                        self._restore_context = None
                    self._refresh()
        except queue.Empty:
            pass
        self._pump_id = self.root.after(10, self._pump)

    def _persist_login(self, client, account, save_session, saved_state):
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
    def _login_suffix(save_session, saved_state):
        if save_session:
            return " · 登录状态已加密保存" if saved_state["saved"] else " · 登录状态保存失败，退出后需重新扫码"
        if saved_state["cleared"]:
            return " · 本次未保存，已清除该账号旧登录状态"
        return " · 本次未保存，旧登录状态清除失败，请稍后手动处理"

    def _finish_login(self, client, account, previous_account, save_session, saved_state,
                      success_label="登录成功", invalid_message="扫码未完成，请重试"):
        if not str(account).isdigit():
            self.status_var.set(invalid_message)
            return
        self._install_client(client, str(account))
        self.open_account(str(account), restore=False)
        if previous_account == self.account:
            self.status_var.set(success_label + " · 已保留筛选和选择，请再次点击检测并确认")
        else:
            self.status_var.set(success_label + " · 请更新好友名单并重新选择检测对象")
        self.status_var.set(self.status_var.get() + self._login_suffix(save_session, saved_state))

    def login(self):
        if self.busy:
            return
        self.reciprocal_var.set(False)
        previous_account = self.account
        if self.client_factory is None:
            from qzonewatch.core.provider import Client
            self.client_factory = Client
        client = self.client_factory()
        save_session = bool(self.save_session_var.get())
        saved_state = {"saved": False, "cleared": False}
        def work(stop):
            account = client.login(lambda png: self.messages.put(("qr", png)), stop)
            if not stop.is_set():
                self._persist_login(client, account, save_session, saved_state)
            return account
        def done(account):
            self._finish_login(client, account, previous_account, save_session, saved_state)
        self._start("等待扫码登录…", work, done, task_account="")

    def login_local(self):
        """Use the PC QQNT login that is already active on this computer."""
        if self.busy:
            return
        self.reciprocal_var.set(False)
        previous_account = self.account
        if self.client_factory is None:
            from qzonewatch.core.provider import Client
            self.client_factory = Client
        client = self.client_factory()
        save_session = bool(self.save_session_var.get())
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
                self.status_var.set(result["error"])
                messagebox.showinfo("本机 QQ 授权", result["error"], parent=self.root)
                return
            self._finish_login(client, result["account"], previous_account, save_session, saved_state,
                               success_label="本机 QQ 授权成功", invalid_message="本机 QQ 授权未完成，请重试")
        self._start("正在读取本机 QQ 登录状态…", work, done, task_account="")

    def _restore_last(self):
        self._startup_id = None
        if self.closed or self.busy or self.account:
            return
        try:
            account = self.sessions.last_account(self.data)
            if account and str(account).isdigit():
                self.open_account(str(account))
        except (OSError, ValueError):
            self.status_var.set("保存的登录状态无法读取，请重新扫码")

    def restore_session(self):
        if self.busy or not self.account:
            return
        account = self.account
        if not self.sessions.has(self.data, account):
            self.status_var.set("当前账号没有保存的登录状态，请扫码登录")
            return
        if self.client_factory is None:
            from qzonewatch.core.provider import Client
            self.client_factory = Client
        client = self.client_factory()
        self._restore_context = account
        def work(stop):
            return self.sessions.restore(client, self.data, account, stop)
        def done(restored):
            if str(restored) != account or self.account != account:
                self.status_var.set("保存的账号与当前账号不符，请重新扫码")
                return
            self._install_client(client, account)
            self.status_var.set("已恢复保存的登录状态 · 可以检查或抓取")
        self._start("正在验证本人保存的登录状态…", work, done)

    def forget_session(self):
        if self.busy or not self.account:
            return
        try:
            self.sessions.forget(self.data, self.account)
        except OSError:
            self.status_var.set("登录状态清除失败，请检查本地文件权限")
            return
        self.cancel()
        self.timer_var.set(False)
        self._cancel_timer()
        self.online_account = ""
        if self.client is not None:
            close = getattr(self.client, "close", None)
            if callable(close):
                close()
        self.client = None
        self.status_var.set("已退出并清除本机保存的登录状态 · 本地归档保留")
        self._controls()

    def _show_qr(self, png):
        if self.stop.is_set():
            return
        try:
            image = Image.open(io.BytesIO(png))
            factor = max(1, 333 // max(image.size))
            if factor > 1:
                image = image.resize((image.width * factor, image.height * factor), Image.Resampling.NEAREST)
            elif max(image.size) > 333:
                image.thumbnail((333, 333), Image.Resampling.NEAREST)
            self._qr_image = ImageTk.PhotoImage(image)
        except Exception:
            self.status_var.set("二维码显示失败，请停止后重试")
            return
        if self._qr_window is None:
            self._qr_window = tk.Toplevel(self.root)
            self._qr_window.title("手机 QQ 扫码登录")
            self._qr_window.resizable(False, False)
            self._qr_window.transient(self.root)
            self._qr_label = ttk.Label(self._qr_window, padding=20)
            self._qr_label.pack()
            ttk.Label(self._qr_window, text="使用手机 QQ 扫码并确认登录", padding=(20, 0, 20, 15)).pack()
            self._qr_window.protocol("WM_DELETE_WINDOW", self.cancel)
        self._qr_label.configure(image=self._qr_image)

    def _hide_qr(self):
        if self._qr_window is not None:
            self._qr_window.destroy()
            self._qr_window = None
            self._qr_image = None

    def sync_friends(self):
        if not self._online() or self.busy:
            return
        client, db = self.client, self.db

        def work(stop):
            friends = client.friends()
            if stop.is_set():
                return "已停止"
            db.sync(friends)
            return f"好友名单已更新 · {len(friends)} 位好友"

        self._start("正在更新好友名单…", work)

    def _selected_friends(self):
        return [self.friend_rows[int(i)] for i in self.friend_tree.selection()
                if str(i).isdigit() and int(i) < len(self.friend_rows)]

    def probe(self, all_friends=False):
        if self.busy:
            return
        if not self._online():
            self.reciprocal_var.set(False)
            if messagebox.askyesno("需要扫码登录", "本地检测记录可以重复检查。请先扫码登录当前账号，登录后再次点击检测并确认。\n\n现在扫码登录？", default="yes", parent=self.root):
                self.login()
            return
        rows = list(self.friend_rows) if all_friends else self._selected_friends()
        if not rows:
            messagebox.showinfo("选择好友", "请先更新好友名单，并选择一位或多位需要检查的好友。", parent=self.root)
            return
        if not messagebox.askyesno("确认无痕检测", f"即将通过数据接口检测 {len(rows)} 位好友的个人信息、说说和留言板，不打开对方主页。\n\n{RISK}", default="no", parent=self.root):
            return
        try:
            delay = max(5, min(120, int(self.limit_var.get())))
        except (ValueError, tk.TclError):
            messagebox.showinfo("检查间隔", "请输入 5 到 120 秒的检测间隔。", parent=self.root)
            return
        client, db = self.client, self.db
        account = self.account
        before = len(db.events())
        self.reciprocal_var.set(False)

        def work(stop):
            count = 0
            for row in rows:
                if stop.is_set():
                    break
                self.messages.put(("status", f"检测 {count + 1}/{len(rows)} · {row['name']}（{row['uin']}）"))
                states = client.probe(row["uin"], stop=stop)
                if stop.is_set():
                    break
                db.record(row["uin"], states)
                self.messages.put(("detection", account))
                count += 1
                if count < len(rows) and stop.wait(delay):
                    break
            return count, max(0, len(db.events()) - before)

        def done(result):
            count, changes = result
            self.status_var.set(f"检测完成 · {count} 位好友 · {changes} 条新变化；可在变化历史查看")

        self._start("开始权限检测…", work, done)

    def _confirm_space_restrictions(self, rows):
        window = self._restriction_window = tk.Toplevel(self.root)
        window.title("确认不让对方看我的空间")
        window.geometry("560x430")
        window.minsize(500, 350)
        window.transient(self.root)
        window.grab_set()
        body = ttk.Frame(window, padding=18)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"当前账号 {self.account} · 共 {len(rows)} 位好友", font=("Microsoft YaHei UI", 12, "bold")).pack(anchor="w")
        ttk.Label(body, text="以下好友当前三项检测结果均为拒绝访问。将尝试加入本人空间限制名单，不会设置仅聊天。空间为所有人可见时会停止并提示，其他结果记入变化历史。", wraplength=500).pack(fill="x", pady=10)
        accepted = [False]
        buttons = ttk.Frame(body)
        buttons.pack(side="bottom", fill="x", pady=(12, 0))
        def confirm():
            accepted[0] = True
            window.destroy()
        ttk.Button(buttons, text="取消", command=window.destroy).pack(side="right")
        ttk.Button(buttons, text="确认执行", command=confirm, style="Accent.TButton").pack(side="right", padx=8)
        listing = self._tree(body, ("name", "uin", "time"), ("好友备注", "QQ 号", "检测时间"), (170, 110, 160))
        for row in rows:
            listing.insert("", "end", values=(row.get("name", row["uin"]), row["uin"], row.get("time") or "时间未记录"))
        window.bind("<Escape>", lambda event: window.destroy())
        try:
            self.root.wait_window(window)
        finally:
            self._restriction_window = None
        return accepted[0]

    def apply_restrictions(self):
        if self.busy:
            return
        if not self._online():
            messagebox.showinfo("请先登录", "请恢复保存的登录状态或扫码，再执行空间访问限制。", parent=self.root)
            return
        scope = self._selected_friends() or list(self.friend_rows)
        rows = [dict(row) for row in scope if all(row.get(key) == "拒绝" for key in STATES)]
        if not rows:
            messagebox.showinfo("没有符合条件的好友", "选中好友或当前列表中，没有主页、说说和留言板三项均明确拒绝的检测结果。", parent=self.root)
            return
        account, db, client = self.account, self.db, self.client
        if not self._confirm_space_restrictions(rows) or self.busy or account != self.account or not self._online():
            return
        def work(stop):
            from qzonewatch.core.privacy import reciprocate
            count = 0
            for row in rows:
                if stop.is_set():
                    break
                self.messages.put(("status", f"空间访问限制 {count + 1}/{len(rows)} · {row['name']}（{row['uin']}）"))
                states = {key: row[key] for key in STATES}
                outcome = reciprocate(client, row["uin"], states, stop)
                if outcome:
                    db.note(row["uin"], outcome)
                    self.messages.put(("status", f"{row['name']} · {outcome}"))
                self.messages.put(("detection", account))
                count += 1
                if outcome and ("所有人可见" in outcome or len(rows) == 1):
                    return f"{row['name']} · {outcome}"
                if count < len(rows) and stop.wait(2):
                    break
            return f"空间限制处理结束 · 已处理 {count}/{len(rows)} 位，请在变化历史查看具体结果"
        self._start("正在单独执行空间访问限制…", work)

    def open_mood_dialog(self, all_friends=False):
        if not self._online() or self.busy:
            return
        rows = list(self.friend_rows) if all_friends else self._selected_friends()
        if not rows:
            messagebox.showinfo("选择好友", "请先选中一位或多位好友，或使用抓取当前列表。", parent=self.root)
            return
        if self._mood_window is not None:
            self._mood_window.destroy()
        window = self._mood_window = tk.Toplevel(self.root)
        window.title("好友说说抓取")
        window.geometry("620x480")
        window.minsize(540, 450)
        window.transient(self.root)
        window.grab_set()
        self._mood_account = self.account
        window.protocol("WM_DELETE_WINDOW", self._close_mood_dialog)
        window.bind("<Escape>", lambda _: self.cancel() if self.busy else self._close_mood_dialog())
        body = ttk.Frame(window, padding=20)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="按好友从新到旧抓取", font=("Microsoft YaHei UI", 16, "bold")).pack(anchor="w")
        preview = "、".join(str(row.get("name") or row["uin"]) for row in rows[:3])
        if len(preview) > 100:
            preview = preview[:100] + "…"
        if len(rows) > 3:
            preview += "等"
        ttk.Label(body, text=f"本轮 {len(rows)} 位好友 · {preview}", wraplength=540).pack(anchor="w", pady=(8, 12))
        self.mood_mode_var = tk.StringVar(value="all")
        self.mood_count_var = tk.IntVar(value=100)
        self.mood_media_var = tk.BooleanVar(value=self.media_var.get())
        options = self._mood_options = ttk.Frame(body)
        options.pack(fill="x")
        ttk.Radiobutton(options, text="全部可见说说（默认）", variable=self.mood_mode_var, value="all").pack(anchor="w", pady=3)
        recent = ttk.Frame(options)
        recent.pack(fill="x", pady=3)
        ttk.Radiobutton(recent, text="每人最近", variable=self.mood_mode_var, value="recent").pack(side="left")
        ttk.Spinbox(recent, from_=1, to=1000000, textvariable=self.mood_count_var, width=9).pack(side="left", padx=6)
        ttk.Label(recent, text="条，抓完转下一人").pack(side="left")
        ttk.Radiobutton(options, text="增量补抓，遇到上次完整抓取的最新说说后转下一人", variable=self.mood_mode_var, value="incremental").pack(anchor="w", pady=3)
        ttk.Checkbutton(options, text="保存可获取的图片、视频等媒体", variable=self.mood_media_var).pack(anchor="w", pady=7)
        ttk.Label(body, text="无痕模式只请求说说列表数据接口，不打开好友主页、详情页或相册页。暂停会等待当前页保存完毕；下一人会保留当前已保存的说说。", wraplength=540, foreground="#955b17").pack(anchor="w", pady=10)
        self.mood_status_var = tk.StringVar(value="等待开始 · 每位好友独立分页，历史归档保留")
        ttk.Label(body, textvariable=self.mood_status_var, wraplength=540, style="Sub.TLabel").pack(fill="x", pady=(0, 10))
        buttons = ttk.Frame(body)
        buttons.pack(side="bottom", fill="x")
        self.mood_start_button = ttk.Button(buttons, text="开始抓取", style="Accent.TButton", command=lambda: self.start_moods(rows))
        self.mood_start_button.pack(side="left")
        self.mood_pause_button = ttk.Button(buttons, text="暂停", command=self.pause_moods, state="disabled")
        self.mood_pause_button.pack(side="left", padx=5)
        self.mood_skip_button = ttk.Button(buttons, text="保存当前页后下一人", command=self.skip_moods, state="disabled")
        self.mood_skip_button.pack(side="left")
        self.mood_stop_button = ttk.Button(buttons, text="停止", command=self.cancel, state="disabled")
        self.mood_stop_button.pack(side="right")

    def _close_mood_dialog(self):
        if self.mood_queue is not None and self.busy:
            self.cancel()
            return
        if self._mood_window is not None:
            self._mood_window.destroy()
            self._mood_window = None

    def start_moods(self, rows):
        if not self._online() or self.busy:
            return False
        if self.account != self._mood_account:
            messagebox.showinfo("账号已变更", "请在当前账号下重新选择好友。", parent=self._mood_window or self.root)
            return False
        mode = self.mood_mode_var.get()
        limit = 0
        if mode == "recent":
            try:
                limit = int(self.mood_count_var.get())
                if limit < 1 or limit > 1000000:
                    raise ValueError
            except (ValueError, tk.TclError):
                messagebox.showinfo("检查条数", "请输入 1 到 1000000 的条数。", parent=self._mood_window or self.root)
                return False
        if not messagebox.askyesno("开始无痕好友说说抓取", f"即将通过说说数据接口按顺序读取 {len(rows)} 位好友对当前账号可见的说说，不打开对方主页或详情页。\n\n是否开始？", default="no", parent=self._mood_window or self.root):
            return False
        from qzonewatch.core.moods import MoodQueue
        runner = self.mood_queue = MoodQueue()
        self._mood_paused = False
        client, db = self.client, self.db
        media = bool(self.mood_media_var.get())
        selected = [dict(row) for row in rows]
        if self._mood_window is not None:
            self.mood_start_button.configure(state="disabled")
        started = self._start("开始抓取好友说说…", lambda stop: runner.run(
            client, db, selected, stop, lambda message: self.messages.put(("status", message)),
            limit=limit, media=media, incremental=mode == "incremental"))
        if not started:
            self.mood_queue = None
        return started

    def pause_moods(self):
        if self.mood_queue is None or not self.busy:
            return
        self._mood_paused = not self._mood_paused
        if self._mood_paused:
            self.mood_queue.pause()
            text = "已请求暂停 · 等待当前页保存完毕"
        else:
            self.mood_queue.resume()
            text = "继续抓取…"
        self.mood_pause_button.configure(text="继续" if self._mood_paused else "暂停")
        self.mood_status_var.set(text)
        self.status_var.set(text)

    def skip_moods(self):
        if self.mood_queue is None or not self.busy:
            return
        accepted = self.mood_queue.skip()
        if self._mood_paused and not accepted:
            text = "已暂停，继续后将读取下一位好友"
        else:
            text = "当前页保存后转下一人" + (" · 已暂停，点击继续后读取" if self._mood_paused else "")
        self.mood_status_var.set(text)
        self.status_var.set(text)

    def _archive_options(self):
        try:
            return max(1, min(100, int(self.pages_var.get()))), bool(self.media_var.get())
        except (ValueError, tk.TclError):
            messagebox.showinfo("检查页数", "请输入 1 到 100 的归档页数。", parent=self.root)
            return None

    def archive_now(self, *, scheduled=False):
        if not self._online() or self.busy:
            return False
        options = self._archive_options()
        if options is None:
            return False
        if not scheduled and not messagebox.askyesno("确认读取个人中心动态", "将读取个人中心当前可见动态。\n\n" + RISK, default="no", parent=self.root):
            return False
        pages, media = options
        client, db = self.client, self.db

        def work(stop):
            total = new = 0
            def download_unless_cancelled(url, path):
                if stop.is_set():
                    raise InterruptedError("任务已停止")
                return client.download(url, path)
            for page in range(pages):
                if stop.is_set():
                    break
                self.messages.put(("status", f"正在归档动态 · 第 {page + 1}/{pages} 页"))
                posts = client.feed(page)
                if not posts:
                    break
                for post in posts:
                    if stop.is_set():
                        break
                    new += bool(db.save(post, download_unless_cancelled if media else None))
                    total += 1
                if page + 1 < pages and stop.wait(3):
                    break
            return f"归档完成 · 读取 {total} 条，新增 {new} 条；历史归档已保留"

        return self._start("开始归档动态…", work)

    def _toggle_timer(self):
        if not self.timer_var.get():
            self._cancel_timer()
            return
        if not self._online() or self.busy:
            self.timer_var.set(False)
            return
        try:
            minutes = int(self.interval_var.get())
            if not 10 <= minutes <= 1440:
                raise ValueError
        except (ValueError, tk.TclError):
            self.timer_var.set(False)
            messagebox.showinfo("检查定时间隔", "请输入 10 到 1440 分钟。", parent=self.root)
            return
        if not messagebox.askyesno("启用定时归档", f"程序运行期间，每 {minutes} 分钟通过数据接口读取一次个人中心动态，不打开好友主页；请保持克制并留意账号风控。关闭程序后停止，不会建立后台计划任务。\n\n是否启用？", default="no", parent=self.root):
            self.timer_var.set(False)
            return
        self._timer_seconds = minutes * 60
        self._next_run = time.monotonic() + self._timer_seconds
        self._timer_id = self.root.after(1000, self._tick)
        self.status_var.set(f"定时归档已开启 · {minutes} 分钟后首次运行")

    def _tick(self):
        self._timer_id = None
        if self.closed or not self.timer_var.get():
            return
        if time.monotonic() >= self._next_run and not self.busy and self._restriction_window is None:
            if not self._online():
                self.timer_var.set(False)
                return
            self.archive_now(scheduled=True)
            self._next_run = time.monotonic() + self._timer_seconds
        self._timer_id = self.root.after(1000, self._tick)

    def _cancel_timer(self):
        if self._timer_id is not None:
            self.root.after_cancel(self._timer_id)
            self._timer_id = None

    def cancel(self):
        if not self.busy:
            return
        self.stop.set()
        self._hide_qr()
        self.status_var.set("正在停止 · 等待当前请求结束…")

    def toggle_star(self):
        if not self.db or self.busy:
            return
        for row in self._selected_friends():
            self.db.star(row["uin"], not bool(row.get("star")))
        self._refresh()

    def search(self):
        self._post_uin = ""
        self.author_var.set("全部好友")
        self._refresh()

    def friend_posts(self, _=None):
        rows = self._selected_friends()
        if rows:
            self.filter_author(rows[0]["uin"])

    def filter_author(self, uin):
        if not str(uin).isdigit():
            return
        self._post_uin = str(uin)
        self.search_var.set(self._post_uin)
        self.post_view_var.set("timeline")
        self.notebook.select(1)
        self._refresh()
        self._post_view_changed()

    def _author_selected(self, _=None):
        uin = self._author_choices.get(self.author_var.get(), "")
        if uin:
            self.filter_author(uin)
        else:
            self.all_post_authors()

    def all_post_authors(self):
        self._post_uin = ""
        self.search_var.set("")
        self.author_var.set("全部好友")
        self._refresh()

    def _post_tab_changed(self, _=None):
        if not hasattr(self, "timeline"):
            return
        posts_visible = self.notebook.index(self.notebook.select()) == 1
        if posts_visible:
            self.risk_label.pack_forget()
            self.cards_frame.pack_forget()
        elif not self.cards_frame.winfo_manager():
            self.risk_label.pack(fill="x", before=self.toolbar)
            self.cards_frame.pack(fill="x", pady=(0, 15), before=self.toolbar)
        self._render_timeline()

    def _post_view_changed(self):
        if self.post_view_var.get() == "timeline":
            self.post_list_panes.pack_forget()
            self.timeline.pack(fill="both", expand=True)
            self._render_timeline()
        else:
            self.timeline.pack_forget()
            self.post_list_panes.pack(fill="both", expand=True)

    def _render_timeline(self):
        if (self._timeline_dirty and self.notebook.index(self.notebook.select()) == 1
                and self.post_view_var.get() == "timeline"):
            directory = self.data / self.account if self.account else None
            self.timeline.set_posts(self.post_rows, directory)
            self._timeline_dirty = False

    def cache_avatars(self):
        if self.busy or not self.db or not self.post_rows:
            return
        authors = list(dict.fromkeys(str(post.get("uin", "")) for post in self.post_rows
                                     if str(post.get("uin", "")).isdigit()))
        if not authors:
            return
        if not messagebox.askyesno("缓存头像", f"将从腾讯头像服务读取当前结果中 {len(authors)} 位作者的公开头像并保存到本账号目录。是否开始？", default="no", parent=self.root):
            return
        from qzonewatch.core.avatar_cache import cache_avatar
        directory = self.data / self.account
        def work(stop):
            saved = failed = 0
            for index, uin in enumerate(authors, 1):
                if stop.is_set():
                    break
                self.messages.put(("status", f"缓存头像 {index}/{len(authors)}"))
                try:
                    saved += bool(cache_avatar(uin, directory, stop))
                except Exception:
                    failed += 1
                if index < len(authors) and stop.wait(0.3):
                    break
            return f"头像缓存结束 · 已保存 {saved} 个，失败 {failed} 个"
        self._start("正在缓存头像…", work)

    def _refresh(self, *, detection_only=False):
        same_account = self._friend_view_account == self.account
        selected_uins = {row["uin"] for row in self._selected_friends()} if same_account else set()
        old_focus = self.friend_tree.focus()
        focused_uin = (self.friend_rows[int(old_focus)]["uin"]
                       if same_account and str(old_focus).isdigit() and int(old_focus) < len(self.friend_rows) else "")
        old_x, old_y = self.friend_tree.xview()[0], self.friend_tree.yview()[0]
        previous_uins = [r["uin"] for r in self.friend_rows]
        query = self.search_var.get().strip()
        self.friend_rows = self.db.friends(query) if self.db else []
        if self.only_star_var.get():
            self.friend_rows = [r for r in self.friend_rows if r.get("star")]
        all_posts = [] if detection_only else (self.db.posts() if self.db else [])
        if detection_only:
            activity = self._activity_by_uin
        else:
            activity = {}
            for post in all_posts:
                count, latest = activity.get(post.get("uin", ""), (0, ""))
                activity[post.get("uin", "")] = (count + 1, max(latest, post.get("time", "")))
            self._activity_by_uin = activity
        for row in self.friend_rows:
            row["archived_posts"], row["last_post_time"] = activity.get(row["uin"], (0, ""))
        if not detection_only:
            if self._post_uin and query == self._post_uin:
                self.post_rows = self.db.posts(uin=self._post_uin) if self.db else []
            else:
                self._post_uin = ""
                self.post_rows = (self.db.posts(query) if query else all_posts) if self.db else []
            self._author_choices = {"全部好友": ""}
            author_names = {}
            for post in all_posts:
                uin = str(post.get("uin", ""))
                if uin.isdigit():
                    author_names[uin] = str(post.get("name") or uin)
            if self._post_uin and self._post_uin not in author_names:
                friend = next((row for row in self.db.friends() if row["uin"] == self._post_uin), None) if self.db else None
                author_names[self._post_uin] = str(friend.get("name") or self._post_uin) if friend else self._post_uin
            for uin, name in sorted(author_names.items(), key=lambda pair: (pair[1], pair[0])):
                self._author_choices[f"{name}（{uin}）"] = uin
            self.author_box.configure(values=tuple(self._author_choices))
            self.author_var.set(next((label for label, uin in self._author_choices.items()
                                     if uin == self._post_uin), "全部好友"))
            if self._timeline_account != self.account:
                self.timeline.set_posts([], self.data / self.account if self.account else None)
                self._timeline_account = self.account
            self._timeline_dirty = True
        self.event_rows = self.db.events() if self.db else []
        if query:
            self.event_rows = [r for r in self.event_rows if query.casefold() in " ".join(str(v) for v in r.values()).casefold()]
        for tree, rows in ((self.friend_tree, self.friend_rows), (self.post_tree, self.post_rows), (self.event_tree, self.event_rows)):
            if detection_only and tree is self.post_tree:
                continue
            incremental = detection_only and (tree is self.event_tree or previous_uins == [r["uin"] for r in self.friend_rows])
            if not incremental:
                tree.delete(*tree.get_children())
            for index, row in enumerate(rows):
                if tree is self.friend_tree:
                    values = ("★" if row.get("star") else "", row["name"], row["uin"], *(row.get(s, "待检测") for s in STATES), row.get("status", "待检测"), row.get("time", ""), row["archived_posts"], row["last_post_time"])
                elif tree is self.post_tree:
                    values = (row.get("name", ""), row.get("uin", ""), row.get("time", ""), str(row.get("text", "")).replace("\n", " ")[:250])
                else:
                    values = tuple(row.get(k, "") for k in ("time", "name", "uin", "event"))
                iid = str(index)
                if incremental and tree.exists(iid):
                    if tuple(str(v) for v in tree.item(iid, "values")) != tuple(str(v) for v in values):
                        tree.item(iid, values=values)
                else:
                    tree.insert("", "end", iid=iid, values=values)
            if incremental:
                for iid in tree.get_children():
                    if int(iid) >= len(rows):
                        tree.delete(iid)
        self._friend_view_account = self.account
        for index, row in enumerate(self.friend_rows):
            if row["uin"] in selected_uins:
                self.friend_tree.selection_add(str(index))
            if row["uin"] == focused_uin:
                self.friend_tree.focus(str(index))
        if same_account:
            self.friend_tree.xview_moveto(old_x)
            self.friend_tree.yview_moveto(old_y)
        friends = self.db.friends() if self.db else []
        values = {
            "friends": len(friends),
            "restricted": sum(any(row.get(s) == "拒绝" for s in STATES) for row in friends),
            "pending": sum(any(row.get(s) in ("未知", "待检测", "未检测", None, "") for s in STATES) for row in friends),
            "posts": self.card_values["posts"].get() if detection_only else len(all_posts),
            "events": len(self.db.events()) if self.db else 0,
        }
        for key, value in values.items():
            self.card_values[key].set(str(value))
        if not detection_only:
            self._set_detail("")
        self._controls()
        if not detection_only:
            self._render_timeline()

    def _set_detail(self, text):
        self.detail.configure(state="normal")
        self.detail.delete("1.0", "end")
        self.detail.insert("1.0", text)
        self.detail.configure(state="disabled")

    def _selected_post(self):
        selected = self.post_tree.selection()
        return self.post_rows[int(selected[0])] if selected else None

    def show_post(self, _=None):
        post = self._selected_post()
        if post:
            text = f"{post.get('name', '')}（{post.get('uin', '')}）  {post.get('time', '')}\n\n{post.get('text', '')}"
            if post.get("text_truncated"):
                text += "\n\n提示：说说列表只返回了部分长文，当前正文可能不完整。"
            for key, label in (("comments", "评论"), ("likes", "点赞"), ("files", "本地媒体")):
                if post.get(key):
                    text += f"\n\n{label}\n{post[key]}"
            self._set_detail(text)

    def open_media(self):
        post = self._selected_post()
        if not post or not post.get("files"):
            messagebox.showinfo("本地媒体", "该动态暂无已下载媒体。可勾选保存媒体后重新归档。", parent=self.root)
            return
        base = (self.data / self.account).resolve()
        for value in post["files"]:
            path = Path(value).resolve()
            if path.is_relative_to(base) and path.is_file():
                os.startfile(str(path.parent))
                return
        messagebox.showinfo("本地媒体", "找不到该动态的本地媒体文件。", parent=self.root)

    def export(self):
        if not self.db:
            return
        index = self.notebook.index(self.notebook.select())
        rows = (self.friend_rows, self.post_rows, self.event_rows)[index]
        if not rows:
            messagebox.showinfo("导出", "当前列表没有数据。", parent=self.root)
            return
        path = filedialog.asksaveasfilename(parent=self.root, title="导出当前列表", defaultextension=".csv", filetypes=[("CSV（Excel 可打开）", "*.csv")], initialdir=str(self.db.export_dir()), initialfile=("好友权限", "动态归档", "变化历史")[index] + ".csv")
        if path:
            from qzonewatch.core.archive import export
            try:
                export(Path(path), rows)
                self.db.remember_export(Path(path))
            except OSError:
                messagebox.showerror("导出失败", "文件无法写入，请检查路径或关闭占用文件的程序。", parent=self.root)
            else:
                self.status_var.set("列表已导出为 CSV，可用 Excel 打开")

    def open_export_dir(self):
        if not self.db:
            return
        try:
            folder = Path(self.db.export_dir())
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        except OSError:
            messagebox.showerror("打开目录失败", "目录无法打开，请检查路径和访问权限。", parent=self.root)

    def _close(self):
        self.closed = True
        self.stop.set()
        self.timer_var.set(False)
        self._cancel_timer()
        if self._pump_id is not None:
            self.root.after_cancel(self._pump_id)
        self._hide_qr()
        if self._startup_id is not None:
            self.root.after_cancel(self._startup_id)
        self.root.destroy()


def main():
    if "--tk" not in sys.argv:
        try:
            from qzonewatch.desktop.webui_window import run as run_webui
        except Exception:
            run_webui = None
        if run_webui is not None:
            run_webui(debug="--debug" in sys.argv)
            return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
