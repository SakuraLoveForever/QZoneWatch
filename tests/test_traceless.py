import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from qzonewatch.core import privacy, provider
from qzonewatch.core.traceless import TracelessViolation, assert_traceless, is_traceless, traceless_reason

OWN = "10001"
TARGET = "20002"


def page(status=200, headers=None):
    item = Mock()
    item.status_code = status
    item.headers = headers or {}
    item.close = Mock()
    return item


class TracelessTests(unittest.TestCase):
    def test_every_configured_data_endpoint_is_allowlisted(self):
        endpoints = (
            "r.qzone.qq.com/cgi-bin/tfriend/friend_ship_manager.cgi",
            "r.qzone.qq.com/cgi-bin/tfriend/friend_show_qqfriends.cgi",
            "base.qzone.qq.com/cgi-bin/user/cgi_userinfo_get_all",
            "m.qzone.qq.com/cgi-bin/new/get_msgb",
            "taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6",
            "ic2.qzone.qq.com/cgi-bin/feeds/feeds3_html_more",
            "base.qzone.qq.com/cgi-bin/buddy/cgi_get_black",
            privacy.ENTRY_ENDPOINT,
        )
        for endpoint in endpoints:
            url = provider.BASE + endpoint
            self.assertTrue(is_traceless(url, own_uin=OWN), url)
            assert_traceless(url, own_uin=OWN)
        assert_traceless(privacy.WRITE_URL, own_uin=OWN)

    def test_login_and_own_center_are_allowed_but_other_people_are_not(self):
        allowed = (
            "https://xui.ptlogin2.qq.com/cgi-bin/xlogin?s_url=x",
            "https://ssl.ptlogin2.qq.com/ptqrshow?x=1",
            "https://ssl.ptlogin2.qq.com/ptqrlogin?x=1",
            "https://ptlogin2.qzone.qq.com/check_sig?x=1",
            "https://qzs.qq.com/qzone/v5/loginsucc.html?para=izone",
            f"https://user.qzone.qq.com/{OWN}/infocenter",
            "https://localhost.ptlogin2.qq.com:4301/pt_get_uins?pt_local_tk=abc",
            "https://localhost.ptlogin2.qq.com:4309/pt_get_st?clientuin=10001",
        )
        for url in allowed:
            self.assertTrue(is_traceless(url, own_uin=OWN), url)
        self.assertFalse(is_traceless(f"https://user.qzone.qq.com/{TARGET}/infocenter", own_uin=OWN))
        self.assertFalse(is_traceless(f"https://user.qzone.qq.com/{OWN}/infocenter"))
        for url in ("https://localhost.ptlogin2.qq.com:4302/pt_get_uins",
                    "https://localhost.ptlogin2.qq.com:4310/pt_get_st",
                    "https://localhost.ptlogin2.qq.com:4301/pt_login",
                    "http://localhost.ptlogin2.qq.com:4301/pt_get_uins",
                    "https://127.0.0.1:4301/pt_get_uins"):
            self.assertFalse(is_traceless(url), url)

    def test_homepages_detail_pages_album_and_unknown_paths_are_blocked(self):
        blocked = (
            f"https://user.qzone.qq.com/{TARGET}",
            f"https://user.qzone.qq.com/{TARGET}/?from=chat",
            f"https://user.qzone.qq.com/{TARGET}/mood/abc",
            f"https://user.qzone.qq.com/{TARGET}/photo",
            "https://user.qzone.qq.com/proxy/domain/photo.qzone.qq.com/fcgi-bin/fcg_list_album_v3",
            "https://user.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msgdetail_v6",
            "https://user.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6/extra",
            "https://user.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6/../12345",
            "https://user.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6/%2e%2e/12345",
            "http://user.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6",
            "https://example.invalid/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6",
            "https://user.qzone.qq.com@evil.invalid/20002",
            "https://user.qzone.qq.com:8443/20002",
            "https://taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6",
        )
        for url in blocked:
            with self.subTest(url=url):
                self.assertFalse(is_traceless(url, own_uin=OWN))
                with self.assertRaises(TracelessViolation):
                    assert_traceless(url, own_uin=OWN)
        self.assertEqual(traceless_reason(f"https://user.qzone.qq.com/{TARGET}", own_uin=OWN), "目标是空间主页或页面")
        self.assertTrue(is_traceless("https://a.qpic.cn/a.jpg", own_uin=OWN, media=True))
        self.assertTrue(is_traceless("https://v.qq.com/movie.mp4", own_uin=OWN, media=True))
        self.assertFalse(is_traceless(f"https://user.qzone.qq.com/{TARGET}/mood/x", own_uin=OWN, media=True))
        self.assertFalse(is_traceless("https://user.qzone.qq.com/proxy/domain/photo.qzone.qq.com/fcgi-bin/fcg_list_album_v3", own_uin=OWN, media=True))
        self.assertFalse(is_traceless("https://a.qpic.cn/a.jpg", own_uin=OWN, media=False))

    def test_client_get_blocks_before_session_and_raw_unknown_endpoint(self):
        session = requests.Session()
        client = provider.Client(session)
        client.uin = OWN
        session.cookies.set("p_skey", "test-only", domain=".qzone.qq.com")
        session.get = Mock()
        with self.assertRaises(TracelessViolation):
            client._get(f"https://user.qzone.qq.com/{TARGET}")
        with self.assertRaises(TracelessViolation):
            client._raw("fake", {})
        session.get.assert_not_called()

    def test_requests_adapter_blocks_direct_session_use(self):
        client = provider.Client(requests.Session())
        client.uin = OWN
        with self.assertRaises(TracelessViolation):
            client.session.get(f"https://user.qzone.qq.com/{TARGET}/mood/abc")
        with self.assertRaises(TracelessViolation):
            client.session.get(provider.BASE + "photo.qzone.qq.com/fcgi-bin/fcg_list_album_v3")

    def test_client_get_allows_own_center_and_allowlisted_api(self):
        session = requests.Session()
        client = provider.Client(session)
        client.uin = OWN
        session.get = Mock(return_value=page())
        self.assertIs(client._get(f"https://user.qzone.qq.com/{OWN}/infocenter"), session.get.return_value)
        client._get(provider.BASE + "taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6")
        self.assertEqual(session.get.call_count, 2)

    def test_download_blocks_homepage_and_redirect_to_page(self):
        session = requests.Session()
        client = provider.Client(session)
        client.uin = OWN
        with tempfile.TemporaryDirectory() as tmp, patch("qzonewatch.core.provider.requests.get") as get:
            with self.assertRaises(TracelessViolation):
                client.download(f"https://user.qzone.qq.com/{TARGET}", Path(tmp) / "home")
            get.assert_not_called()
            get.return_value = page(302, {"Location": f"https://user.qzone.qq.com/{TARGET}/mood/abc"})
            with self.assertRaises(TracelessViolation):
                client.download("https://a.qpic.cn/a.jpg", Path(tmp) / "redirect")
            self.assertEqual(get.call_count, 1)
            self.assertFalse((Path(tmp) / "redirect").exists())


if __name__ == "__main__":
    unittest.main()
