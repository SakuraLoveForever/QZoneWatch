"""Offline session persistence checks with actual Windows DPAPI and simulated HTTP."""
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import requests

from qzonewatch.core.provider import Client, SessionExpired, ProviderError, Cancelled
from qzonewatch.core import session_store as store
from tests.test_provider import response


@unittest.skipUnless(os.name == "nt", "Windows DPAPI required")
class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.stop = threading.Event()

    def tearDown(self):
        self.tmp.cleanup()

    def client(self, account="10001"):
        client = Client()
        client.uin = account
        for name, value in (("p_skey", "test-cookie-" + account), ("p_uin", "o" + account), ("uin", "o" + account)):
            client.session.cookies.set(name, value, domain=".qzone.qq.com", path="/", secure=True)
        return client

    def accepted(self, account="10001"):
        client = Client()
        client.session.get = Mock(side_effect=[
            response('{"code":0,"data":{"uin":' + account + ',"items_list":[]}}'),
            response("<script>var g_qzonetoken = (function(){ try { return 'fresh-token'; } catch(e){} })();</script>"),
        ])
        return client

    def test_real_dpapi_roundtrip_and_only_owner_is_requested(self):
        client = self.client()
        client.session.cookies.set("unrelated", "must-not-save", domain=".qq.com")
        client.session.cookies.set("skey", "unneeded-global-secret", domain=".qq.com")
        client.session.cookies.set("pt_login_sig", "login-only", domain=".ptlogin2.qq.com")
        store.save(client, self.data)
        self.assertTrue(store.has(self.data, "10001"))
        self.assertEqual(store.last_account(self.data), "10001")
        for item in (self.data / ".sessions").iterdir():
            self.assertNotIn(b"test-cookie", item.read_bytes())
            self.assertNotIn(b"must-not-save", item.read_bytes())
        saved = store._read(self.data, "10001")
        self.assertEqual({r["name"] for r in saved["cookies"]}, {"p_skey", "p_uin", "uin"})
        restored = self.accepted()
        self.assertEqual(store.restore(restored, self.data, "10001", self.stop), "10001")
        self.assertEqual(restored.qzonetoken, "fresh-token")
        self.assertEqual([call.args[0] for call in restored.session.get.call_args_list], [
            "https://user.qzone.qq.com/proxy/domain/r.qzone.qq.com/cgi-bin/tfriend/friend_ship_manager.cgi",
            "https://user.qzone.qq.com/10001/infocenter",
        ])
        self.assertEqual(restored.session.get.call_args_list[0].kwargs["params"]["uin"], "10001")
        for cookie in restored.session.cookies:
            self.assertEqual(cookie.domain, ".qzone.qq.com")
            self.assertTrue(cookie.secure)

    def test_account_isolation_swap_tamper_and_forget_keep_archive(self):
        store.save(self.client(), self.data)
        store.save(self.client("20002"), self.data)
        first, second = store._path(self.data, "10001"), store._path(self.data, "20002")
        first.write_bytes(second.read_bytes())
        self.assertFalse(store.has(self.data, "10001"))
        client = self.accepted()
        with self.assertRaises(store.SessionStoreError):
            store.restore(client, self.data, "10001", self.stop)
        client.session.get.assert_not_called()
        blob = bytearray(second.read_bytes())
        blob[len(blob) // 2] ^= 3
        second.write_bytes(blob)
        self.assertFalse(store.has(self.data, "20002"))
        archive = self.data / "20002" / "archive.sqlite3"
        archive.parent.mkdir()
        archive.write_bytes(b"retained")
        store.forget(self.data, "20002")
        self.assertEqual(store.last_account(self.data), "")
        self.assertEqual(archive.read_bytes(), b"retained")

    def test_expired_does_not_delete_saved_cookie_and_clears_client(self):
        store.save(self.client(), self.data)
        client = Client()
        client.session.get = Mock(return_value=response('{"code":-3000,"message":"请重新登录"}'))
        with self.assertRaises(SessionExpired):
            store.restore(client, self.data, "10001", self.stop)
        self.assertEqual(client.uin, "")
        self.assertEqual(len(client.session.cookies), 0)
        self.assertTrue(store.has(self.data, "10001"))
        self.assertEqual(client.session.get.call_count, 1)

    def test_network_and_unknown_response_preserve_disk_and_do_not_show_cookie(self):
        store.save(self.client(), self.data)
        for behavior in (requests.ConnectionError("test-cookie-10001"), response('{"code":501,"message":"操作频繁"}')):
            client = Client()
            if isinstance(behavior, Exception):
                client.session.get = Mock(side_effect=behavior)
            else:
                client.session.get = Mock(return_value=behavior)
            with self.assertRaises(ProviderError) as caught:
                store.restore(client, self.data, "10001", self.stop)
            self.assertNotIsInstance(caught.exception, SessionExpired)
            self.assertNotIn("test-cookie", str(caught.exception))
            self.assertTrue(store.has(self.data, "10001"))
            self.assertEqual(client.uin, "")

    def test_wrong_identity_cancel_and_own_page_redirect_do_not_restore(self):
        store.save(self.client(), self.data)
        client = self.accepted("20002")
        with self.assertRaises(store.SessionStoreError):
            store.restore(client, self.data, "10001", self.stop)
        self.assertEqual(client.session.get.call_count, 1)
        self.assertEqual(client.uin, "")
        self.stop.set()
        client = self.accepted()
        with self.assertRaises(Cancelled):
            store.restore(client, self.data, "10001", self.stop)
        client.session.get.assert_not_called()
        self.stop.clear()
        client = self.accepted()
        client.session.get.side_effect = [response('{"code":0,"data":{"items_list":[]}}'),
                                          response('', 302, {"Location":"https://xui.ptlogin2.qq.com/login"})]
        with self.assertRaises(SessionExpired):
            store.restore(client, self.data, "10001", self.stop)
        self.assertTrue(store.has(self.data, "10001"))

    def test_uin_fallback_cookie_and_missing_or_simple_page_token(self):
        client = self.client()
        client.session.cookies.clear(domain=".qzone.qq.com", path="/", name="p_uin")
        store.save(client, self.data)
        for markup, token in (("<html>new personal-center format</html>", ""),
                              ("<script>var g_qzonetoken = 'plain-token';</script>", "plain-token")):
            restored = self.accepted()
            restored.session.get.side_effect = [response('{"code":0,"data":{"items_list":[]}}'), response(markup)]
            self.assertEqual(store.restore(restored, self.data, "10001", self.stop), "10001")
            self.assertEqual(restored.qzonetoken, token)
            self.assertEqual(restored._cookie("p_uin"), "o10001")

    def test_public_profile_is_not_authentication_and_cancel_stops_second_request(self):
        store.save(self.client(), self.data)
        client = self.accepted()
        client.session.get.side_effect = [response('{"code":0,"data":{"uin":10001}}')]
        with self.assertRaises(ProviderError):
            store.restore(client, self.data, "10001", self.stop)
        self.assertEqual(client.session.get.call_count, 1)
        client = self.accepted()
        def cancelled(*args, **kwargs):
            self.stop.set()
            return response('{"code":0,"data":{"items_list":[]}}')
        client.session.get.side_effect = cancelled
        with self.assertRaises(Cancelled):
            store.restore(client, self.data, "10001", self.stop)
        self.assertEqual(client.session.get.call_count, 1)
        self.assertEqual(client.uin, "")
        self.assertTrue(store.has(self.data, "10001"))

    def test_cookie_domain_path_and_expiry_are_validated_before_writing(self):
        for domain in ("evil.qq.com", "qq.com.evil.test", ""):
            client = Client()
            client.uin = "10001"
            client.session.cookies.set("p_skey", "untrusted", domain=domain)
            client.session.cookies.set("p_uin", "o10001", domain=".qzone.qq.com")
            with self.assertRaises(store.SessionStoreError):
                store.save(client, self.data)
        client = self.client()
        client.session.cookies.set("p_uin", "o20002", domain=".qzone.qq.com")
        with self.assertRaises(store.SessionStoreError):
            store.save(client, self.data)
        client = self.client()
        client.session.cookies.set("p_skey", "expired", domain=".qzone.qq.com", expires=int(time.time())-1)
        with self.assertRaises(SessionExpired):
            store.save(client, self.data)
        for account in ("../10001", "", "0", "10001/../../"):
            self.assertFalse(store.has(self.data, account))
        self.assertFalse((self.data / ".sessions").exists())

    def test_atomic_failure_keeps_previous_encrypted_state(self):
        store.save(self.client(), self.data)
        old = store._path(self.data, "10001").read_bytes()
        with patch("qzonewatch.core.session_store.os.replace", side_effect=OSError("test")):
            with self.assertRaises(OSError):
                store.save(self.client(), self.data)
        self.assertEqual(old, store._path(self.data, "10001").read_bytes())
        self.assertFalse(list((self.data / ".sessions").glob("*.part")))


if __name__ == "__main__":
    unittest.main()
