"""Offline acceptance of local previews, lightbox and constrained media launch."""
import gc
from concurrent.futures import Future
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from PIL import Image

from qzonewatch.desktop import timeline_media as media


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name) / "10001"
        self.base.mkdir()
        self.root = tk.Tk()
        self.root.geometry("620x650")
        self.root.attributes("-alpha", 0)
        self.grids = []

    def tearDown(self):
        for grid in self.grids:
            for future in grid._futures:
                try:
                    future.result(timeout=4)
                except Exception:
                    pass
        self.root.destroy()
        self.grids.clear()
        self.root = None
        gc.collect()
        self.temp.cleanup()

    def picture(self, name="one.jpg", size=(400, 250), color="red"):
        path = self.base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, color).save(path, format="PNG" if path.suffix==".bin" else None)
        return path

    def grid(self, files=(), urls=()):
        grid = media.MediaGrid(self.root, {"files": [str(p) for p in files], "media": list(urls)}, self.base)
        grid.pack(fill="x")
        self.grids.append(grid)
        self.root.update()
        return grid

    def pump(self, predicate):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return
            time.sleep(.01)
        self.fail("preview did not become ready")

    def test_single_image_ratio_resize_and_keyboard_lightbox(self):
        a = self.picture(size=(600, 300))
        b = self.picture("two.png", (300, 600), "blue")
        grid = self.grid([a, b])
        self.pump(lambda: len(grid._previews)==2)
        viewer = grid.open_item(0)
        self.pump(lambda: viewer.photo is not None)
        self.assertEqual(viewer.index, 0)
        viewer.move(1)
        self.pump(lambda: viewer.photo is not None)
        self.assertEqual(viewer.index, 1)
        self.assertIn("2 / 2", viewer.counter.cget("text"))
        self.assertTrue(viewer.bind("<Escape>"))
        grid.destroy()
        self.root.update()
        self.assertFalse(viewer.winfo_exists())

    def test_single_photo_preserves_aspect_and_grid_is_bounded_to_nine(self):
        path = self.picture(size=(600, 300))
        single = self.grid([path])
        self.pump(lambda: bool(single._previews))
        single._layout(300)
        self.assertEqual(single.images[0].width(), 294)
        self.assertEqual(single.images[0].height(), 147)
        paths = [self.picture(f"img-{i}.jpg") for i in range(11)]
        grid = self.grid(paths)
        self.pump(lambda: len(grid._previews)==9)
        self.assertEqual(len(grid.buttons), 9)
        self.assertEqual(len(grid.picture_paths), 11)
        self.assertTrue(any("其余 2" in str(child.cget("text")) for child in grid.winfo_children()))
        grid._layout(290)
        self.assertLessEqual(sum(image.width() for image in grid.images[:3])+18,290)

    def test_missing_external_and_broken_files_are_not_launched(self):
        outside = Path(self.temp.name) / "outside.jpg"
        Image.new("RGB", (10,10)).save(outside)
        executable = self.base / "surprise.exe"
        executable.write_bytes(b"MZ"+b"x"*200)
        broken = self.base / "broken.png"
        broken.write_bytes(b"\x89PNG\r\n\x1a\n"+b"broken")
        grid = self.grid([outside, self.base/"missing.jpg", executable, broken], ["https://example.com/a.jpg"])
        self.pump(lambda: all(f.done() for f in grid._futures) and "损坏" in grid.buttons[1].cget("text"))
        self.assertEqual(len(grid.entries), 2)
        self.assertEqual(grid.entries[0][1], "unknown")
        with patch("qzonewatch.desktop.timeline_media.os.startfile") as start:
            grid.open_item(0)
            self.root.update()
        start.assert_not_called()
        self.assertTrue(any("尚未下载" in str(child.cget("text")) for child in grid.winfo_children()))

    def test_bin_images_work_and_large_decode_is_rejected(self):
        path = self.picture("photo.bin")
        self.assertEqual(media._kind(path), "image")
        self.assertEqual(media._load_image(path,(100,100)).size,(100,63))
        with self.assertRaises(ValueError):
            media._load_image(path,(100,100),max_pixels=10)

    def test_video_bin_is_normalized_and_only_validated_path_is_opened(self):
        video = self.base / "video.bin"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42"+b"\x00"*100)
        grid = self.grid([video])
        self.assertEqual(grid.entries[0][1], "video")
        with patch("qzonewatch.desktop.timeline_media.os.startfile") as start:
            grid.open_item(0)
            self.pump(lambda: start.called)
            opened = Path(start.call_args.args[0])
        self.assertEqual(opened.suffix,".mp4")
        self.assertTrue(opened.is_relative_to(self.base))
        self.assertEqual(opened.read_bytes(),video.read_bytes())

    def test_avatar_uses_safe_local_cache_and_missing_uses_initial(self):
        path = self.picture("avatars/12345.png", (80,80), "green")
        self.assertEqual(media._local(path,self.base),path)
        photo = media.avatar_photo(self.root,{"uin":"12345","name":"中文好友"},self.base)
        fallback = media.avatar_photo(self.root,{"uin":"../outside","name":"中"},self.base)
        self.assertEqual((photo.width(),photo.height()),(44,44))
        self.assertEqual(fallback.width(),44)
        self.assertIsNone(media._local(path,None))

    def test_tenth_video_is_reachable_and_two_image_width_is_stable(self):
        paths=[self.picture(f"photo-{i}.png") for i in range(9)]
        video=self.base/"tenth.bin"
        video.write_bytes(b"\x00\x00\x00\x18ftypmp42"+b"\x00"*100)
        grid=self.grid(paths+[video])
        extra=grid._open_more()
        self.root.update()
        child=next(item for item in extra.winfo_children() if isinstance(item,media.MediaGrid))
        self.grids.append(child)
        self.assertEqual(child.entries,[(video,"video")])
        with patch("qzonewatch.desktop.timeline_media.os.startfile") as start:
            child.open_item(0)
            self.pump(lambda:start.called)
        pair=self.grid(paths[:2])
        self.pump(lambda:len(pair._previews)==2)
        pair.pack_configure(fill="none",anchor="w")
        pair._layout(320)
        for _ in range(10):
            self.root.update()
            time.sleep(.02)
        self.assertGreaterEqual(pair.images[0].width(),150)

    def test_destroy_cancels_callbacks_and_does_not_take_global_scroll(self):
        grid=self.grid([self.picture()])
        self.assertFalse(grid.bind_all("<MouseWheel>"))
        grid.destroy()
        self.root.update()
        self.assertTrue(grid._closed)

    def test_completed_future_waits_for_delayed_callback_result(self):
        grid=self.grid([self.picture()])
        self.pump(lambda:bool(grid._previews))
        grid._previews.clear()
        completed=Future()
        completed.set_result(Image.new("RGB",(20,10),"green"))
        grid._futures=[completed]
        grid._pending=1
        self.root.after(70,lambda:grid._results.put((0,completed)))
        grid._poll()
        self.pump(lambda:bool(grid._previews))
        self.assertEqual(grid._pending,0)

    def test_portrait_lightbox_resizes_without_rereading_and_controls_stay_visible(self):
        path=self.picture("portrait.jpg",(1200,1600))
        grid=self.grid([path,self.picture("next.jpg")])
        viewer=grid.open_item(0)
        self.pump(lambda:viewer.photo is not None)
        source=viewer._source
        with patch("qzonewatch.desktop.timeline_media._load_image",side_effect=AssertionError("resize must use decoded source")):
            for geometry in ("360x300","1200x850","400x340"):
                viewer.geometry(geometry)
                self.root.update()
                self.pump(lambda:viewer._resize_id is None)
                self.assertIs(viewer._source,source)
                self.assertLessEqual(viewer.photo.width(),viewer.label.winfo_width())
                self.assertLessEqual(viewer.photo.height(),viewer.label.winfo_height())
                for control in (viewer.counter,viewer.previous_button,viewer.next_button):
                    self.assertTrue(control.winfo_ismapped())
                    self.assertLessEqual(control.winfo_rooty()+control.winfo_height(),viewer.winfo_rooty()+viewer.winfo_height())
                    self.assertLessEqual(control.winfo_rootx()+control.winfo_width(),viewer.winfo_rootx()+viewer.winfo_width())
        viewer.next_button.invoke()
        self.pump(lambda:viewer.photo is not None)
        self.assertEqual(viewer.index,1)

    def test_resize_callback_is_cancelled_before_direct_layout_and_destroy(self):
        errors=[]
        self.root.tk.createcommand("record_media_bgerror",errors.append)
        self.root.tk.eval("proc bgerror {message} {record_media_bgerror $message}")
        grid=self.grid([self.picture()])
        self.pump(lambda:bool(grid._previews))
        from types import SimpleNamespace
        grid._on_resize(SimpleNamespace(width=470))
        callback=grid._resize_id
        self.assertIn(callback,self.root.tk.call("after","info"))
        grid._layout(460)
        self.assertNotIn(callback,self.root.tk.call("after","info"))
        viewer=grid.open_item(0)
        self.pump(lambda:viewer.photo is not None)
        viewer.geometry("400x300")
        self.root.update()
        grid._on_resize(SimpleNamespace(width=450))
        grid.destroy()
        until=time.monotonic()+.15
        while time.monotonic()<until:
            self.root.update()
            time.sleep(.01)
        self.assertEqual(errors,[])


if __name__ == "__main__":
    unittest.main()
