"""Automated tests for the PyWebView Obsidian Telemetry backend and local asset server."""
from __future__ import annotations

import io
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import urlopen

from PIL import Image

from qzonewatch.core.archive import Archive
from qzonewatch.core.local_auth import LocalLoginUnavailable
from qzonewatch.desktop.webui_backend import STATES, WebUIBackend
from qzonewatch.desktop.webui_server import CSP_HEADER, LocalAssetServer


def _make_png_bytes(color=(82, 139, 255), size=(32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class FakeSessions:
    def __init__(self):
        self.saved: set[str] = set()
        self.last = ""

    def save(self, client, data):
        acc = str(getattr(client, "uin", "998877"))
        self.saved.add(acc)
        self.last = acc

    def has(self, data, account):
        return str(account) in self.saved

    def last_account(self, data):
        return self.last

    def restore(self, client, data, account, stop):
        if str(account) not in self.saved:
            raise ValueError("missing")
        client.uin = str(account)
        return str(account)

    def forget(self, data, account):
        self.saved.discard(str(account))
        if self.last == str(account):
            self.last = ""


class FakeClient:
    def __init__(self, uin="998877"):
        self.uin = uin
        self.friends = Mock(return_value={"10001": "林知夏", "10002": "陈默"})
        self.probe = Mock(side_effect=lambda u, stop=None: {s: ("拒绝" if u == "10002" else "开放") for s in STATES})
        self.feed = Mock(return_value=[{
            "id": "feed1",
            "uin": "10001",
            "name": "林知夏",
            "time": "2026-12-25 20:00:00",
            "text": "冬夜的雪落下来了",
            "likes": {"count": 3, "items": [{"name": "陈默"}]},
            "comments": [{"name": "苏砚", "text": "很好看", "time": "2026-12-25 20:10:00",
                          "replies": [{"name": "林知夏", "text": "谢谢", "time": "2026-12-25 20:12:00"}]}],
            "media": [],
        }])
        self.download = Mock()
        self.mood_page = Mock(return_value=([
            {"id": "m1", "uin": "10001", "name": "林知夏", "time": "2026-12-25 18:00:00", "text": "说说第一条", "media": []}
        ], False))
        self.local_login = Mock(return_value=uin)

    def login(self, show_qr, stop):
        show_qr(_make_png_bytes())
        return self.uin


def _wait_idle(backend: WebUIBackend, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not backend.busy:
            return
        time.sleep(0.02)
    raise AssertionError("Backend remained busy past timeout")


class LocalAssetServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.account_dir = self.root / "998877"
        (self.account_dir / "avatars").mkdir(parents=True)
        (self.account_dir / "media" / "10001").mkdir(parents=True)
        self.avatar_path = self.account_dir / "avatars" / "10001.png"
        self.avatar_path.write_bytes(_make_png_bytes())
        self.img_path = self.account_dir / "media" / "10001" / "photo.png"
        self.img_path.write_bytes(_make_png_bytes((20, 180, 120)))
        self.txt_path = self.account_dir / "media" / "10001" / "secret.txt"
        self.txt_path.write_text("not an image", encoding="utf-8")
        self.outside_img = self.root / "outside.png"
        self.outside_img.write_bytes(_make_png_bytes())

        self.server = LocalAssetServer(data_dir=self.root)
        self.base = self.server.start()

    def tearDown(self):
        self.server.stop()
        self.tmp.cleanup()

    def test_static_ui_served_with_strict_csp(self):
        with urlopen(f"{self.base}/") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Security-Policy"), CSP_HEADER)
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
            body = resp.read().decode("utf-8")
            self.assertIn("QZoneWatch", body)

        with urlopen(f"{self.base}/obsidian.css") as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("--bg-canvas", resp.read().decode("utf-8"))

        with urlopen(f"{self.base}/icon.svg") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/svg+xml; charset=utf-8")
            self.assertIn("<svg", resp.read().decode("utf-8"))

        with urlopen(f"{self.base}/icon.png") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/png")
            self.assertTrue(resp.read().startswith(b"\x89PNG"))

        with urlopen(f"{self.base}/favicon.ico") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/x-icon")
            self.assertTrue(resp.read().startswith(b"\x00\x00\x01\x00"))

    def test_local_media_requires_valid_token_and_blocks_traversal(self):
        # Missing token -> 403
        with self.assertRaises(HTTPError) as ctx:
            urlopen(f"{self.base}/local/avatar?account=998877&uin=10001")
        self.assertEqual(ctx.exception.code, 403)
        ctx.exception.close()

        # Valid token & avatar -> 200 PNG
        url = f"{self.base}/local/avatar?token={quote(self.server.token)}&account=998877&uin=10001"
        with urlopen(url) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/png")
            self.assertTrue(resp.read().startswith(b"\x89PNG"))

        # Valid token & local media image -> 200 PNG
        murl = f"{self.base}/local/media?token={quote(self.server.token)}&account=998877&file={quote(str(self.img_path))}"
        with urlopen(murl) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/png")

        # Non-image file -> 404
        turl = f"{self.base}/local/media?token={quote(self.server.token)}&account=998877&file={quote(str(self.txt_path))}"
        with self.assertRaises(HTTPError) as ctx:
            urlopen(turl)
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

        # File outside account directory -> 404
        ourl = f"{self.base}/local/media?token={quote(self.server.token)}&account=998877&file={quote(str(self.outside_img))}"
        with self.assertRaises(HTTPError) as ctx:
            urlopen(ourl)
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()


class WebUIBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.sessions = FakeSessions()
        self.events_emitted: list[tuple[str, object]] = []
        self.client = FakeClient()
        self.backend = WebUIBackend(
            data=self.root,
            client_factory=lambda: self.client,
            archive_factory=Archive,
            session_backend=self.sessions,
            emit=lambda t, p: self.events_emitted.append((t, p)),
            media_token="tok123",
        )

    def tearDown(self):
        self.backend.shutdown()
        self.tmp.cleanup()

    def test_qr_login_emits_base64_and_opens_account(self):
        res = self.backend.login_qr()
        self.assertTrue(res["ok"])
        _wait_idle(self.backend)
        qr_events = [p for t, p in self.events_emitted if t == "qr"]
        self.assertEqual(len(qr_events), 1)
        self.assertTrue(qr_events[0]["data_uri"].startswith("data:image/png;base64,"))
        self.assertEqual(self.backend.account, "998877")
        self.assertTrue(self.backend._online())
        self.assertTrue(self.sessions.has(self.root, "998877"))

    def test_local_login_unavailable_reports_notice(self):
        self.client.local_login.side_effect = LocalLoginUnavailable("未检测到本机在线 QQ")
        res = self.backend.login_local()
        self.assertTrue(res["ok"])
        _wait_idle(self.backend)
        notices = [p for t, p in self.events_emitted if t == "notice"]
        self.assertEqual(len(notices), 1)
        self.assertIn("未检测到本机在线 QQ", notices[0]["message"])

    def test_sync_probe_star_restrict_archive_moods_and_export(self):
        # Local login
        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)

        # Sync friends
        self.assertTrue(self.backend.sync_friends()["ok"])
        _wait_idle(self.backend)
        st = self.backend.get_state()
        self.assertEqual(st["stats"]["friends"], 2)

        # Probe both friends (patch stop.wait to avoid 5s sleep)
        with patch.object(threading.Event, "wait", return_value=False):
            self.assertTrue(self.backend.probe_friends(["10001", "10002"], delay=5)["ok"])
            _wait_idle(self.backend)
        st = self.backend.get_state()
        self.assertEqual(st["stats"]["restricted"], 1)
        self.assertEqual(st["stats"]["accessible"], 1)
        acc = self.backend.get_state(kpi_filter="accessible")
        self.assertEqual([f["uin"] for f in acc["friends"]], ["10001"])

        # Star toggle + filter
        self.assertTrue(self.backend.toggle_star(["10001"])["ok"])
        starred = self.backend.get_state(only_star=True)
        self.assertEqual([f["uin"] for f in starred["friends"]], ["10001"])

        # Restriction candidates should only include 3-denied friend 10002
        cand = self.backend.get_restriction_candidates(["10001", "10002"])
        self.assertTrue(cand["ok"])
        self.assertEqual([c["uin"] for c in cand["candidates"]], ["10002"])

        with patch("qzonewatch.core.privacy.reciprocate", return_value="已加入本人空间限制名单"):
            self.assertTrue(self.backend.apply_restrictions(["10002"])["ok"])
            _wait_idle(self.backend)
        self.assertTrue(any("限制名单" in e["event"] for e in self.backend.get_state()["events"]))

        # Archive personal center feed
        self.assertTrue(self.backend.archive_now(pages=1, media=False)["ok"])
        _wait_idle(self.backend)
        st = self.backend.get_state()
        self.assertEqual(st["posts_total"], 1)
        self.assertEqual(st["posts"][0]["like_count"], 3)
        self.assertEqual(len(st["posts"][0]["comments"]), 2)
        self.assertEqual(st["posts"][0]["comments"][1]["depth"], 1)

        # Friend moods crawl
        self.assertTrue(self.backend.start_moods(["10001"], mode="all", media=False)["ok"])
        _wait_idle(self.backend)
        self.assertEqual(self.backend.get_state()["posts_total"], 2)

        # Export CSV via injected save dialog
        export_file = self.root / "out.csv"
        self.backend.set_save_dialog(lambda title, d, fn: str(export_file))
        exp = self.backend.export_csv(tab="friends")
        self.assertTrue(exp["ok"])
        self.assertTrue(export_file.is_file())
        self.assertIn("林知夏", export_file.read_text(encoding="utf-8-sig"))

        # Forget session clears online state and DPAPI store
        self.assertTrue(self.backend.forget_session()["ok"])
        self.assertFalse(self.backend._online())
        self.assertFalse(self.sessions.has(self.root, "998877"))

    def test_concurrent_probe_runs_in_parallel_with_telemetry(self):
        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)
        many = {str(20000 + i): f"好友{i}" for i in range(8)}
        self.client.friends.return_value = many
        self.assertTrue(self.backend.sync_friends()["ok"])
        _wait_idle(self.backend)

        active = 0
        peak = 0
        lock = threading.Lock()

        def slow_probe(uin, stop=None, parallel=False):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.06)
            with lock:
                active -= 1
            return {s: "开放" for s in STATES}

        self.client.probe = slow_probe
        self.events_emitted.clear()
        with patch.object(threading.Event, "wait", return_value=False):
            started = time.monotonic()
            self.assertTrue(self.backend.probe_friends(list(many), delay=0.3, concurrency=3)["ok"])
            _wait_idle(self.backend)
            elapsed = time.monotonic() - started

        self.assertGreaterEqual(peak, 2)
        self.assertLess(elapsed, 2.0)
        det_events = [p for t, p in self.events_emitted if t == "detection"]
        self.assertEqual(len(det_events), 8)
        self.assertEqual(det_events[-1]["percent"], 100)
        self.assertIn("speed", det_events[-1])

    def test_provider_parallel_probe_executes_three_modules_concurrently(self):
        from qzonewatch.core import provider
        client = provider.Client()
        client.uin = "998877"
        client.session.cookies.set("p_skey", "testkey")

        def slow_home(uin):
            time.sleep(0.08)
            return "开放"

        def slow_query(endpoint, params):
            time.sleep(0.08)
            if "msglist" in endpoint:
                return {"code": 0, "msglist": [], "usrinfo": {"msgnum": 0}}
            return {"code": 0, "data": {"commentList": []}}

        client.home = slow_home
        client._query = slow_query
        started = time.monotonic()
        result = client.probe("20002", parallel=True)
        elapsed = time.monotonic() - started

        self.assertEqual(result, {"主页": "开放", "说说": "空", "留言板": "空"})
        # 3 x 0.08s in parallel should finish well under 0.20s
        self.assertLess(elapsed, 0.20)

    def test_probe_with_auto_restrict_applies_to_three_denied_friends_only(self):
        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)
        self.assertTrue(self.backend.sync_friends()["ok"])
        _wait_idle(self.backend)

        with patch.object(threading.Event, "wait", return_value=False), \
                patch("qzonewatch.core.privacy.reciprocate", return_value="已核实对方进入本人空间限制名单") as rec:
            self.assertTrue(self.backend.probe_friends(["10001", "10002"], delay=0.3, concurrency=2, auto_restrict=True)["ok"])
            _wait_idle(self.backend)

        rec.assert_called_once()
        self.assertEqual(rec.call_args.args[1], "10002")
        self.assertIn("自动反制", self.backend.status_text)
        self.assertTrue(any("限制名单" in e["event"] and e["uin"] == "10002" for e in self.backend.get_state()["events"]))

    def test_probe_rate_limit_fuse_aborts_and_preserves_existing_states(self):
        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)
        many = {str(30000 + i): f"测试{i}" for i in range(6)}
        self.client.friends.return_value = many
        self.assertTrue(self.backend.sync_friends()["ok"])
        _wait_idle(self.backend)
        # Seed existing known denial for 30000
        self.backend.db.record("30000", {s: "拒绝" for s in STATES})

        self.client.probe = Mock(return_value={s: "未知" for s in STATES})
        with patch.object(threading.Event, "wait", return_value=False):
            self.assertTrue(self.backend.probe_friends(list(many), delay=0.3, concurrency=1)["ok"])
            _wait_idle(self.backend)

        self.assertIn("限流保护中止", self.backend.status_text)
        # 30000 must still retain its previously known "拒绝" status instead of being overwritten by rate-limit unknowns
        f0 = next(f for f in self.backend.get_state()["friends"] if f["uin"] == "30000")
        self.assertEqual(f0["status"], "拒绝访问")

    def test_custom_restrict_rules_default_and_persistence(self):
        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)
        self.assertTrue(self.backend.sync_friends()["ok"])
        _wait_idle(self.backend)

        # Default rule is ["主页", "说说"]
        self.assertEqual(self.backend.get_restrict_rules()["rules"], ["主页", "说说"])
        # Friend 10002 has 主页=拒绝, 说说=拒绝, 留言板=未知 -> eligible under default rule!
        self.backend.db.record("10002", {"主页": "拒绝", "说说": "拒绝", "留言板": "未知"})
        cand = self.backend.get_restriction_candidates(["10001", "10002"])
        self.assertEqual([c["uin"] for c in cand["candidates"]], ["10002"])
        self.assertEqual(cand["rules"], ["主页", "说说"])

        # Reject empty rule
        self.assertFalse(self.backend.set_restrict_rules([])["ok"])

        # Switch rule to require all 3 -> persists across Archive reopen & excludes 10002
        self.assertEqual(self.backend.set_restrict_rules(["主页", "说说", "留言板"])["rules"], ["主页", "说说", "留言板"])
        cand_strict = self.backend.get_restriction_candidates(["10001", "10002"])
        self.assertEqual(cand_strict["candidates"], [])

        reopened = Archive(self.root, "998877")
        try:
            self.assertEqual(reopened.restrict_rules(), ["主页", "说说", "留言板"])
        finally:
            reopened.close()

    def test_archive_posts_and_authors_prefer_friend_remarks(self):
        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)
        self.assertTrue(self.backend.sync_friends()["ok"])
        _wait_idle(self.backend)
        # Post payload carries QQ nickname "浅忆", while friend list remark for 10001 is "林知夏"
        self.backend.db.save({
            "id": "p_nick",
            "uin": "10001",
            "name": "浅忆",
            "time": "2026-12-26 03:10:00",
            "text": "测试动态",
            "likes": {"count": 1, "items": [{"uin": "10002", "name": "原昵称"}]},
            "comments": [{"uin": "10002", "name": "原昵称", "text": "赞", "time": "2026-12-26 03:11:00"}],
        })
        st = self.backend.get_state()
        post = st["posts"][0]
        self.assertEqual(post["name"], "林知夏")
        self.assertEqual(post["nickname"], "浅忆")
        self.assertEqual(post["like_names"], ["陈默"])
        self.assertEqual(post["comments"][0]["name"], "陈默")
        author_choice = next(c for c in st["author_choices"] if c["uin"] == "10001")
        self.assertEqual(author_choice["name"], "林知夏")
        # Searching by friend remark matches the post too (both globally and with author_uin selected)
        found = self.backend.get_state(query="林知夏")
        self.assertEqual(found["posts_total"], 1)
        found_scoped = self.backend.get_state(query="林知夏", author_uin="10001")
        self.assertEqual(found_scoped["posts_total"], 1)

    def test_remove_account_session_only_and_full_delete(self):
        # Seed two local accounts
        second = Archive(self.root, "556677")
        second.close()
        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)
        self.assertTrue(self.sessions.has(self.root, "998877"))
        self.assertTrue(self.backend.get_state()["online"])

        # Reject invalid / traversal account ids
        self.assertFalse(self.backend.remove_account("../998877", True)["ok"])

        # Mode 1: clear login info only -> logs out & deletes saved session, keeps archive & account list
        res1 = self.backend.remove_account("998877", False)
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["deleted_archive"])
        self.assertFalse(self.sessions.has(self.root, "998877"))
        self.assertFalse(res1["state"]["online"])
        self.assertIn("998877", res1["state"]["accounts"])
        self.assertTrue((self.root / "998877" / "archive.sqlite3").exists())

        # Mode 2: full removal -> deletes account directory and switches cleanly to remaining account
        res2 = self.backend.remove_account("998877", True)
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["deleted_archive"])
        self.assertFalse((self.root / "998877").exists())
        self.assertEqual(res2["state"]["accounts"], ["556677"])
        self.assertEqual(res2["state"]["account"], "556677")

        # Removing the last remaining account resets cleanly to empty state
        res3 = self.backend.remove_account("556677", True)
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["state"]["accounts"], [])
        self.assertEqual(res3["state"]["account"], "")

    def test_verify_session_healthy_rate_limited_and_expired(self):
        from qzonewatch.core.provider import SessionExpired

        # Offline without saved session -> clean error
        self.assertFalse(self.backend.verify_session()["ok"])

        # Sign in -> healthy check probes owner's own UIN and emits healthy notice
        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)
        self.events_emitted.clear()
        self.assertTrue(self.backend.verify_session()["ok"])
        _wait_idle(self.backend)
        self.client.probe.assert_called_with("998877", stop=self.backend.stop)
        notices = [p.get("message", "") for t, p in self.events_emitted if t == "notice"]
        self.assertTrue(any("CK 有效" in m and "均正常" in m for m in notices), notices)

        # Rate-limited probe (all 未知) -> keeps online, emits rate-limit warning
        self.events_emitted.clear()
        self.client.probe.side_effect = lambda u, stop=None: dict.fromkeys(STATES, "未知")
        self.assertTrue(self.backend.verify_session()["ok"])
        _wait_idle(self.backend)
        self.assertTrue(self.backend.get_state()["online"])
        notices = [p.get("message", "") for t, p in self.events_emitted if t == "notice"]
        self.assertTrue(any("限频" in m for m in notices), notices)

        # Expired CK -> drops online state, forgets saved session, notifies user
        self.events_emitted.clear()
        self.client.friends.side_effect = SessionExpired("expired")
        self.assertTrue(self.backend.verify_session()["ok"])
        _wait_idle(self.backend)
        self.assertFalse(self.backend.get_state()["online"])
        self.assertFalse(self.sessions.has(self.root, "998877"))
        notices = [p.get("message", "") for t, p in self.events_emitted if t == "notice"]
        self.assertTrue(any("失效" in m for m in notices), notices)

    def test_friend_groups_sync_filter_and_avatar_extraction(self):
        from qzonewatch.core import provider

        # Verify provider.Client.friends() parses gpnames + groupid
        real_client = provider.Client()
        real_client.uin = "998877"
        real_client._query = Mock(return_value={
            "code": 0,
            "data": {
                "gpnames": [{"gpid": 0, "gpname": "我的好友"}, {"gpid": 2, "gpname": "大学同学"}],
                "items_list": [
                    {"uin": 10001, "remark": "林知夏", "groupid": 2},
                    {"uin": 10002, "remark": "陈默", "groupid": 0},
                ],
            },
        })
        parsed = real_client.friends()
        self.assertEqual(parsed, {"10001": "林知夏", "10002": "陈默"})
        self.assertEqual(real_client.friend_groups, {"10001": "大学同学", "10002": "我的好友"})

        # Sync via backend with groups
        self.client.friend_groups = {"10001": "大学同学", "10002": "我的好友"}
        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)
        self.assertTrue(self.backend.sync_friends()["ok"])
        _wait_idle(self.backend)

        st_all = self.backend.get_state()
        group_values = [g["value"] for g in st_all["group_choices"]]
        self.assertEqual(group_values[0], "")
        self.assertIn("大学同学", group_values)
        self.assertIn("我的好友", group_values)

        # Filter by group
        st_uni = self.backend.get_state(group_filter="大学同学")
        self.assertEqual([f["uin"] for f in st_uni["friends"]], ["10001"])
        self.assertEqual(st_uni["friends"][0]["group_name"], "大学同学")

        # Extract avatars includes own account + friends & populates avatar URLs
        def fake_cache(uin, acc_dir, stop):
            target = Path(acc_dir) / "avatars" / f"{uin}.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_make_png_bytes())
            return True

        with patch("qzonewatch.core.avatar_cache.cache_avatar", side_effect=fake_cache) as mock_cache:
            self.assertTrue(self.backend.cache_avatars(["10001", "10002"])["ok"])
            _wait_idle(self.backend)
            cached_uins = {call.args[0] for call in mock_cache.call_args_list}
            self.assertEqual(cached_uins, {"998877", "10001", "10002"})

        st_after = self.backend.get_state()
        self.assertIn("/local/avatar?", st_after["account_avatar_url"])
        self.assertTrue(all("/local/avatar?" in f["avatar_url"] for f in st_after["friends"]))

    def test_auto_avatars_extracts_in_background_on_open_and_sync(self):
        done_event = threading.Event()
        fetched: list[str] = []

        def fake_cache(uin, acc_dir, stop):
            target = Path(acc_dir) / "avatars" / f"{uin}.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_make_png_bytes())
            fetched.append(uin)
            if {"998877", "10001", "10002"}.issubset(fetched):
                done_event.set()
            return True

        self.backend.auto_avatars = True
        with patch("qzonewatch.core.avatar_cache.cache_avatar", side_effect=fake_cache):
            self.assertTrue(self.backend.login_local()["ok"])
            _wait_idle(self.backend)
            self.assertTrue(self.backend.sync_friends()["ok"])
            _wait_idle(self.backend)
            self.assertTrue(done_event.wait(3.0), f"fetched={fetched}")

        st = self.backend.get_state()
        self.assertIn("/local/avatar?", st["account_avatar_url"])
        self.assertTrue(all("/local/avatar?" in f["avatar_url"] for f in st["friends"]))

    def test_mood_progress_emits_structured_counters_and_prefers_longer_text(self):
        from qzonewatch.core.provider import _mood_text

        # When content is longer than conlist, prefer the fuller text from the same list payload
        self.assertEqual(
            _mood_text({"conlist": [{"con": "短摘要"}], "content": "这是列表接口里更完整的正文内容"}),
            "这是列表接口里更完整的正文内容",
        )

        self.assertTrue(self.backend.login_local()["ok"])
        _wait_idle(self.backend)
        self.assertTrue(self.backend.sync_friends()["ok"])
        _wait_idle(self.backend)

        self.client.last_mood_total = {"10001": 10}
        self.client.mood_page.side_effect = lambda uin, pos, num=20: ([
            {"id": f"{uin}:m{i}", "uin": uin, "name": "林知夏", "time": f"2026-12-26 04:0{i}:00", "text": f"动态 {i}", "media": []}
            for i in range(1, 6)
        ], False)

        self.events_emitted.clear()
        self.assertTrue(self.backend.start_moods(["10001"], mode="recent", limit=10, media=False)["ok"])
        _wait_idle(self.backend)

        progress_events = [p for t, p in self.events_emitted if t == "mood_progress"]
        self.assertTrue(progress_events)
        saving_events = [p for p in progress_events if p.get("stage") == "saving"]
        self.assertTrue(any(p["friend_index"] == 1 and p["friend_total"] == 1 and p["item_done"] == 5 and p["item_target"] == 10 for p in saving_events), saving_events)
        self.assertEqual(progress_events[-1]["stage"], "done")
        self.assertEqual(progress_events[-1]["percent"], 100)


if __name__ == "__main__":
    unittest.main()
