import csv
import json
import tempfile
import threading
import unittest
from pathlib import Path

from qzonewatch.core.archive import Archive, MODULES, export


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Archive(self.root, "10001")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def post(self, **extra):
        value = {"id": "post1", "uin": "20001", "name": "小明", "time": "2026-12-23 14:20:00",
                 "text": "第一条动态", "media": [], "comments": [{"text": "好"}], "likes": ["30001"]}
        value.update(extra)
        return value

    def test_snapshot_empty_and_returning_friend(self):
        self.store.sync({"20001": "小明", "20002": "张三"})
        self.assertEqual(self.store.events(), [])
        self.store.star("20001", True)
        with self.assertRaises(ValueError):
            self.store.sync({})
        self.assertEqual(len(self.store.friends()), 2)
        self.store.sync({"20001": "新备注", "20003": "李四"})
        self.assertEqual(len(self.store.events()), 2)
        self.assertTrue(self.store.friends("新备注")[0]["star"])
        self.store.sync({"20001": "新备注", "20002": "张三"})
        self.assertIn("重新出现", self.store.events()[1]["event"])

    def test_unknown_does_not_replace_permission_baseline(self):
        self.store.sync({"20001": "小明"})
        self.store.record("20001", dict.fromkeys(MODULES, "开放"))
        self.assertEqual(self.store.friends()[0]["status"], "正常开放")
        self.store.record("20001", {"说说": "空"})
        self.assertEqual(self.store.events(), [])
        self.store.record("20001", {"说说": "未知"})
        self.assertEqual(self.store.friends()[0]["status"], "待复查")
        self.assertEqual(self.store.events(), [])
        self.store.record("20001", {"说说": "拒绝"})
        self.assertEqual(self.store.friends()[0]["status"], "部分开放")
        self.assertEqual(len(self.store.events()), 1)
        self.store.record("20001", dict.fromkeys(MODULES, "拒绝"))
        self.assertEqual(self.store.friends()[0]["status"], "拒绝访问")
        self.store.record("20001", {"主页": "空"})
        self.assertIn("变为可访问", self.store.events()[0]["event"])

    def test_legacy_album_state_is_preserved_but_excluded_from_results(self):
        self.store.sync({"20001": "小明"})
        old_states = dict.fromkeys(MODULES, "开放")
        old_states["相册"] = "拒绝"
        encoded = json.dumps(old_states, ensure_ascii=False)
        with self.store._db:
            self.store._db.execute("UPDATE friends SET states=?,baseline=? WHERE uin=?",
                                   (encoded, encoded, "20001"))
        self.store.note("20001", "相册由可访问变为拒绝访问")
        row = self.store.friends()[0]
        self.assertEqual(row["status"], "正常开放")
        self.assertNotIn("相册", row)
        self.assertEqual(self.store.stats()["restricted"], 0)
        self.assertEqual(self.store.stats()["pending"], 0)
        target = self.root / "legacy.csv"
        export(target, [row])
        with target.open(encoding="utf-8-sig", newline="") as handle:
            self.assertNotIn("相册", next(csv.reader(handle)))
        self.store.record("20001", dict.fromkeys(MODULES, "拒绝"))
        self.assertEqual(self.store.friends()[0]["status"], "拒绝访问")
        self.assertEqual(len(self.store.events()), 4)
        raw = self.store._db.execute("SELECT states FROM friends WHERE uin=?", ("20001",)).fetchone()[0]
        self.assertEqual(json.loads(raw)["相册"], "拒绝")
        self.assertIn("相册", self.store.events()[-1]["event"])
        with self.assertRaises(ValueError):
            self.store.record("20001", {"相册": "开放"})

    def test_archive_dedup_retention_search_and_media_retry(self):
        calls = []

        def failure(url, path):
            calls.append(url)
            path.write_bytes(b"partial")
            raise OSError("mock network error")

        def success(url, path):
            calls.append(url)
            path.write_bytes(b"image data")

        post = self.post(media=["https://qpic.cn/a.jpg", "https://qpic.cn/a.jpg"])
        self.assertTrue(self.store.save(post, failure))
        self.assertEqual(self.store.stats()["media_pending"], 1)
        self.assertFalse(list(self.store.root.rglob("*.part")))
        self.assertFalse(self.store.save(post, success))
        self.assertFalse(self.store.save(post, success))
        self.assertEqual(len(calls), 2)
        found = self.store.posts("第一条", "20001")
        self.assertEqual(len(found), 1)
        self.assertEqual(len(found[0]["files"]), 1)
        self.assertEqual(found[0]["comments"], post["comments"])
        self.assertEqual(found[0]["likes"], post["likes"])
        # A later shorter feed cannot erase an existing post.
        self.store.save(self.post(id="post2"))
        self.assertEqual(len(self.store.posts()), 2)
        Path(found[0]["files"][0]).unlink()
        self.assertEqual(self.store.stats()["media_pending"], 1)
        self.store.save(post, success)
        self.assertEqual(self.store.stats()["media"], 1)

    def test_account_isolation_persistence_and_invalid_paths(self):
        self.store.save(self.post())
        other = Archive(self.root, "10002")
        self.assertEqual(other.posts(), [])
        other.close()
        reopened = Archive(self.root, "10001")
        self.assertEqual(len(reopened.posts()), 1)
        reopened.close()
        with self.assertRaises(ValueError):
            Archive(self.root, "../escape")

    def test_threaded_saves_and_same_id_different_authors(self):
        errors = []

        def save(i):
            try:
                self.store.save(self.post(id=str(i % 10)))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=save, args=(i,)) for i in range(50)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.store.posts()), 10)
        self.store.save(self.post(id="0", uin="20002"))
        self.assertEqual(len(self.store.posts()), 11)

    def test_csv_bom_and_formula_injection(self):
        path = self.root / "导出.csv"
        export(path, [{"备注": "=HYPERLINK(1)", "动态": "  +1", "QQ": "10001"},
                      {"备注": "\t@SUM(1)", "动态": "普通文字", "QQ": "10002"}])
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbf"))
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(rows[0]["备注"], "'=HYPERLINK(1)")
        self.assertEqual(rows[0]["动态"], "'  +1")
        self.assertEqual(rows[1]["备注"], "'\t@SUM(1)")

    def test_note_uses_friend_remark_and_persists(self):
        self.store.sync({"20001": "小明"})
        self.store.note("20001", "对等限制结果尚未确认")
        self.assertEqual(self.store.events()[0]["name"], "小明")
        self.assertEqual(self.store.events()[0]["event"], "对等限制结果尚未确认")

    def test_export_folder_is_persistent_isolated_and_falls_back(self):
        self.assertEqual(self.store.export_dir(), self.store.root)
        target = self.root / "exports" / "list.csv"
        with self.assertRaises(ValueError):
            self.store.remember_export(target)
        export(target, [{"QQ": "20001"}])
        self.store.remember_export(target)
        reopened = Archive(self.root, "10001")
        other = Archive(self.root, "10002")
        try:
            self.assertEqual(reopened.export_dir(), target.parent)
            self.assertEqual(other.export_dir(), other.root)
            target.unlink()
            target.parent.rmdir()
            self.assertEqual(reopened.export_dir(), reopened.root)
        finally:
            reopened.close()
            other.close()

    def test_mood_boundary_persists_per_friend_and_account(self):
        self.store.save(self.post())
        self.assertEqual(self.store.mood_boundary("20001"), "")
        self.store.remember_mood_boundary("20001", "20001:post1")
        reopened = Archive(self.root, "10001")
        other = Archive(self.root, "10002")
        try:
            self.assertEqual(reopened.mood_boundary("20001"), "20001:post1")
            self.assertEqual(reopened.mood_boundary("20002"), "")
            self.assertEqual(other.mood_boundary("20001"), "")
        finally:
            reopened.close()
            other.close()

    def test_media_validation_retries_zero_byte_files_and_counts_current_urls(self):
        current = self.post(media=["https://qpic.cn/a.jpg"])
        self.store.save(current, lambda url, path: path.write_bytes(b"image"))
        self.assertEqual(self.store.pending_media("20001", current["id"]), 0)
        stored = Path(self.store.posts()[0]["files"][0])
        stored.write_bytes(b"")
        self.assertEqual(self.store.pending_media("20001", current["id"]), 1)
        self.assertEqual(self.store.posts()[0]["files"], [])
        self.assertEqual(self.store.stats()["media_pending"], 1)
        calls = []
        def download(url, path):
            calls.append(url)
            path.write_bytes(b"fixed")
        self.store.save(current, download)
        self.assertEqual(calls, current["media"])
        self.assertEqual(self.store.pending_media("20001", current["id"]), 0)
        # Removed historical attachments do not become failures for the current post.
        self.store.save(self.post(media=[]))
        stored.unlink()
        self.assertEqual(self.store.pending_media("20001", current["id"]), 0)

    def test_blocked_download_does_not_block_archive_reads_or_metadata_writes(self):
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        errors = []
        self.store.sync({"20001": "小明"})

        def download(url, path):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test did not release downloader")
            path.write_bytes(b"image")

        def save():
            try:
                self.store.save(self.post(media=["https://qpic.cn/a.jpg"]), download)
            except Exception as exc:
                errors.append(exc)

        def interact():
            try:
                self.assertEqual(len(self.store.friends("小明")), 1)
                self.assertEqual(len(self.store.posts("第一条")), 1)
                self.assertEqual(self.store.stats()["media_pending"], 1)
                self.store.star("20001", True)
                self.store.record("20001", dict.fromkeys(MODULES, "开放"))
                self.store.note("20001", "界面交互仍可响应")
                self.store.sync({"20001": "更新备注"})
                self.store.save(self.post(id="post2"))
                # A separate connection sees the metadata while the download is still blocked.
                reopened = Archive(self.root, "10001")
                try:
                    self.assertEqual(len(reopened.posts()), 2)
                    self.assertTrue(reopened.friends()[0]["star"])
                finally:
                    reopened.close()
            except Exception as exc:
                errors.append(exc)
            finally:
                finished.set()

        worker = threading.Thread(target=save)
        reader = threading.Thread(target=interact)
        worker.start()
        try:
            self.assertTrue(started.wait(2))
            reader.start()
            self.assertTrue(finished.wait(0.5), "Local UI reads/writes waited for the media downloader")
            self.assertFalse(release.is_set())
        finally:
            release.set()
            worker.join(3)
            if reader.ident is not None:
                reader.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(self.store.stats()["media"], 1)

    def test_concurrent_media_saves_download_once(self):
        started, release = threading.Event(), threading.Event()
        errors, calls, results = [], [], []
        post = self.post(media=["https://qpic.cn/a.jpg"])

        def download(url, path):
            calls.append(url)
            started.set()
            if not release.wait(5):
                raise TimeoutError("test did not release downloader")
            path.write_bytes(b"image")

        def save():
            try:
                results.append(self.store.save(post, download))
            except Exception as exc:
                errors.append(exc)

        workers = [threading.Thread(target=save) for _ in range(2)]
        workers[0].start()
        try:
            self.assertTrue(started.wait(2))
            workers[1].start()
        finally:
            release.set()
            for worker in workers:
                if worker.ident is not None:
                    worker.join(3)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.store.stats()["media"], 1)


if __name__ == "__main__":
    unittest.main()
