"""Local-only media previews used by the archive timeline."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import queue
import shutil
import tempfile
import tkinter as tk
from tkinter import messagebox

from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageTk


_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="timeline-images")
_IMAGE_FORMATS = {"JPEG", "PNG", "GIF", "WEBP", "BMP", "TIFF"}
_MAX_BYTES = 128 * 1024 * 1024
_MAX_PIXELS = 36_000_000


def _local(value, account_dir):
    if account_dir is None or not isinstance(value, (str, Path)):
        return None
    try:
        base = Path(account_dir).resolve(strict=True)
        path = Path(value).resolve(strict=True)
        if path.is_relative_to(base) and path.is_file() and 0 < path.stat().st_size <= _MAX_BYTES:
            return path
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _kind(path):
    try:
        with path.open("rb") as stream:
            header = stream.read(48)
        if header.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM", b"II*\x00", b"MM\x00*")) or (header[:4] == b"RIFF" and header[8:12] == b"WEBP"):
            return "image"
        # ISO Base Media File Format, used by MP4 and MOV. Never invoke an
        # arbitrary associated file type based on an untrusted filename.
        if len(header) >= 16 and header[4:8] == b"ftyp" and header[8:12] in {b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V ", b"qt  ", b"dash", b"MSNV"}:
            return "video"
    except OSError:
        pass
    return "unknown"


def _load_image(path, bound, max_pixels=_MAX_PIXELS):
    with Image.open(path) as source:
        if source.format not in _IMAGE_FORMATS or source.width * source.height > max_pixels:
            raise ValueError("图片尺寸超出预览范围")
        source.draft("RGB", bound)
        image = ImageOps.exif_transpose(source)
        image.thumbnail(bound, Image.Resampling.LANCZOS)
        return image.convert("RGB").copy()


def _prepare_video(path, account_dir):
    path = _local(path, account_dir)
    if path is None or _kind(path) != "video":
        raise ValueError("视频格式无效")
    if path.suffix.lower() in {".mp4", ".mov", ".m4v"}:
        return path
    folder = account_dir / "preview"
    folder.mkdir(exist_ok=True)
    if not folder.resolve().is_relative_to(account_dir):
        raise ValueError("媒体目录无效")
    key = hashlib.sha256((str(path) + str(path.stat().st_mtime_ns)).encode()).hexdigest()
    playable = folder / (key + ".mp4")
    if playable.exists() and (not playable.resolve().is_relative_to(account_dir) or playable.is_symlink()):
        raise ValueError("媒体目录无效")
    if not playable.exists() or playable.stat().st_size != path.stat().st_size:
        descriptor, temporary = tempfile.mkstemp(prefix="video-", suffix=".part", dir=folder)
        os.close(descriptor)
        try:
            shutil.copyfile(path, temporary)
            Path(temporary).replace(playable)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return playable


def avatar_photo(master, post, account_dir, size=44):
    """Use a safe cached avatar, otherwise draw a stable initial avatar."""
    size = max(24, min(128, int(size)))
    uin = str(post.get("uin", ""))
    avatar = None
    if account_dir is not None and uin.isdigit():
        path = _local(Path(account_dir) / "avatars" / (uin + ".png"), account_dir)
        if path is not None and path.stat().st_size <= 2 * 1024 * 1024:
            try:
                avatar = ImageOps.fit(_load_image(path, (size * 2, size * 2), 1_000_000), (size * 2, size * 2))
            except (OSError, ValueError, Image.DecompressionBombError):
                pass
    scale = size * 2
    if avatar is None:
        colors = ("#4776ca", "#4e8b93", "#9069ab", "#bd7c58", "#627da6")
        color = colors[hashlib.sha256(uin.encode()).digest()[0] % len(colors)]
        avatar = Image.new("RGB", (scale, scale), color)
        text = str(post.get("name") or uin or "友").strip()[:1] or "友"
        font = None
        for name in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/arial.ttf"):
            try:
                font = ImageFont.truetype(name, int(scale * .43))
                break
            except OSError:
                continue
        draw = ImageDraw.Draw(avatar)
        try:
            draw.text((scale / 2, scale / 2), text, fill="white", font=font, anchor="mm")
        except (UnicodeError, ValueError):
            draw.text((scale / 2, scale / 2), "Q", fill="white", font=font, anchor="mm")
    mask = Image.new("L", (scale, scale), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, scale - 1, scale - 1), fill=255)
    result = Image.new("RGB", (scale, scale), "white")
    result.paste(avatar, (0, 0), mask)
    result = result.resize((size, size), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(result, master=master)


class MediaGrid(tk.Frame):
    """A bounded image grid. URLs are displayed as placeholders, never fetched."""
    def __init__(self, parent, post, account_dir):
        super().__init__(parent, background="white")
        self.account_dir = Path(account_dir).resolve() if account_dir is not None else None
        self.entries = []
        self.images = []
        self.buttons = []
        self._futures = []
        self._results = queue.Queue()
        self._poll_id = None
        self._resize_id = None
        self._closed = False
        self._pending = 0
        self._last_width = 0
        self._viewers = []
        seen = set()
        for value in post.get("files", []) or []:
            path = _local(value, self.account_dir)
            if path is not None and path not in seen:
                seen.add(path)
                self.entries.append((path, _kind(path)))
        self.picture_paths = [path for path, kind in self.entries if kind == "image"]
        self._shown = self.entries[:9]
        self._previews = {}
        for index, (path, kind) in enumerate(self._shown):
            label = {"image": "正在加载图片…", "video": "▶ 播放本地视频", "unknown": "此文件暂不支持预览"}[kind]
            button = tk.Button(self, text=label, background="#edf2f8", activebackground="#e1ebfa", foreground="#44617b", relief="flat", borderwidth=0, cursor="hand2" if kind != "unknown" else "arrow", font=("Microsoft YaHei UI", 10), takefocus=kind != "unknown", wraplength=140,
                               command=lambda i=index: self.open_item(i))
            button.grid(row=index // 3, column=index % 3, padx=(0, 6), pady=(0, 6), sticky="nsew")
            button.bind("<Return>", lambda event, i=index: self.open_item(i))
            self.buttons.append(button)
            if kind == "image":
                self._pending += 1
                future = _POOL.submit(_load_image, path, (480, 340))
                future.add_done_callback(lambda item, i=index: self._results.put((i, item)))
                self._futures.append(future)
        total = max(len(self.entries), len(post.get("media", []) or []), len(post.get("files", []) or []))
        if len(self.entries) > 9:
            tk.Button(self, text=f"查看其余 {len(self.entries) - 9} 项媒体  ›", command=self._open_more, foreground="#3572b9", background="white", activebackground="#edf2f8", relief="flat", cursor="hand2").grid(row=3, column=0, columnspan=3, sticky="w")
        if total > len(self.entries):
            tk.Label(self, text=f"{total - len(self.entries)} 项媒体尚未下载或已移走", foreground="#7c8795", background="white", anchor="w").grid(row=4, column=0, columnspan=3, sticky="w")
        elif not self.entries and post.get("files"):
            tk.Label(self, text="本地媒体已移走或无法读取", foreground="#7c8795", background="white").grid(row=0, column=0, sticky="w")
        self.bind("<Configure>", self._on_resize)
        self.bind("<Destroy>", self._destroyed, add="+")
        self._poll_id = self.after(35, self._poll)
        self._layout(480)

    def _on_resize(self, event):
        if event.width > 1 and abs(event.width - self._last_width) > 2:
            if self._resize_id is not None:
                self.after_cancel(self._resize_id)
            self._resize_id = self.after(60, lambda: self._layout(event.width))

    def _layout(self, width):
        if self._resize_id is not None:
            self.after_cancel(self._resize_id)
        self._resize_id = None
        if self._closed:
            return
        self._last_width = width
        single = len(self._shown) == 1
        columns = max(1, min(3,len(self._shown)))
        target = (max(80, min(480, width - 6)), 340) if single else (max(64, min(154, (width - 6*columns) // columns)),) * 2
        self.images.clear()
        for index, button in enumerate(self.buttons):
            if index in self._previews:
                image = self._previews[index].copy()
                image.thumbnail(target, Image.Resampling.LANCZOS)
                if not single:
                    image = ImageOps.pad(image, target, color="#edf2f8")
                photo = ImageTk.PhotoImage(image, master=self)
                self.images.append(photo)
                button.configure(image=photo, text="", width=image.width, height=image.height)
            else:
                # Pixel dimensions via a blank image keep video and broken-file
                # tiles aligned without basing their width on font metrics.
                blank = ImageTk.PhotoImage(Image.new("RGB", (target[0], min(target[1], 130)), "#edf2f8"), master=self)
                self.images.append(blank)
                button.configure(image=blank, compound="center", width=target[0], height=min(target[1], 130), wraplength=max(60, target[0]-12))

    def _poll(self):
        self._poll_id = None
        if self._closed:
            return
        changed = False
        while not self._results.empty():
            index, future = self._results.get()
            self._pending -= 1
            if index == "video":
                try:
                    playable = _local(future.result(), self.account_dir)
                    if playable is None or playable.suffix.lower() not in {".mp4", ".mov", ".m4v"} or _kind(playable) != "video":
                        raise ValueError("视频格式无效")
                    os.startfile(str(playable))
                except (OSError, ValueError):
                    messagebox.showerror("播放失败", "无法打开本地视频，请检查播放器或重新归档文件。", parent=self)
                continue
            try:
                self._previews[index] = future.result()
            except Exception:
                self.buttons[index].configure(text="图片损坏或尺寸过大")
            changed = True
        if changed:
            self._layout(self.winfo_width() if self.winfo_width() > 1 else 480)
        if self._pending:
            self._poll_id = self.after(35, self._poll)

    def open_item(self, index):
        if self._closed or not 0 <= index < len(self._shown):
            return
        path, kind = self._shown[index]
        if _local(path, self.account_dir) is None:
            messagebox.showinfo("本地媒体", "文件已移走或无法读取。", parent=self)
            return
        if kind == "image":
            viewer = ImageViewer(self.winfo_toplevel(), self.picture_paths, self.picture_paths.index(path), self.account_dir)
            self._viewers.append(viewer)
            return viewer
        if kind == "video":
            self._pending += 1
            future = _POOL.submit(_prepare_video, path, self.account_dir)
            future.add_done_callback(lambda item: self._results.put(("video", item)))
            self._futures.append(future)
            if self._poll_id is None:
                self._poll_id = self.after(35, self._poll)

    def _open_more(self):
        window = tk.Toplevel(self.winfo_toplevel())
        window.title("更多本地媒体")
        window.configure(background="white")
        self._viewers.append(window)
        tk.Label(window, text="点击图片放大，视频使用系统播放器", background="white", foreground="#65758b").pack(padx=16,pady=12)
        grid = MediaGrid(window, {"files":[str(path) for path,_ in self.entries[9:]]}, self.account_dir)
        grid.pack(padx=16,pady=(0,16),anchor="w")
        window.bind("<Escape>",lambda event:window.destroy())
        return window

    def _destroyed(self, event):
        if event.widget is not self:
            return
        self._closed = True
        for callback in (self._poll_id, self._resize_id):
            if callback is not None:
                self.after_cancel(callback)
        for future in self._futures:
            future.cancel()
        for viewer in self._viewers:
            if viewer.winfo_exists():
                viewer.destroy()
        self._viewers.clear()
        self.images.clear()
        self._previews.clear()


class ImageViewer(tk.Toplevel):
    def __init__(self, parent, paths, index, account_dir):
        super().__init__(parent)
        self.paths, self.index, self.account_dir = list(paths), index, account_dir
        self.title("本地图片")
        self.geometry("920x730")
        self.minsize(360, 300)
        self.configure(background="#18202c")
        bar = self.bar = tk.Frame(self, background="#18202c")
        bar.pack(side="bottom", fill="x", pady=10)
        self.previous_button = tk.Button(bar, text="‹ 上一张", command=lambda: self.move(-1))
        self.previous_button.pack(side="left", padx=14)
        self.next_button = tk.Button(bar, text="下一张 ›", command=lambda: self.move(1))
        self.next_button.pack(side="right", padx=14)
        self.counter = tk.Label(bar, background="#18202c", foreground="white")
        self.counter.pack(side="left", fill="x", expand=True)
        self.label = tk.Label(self, background="#18202c", foreground="white", text="正在加载…", width=1, height=1)
        self.label.pack(fill="both", expand=True)
        self.bind("<Left>", lambda event: self.move(-1))
        self.bind("<Right>", lambda event: self.move(1))
        self.bind("<Escape>", lambda event: self.destroy())
        self.bind("<Destroy>", self._destroyed, add="+")
        self._generation = 0
        self._results = queue.Queue()
        self._poll_id = None
        self._resize_id = None
        self._future = None
        self._closed = False
        self._pending = 0
        self.photo = None
        self._source = None
        self.label.bind("<Configure>", self._on_resize)
        self.show()
        self.focus_set()

    def move(self, change):
        self.index = (self.index + change) % len(self.paths)
        self.show()

    def show(self):
        self._generation += 1
        generation = self._generation
        self.counter.configure(text=f"{self.index + 1} / {len(self.paths)}")
        self.label.configure(image="", text="正在加载…")
        self.photo = None
        self._source = None
        if self._future is not None:
            self._future.cancel()
        path = _local(self.paths[self.index], self.account_dir)
        if path is None or _kind(path) != "image":
            self.label.configure(text="图片已移走或无法读取")
            return
        bound = (max(300, min(1500, self.winfo_screenwidth()-100)), max(220, min(1100, self.winfo_screenheight()-180)))
        self._pending += 1
        self._future = _POOL.submit(_load_image, path, bound)
        self._future.add_done_callback(lambda future: self._results.put((generation, future)))
        if self._poll_id is None:
            self._poll_id = self.after(30, self._poll)

    def _poll(self):
        self._poll_id = None
        if self._closed:
            return
        while not self._results.empty():
            generation, future = self._results.get()
            self._pending -= 1
            if generation != self._generation:
                continue
            try:
                self._source = future.result()
                self._render()
            except Exception:
                self.label.configure(image="", text="图片损坏或尺寸过大，无法预览")
        if self._pending:
            self._poll_id = self.after(30, self._poll)

    def _on_resize(self, event):
        if self._resize_id is not None:
            self.after_cancel(self._resize_id)
        self._resize_id = self.after(35, self._render)

    def _render(self):
        if self._resize_id is not None:
            self.after_cancel(self._resize_id)
        self._resize_id = None
        if self._closed or self._source is None:
            return
        bound = (max(1,self.label.winfo_width()-16), max(1,self.label.winfo_height()-16))
        if min(bound) < 2:
            return
        image = self._source.copy()
        image.thumbnail(bound, Image.Resampling.LANCZOS)
        self.photo = ImageTk.PhotoImage(image, master=self)
        self.label.configure(image=self.photo, text="")

    def _destroyed(self, event):
        if event.widget is not self:
            return
        self._closed = True
        for callback in (self._poll_id,self._resize_id):
            if callback is not None:
                self.after_cancel(callback)
        if self._future is not None:
            self._future.cancel()
        self.photo = None
        self._source = None
