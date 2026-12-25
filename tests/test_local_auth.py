import unittest
from unittest.mock import Mock, patch

import requests

from qzonewatch.core import local_auth, provider
from qzonewatch.core.local_auth import LocalLoginUnavailable, extract_callback_args, extract_json_array, normalize_accounts, select_account


class Resp:
    def __init__(self, status=200, body=b"", headers=None, cookies=None):
        self.status_code = status
        self.content = body.encode("utf-8") if isinstance(body, str) else body
        self.text = self.content.decode("utf-8", "replace")
        self.headers = headers or {}
        self.cookies = cookies if cookies is not None else requests.cookies.cookiejar_from_dict({})
        self.closed = False

    def close(self):
        self.closed = True


class LocalAuthHelperTests(unittest.TestCase):
    def test_parsers_and_account_selection(self):
        self.assertEqual(extract_json_array("var var_sso_uin_list=[{\"uin\": 10001}];ptui_getuins_CB();"),
                         [{"uin": 10001}])
        self.assertEqual(extract_json_array("not-json"), [])
        self.assertEqual(extract_callback_args("ptui_qlogin_CB('0', 'https://x.example/a', 'ok');"),
                         ["0", "https://x.example/a", "ok"])
        accounts = normalize_accounts([
            {"uin": 10002, "nickname": "乙"}, {"account": "o10001", "nickname": "甲"},
            {"uin": "bad"}, "junk",
        ])
        self.assertEqual([a["uin"] for a in accounts], ["10002", "10001"])
        self.assertEqual(select_account(accounts, "10001")["nickname"], "甲")
        self.assertEqual(select_account(accounts, "99999")["uin"], "10002")
        with self.assertRaises(LocalLoginUnavailable):
            select_account([])

    def test_transport_parses_local_accounts_and_clientkey(self):
        transport = local_auth.LocalQQTransport()
        try:
            account_body = 'var var_sso_uin_list=[{"uin":10001,"nickname":"tester","account":10001}];ptui_getuins_CB(var_sso_uin_list);'
            def get(port, path, params, token):
                self.assertEqual(port, 4301)
                self.assertEqual(token, "tok")
                if path == "/pt_get_uins":
                    return Resp(body=account_body)
                if path == "/pt_get_st":
                    return Resp(body="var var_sso_get_st_uin={uin: 10001, keyindex: 19};ptui_getst_CB(var_sso_get_st_uin);",
                                cookies=requests.cookies.cookiejar_from_dict({"clientkey": "local-key"}))
                raise AssertionError(path)
            transport._get = get
            port, accounts = transport.discover("tok")
            self.assertEqual(port, 4301)
            self.assertEqual(accounts[0]["uin"], "10001")
            clientkey, keyindex = transport.fetch_clientkey(port, "tok", "10001")
            self.assertEqual((clientkey, keyindex), ("local-key", "19"))
        finally:
            transport.close()

    def test_transport_reports_missing_local_qq_without_raw_errors(self):
        transport = local_auth.LocalQQTransport(ports=(4301,))
        try:
            transport._get = Mock(side_effect=requests.ConnectionError("secret-local-token"))
            with self.assertRaises(LocalLoginUnavailable) as raised:
                transport.discover("token")
            self.assertIn("未检测到本机已登录的 QQ", str(raised.exception))
            self.assertNotIn("secret-local-token", str(raised.exception))
        finally:
            transport.close()

    def test_exchange_clientkey_uses_jump_then_guarded_check_sig_chain(self):
        calls = []
        class Stub:
            def __init__(self):
                self.session = requests.Session()
            def _get(self, url, **kwargs):
                calls.append((url, kwargs))
                if "ssl.ptlogin2.qq.com/jump" in url:
                    self.session.cookies.set("skey", "jump-skey", domain=".qq.com")
                    return Resp(body="ptui_qlogin_CB('0','https://ptlogin2.qzone.qq.com/check_sig?x=1','ok');")
                if "ptlogin2.qzone.qq.com/check_sig" in url:
                    self.session.cookies.set("p_skey", "p-value", domain=".qzone.qq.com")
                    self.session.cookies.set("p_uin", "o10001", domain=".qzone.qq.com")
                    return Resp(status=302, headers={"Location": "https://qzs.qq.com/qzone/v5/loginsucc.html?para=izone"})
                if url == "https://qzs.qq.com/qzone/v5/loginsucc.html?para=izone":
                    return Resp(body="ok")
                raise AssertionError(url)
        stub = Stub()
        result = local_auth.exchange_clientkey(
            stub, uin="10001", clientkey="local-key", keyindex="19", token="tok",
            initial_cookies={"pt_local_token": "tok", "pt_login_sig": "sig"})
        self.assertEqual(result, "p-value")
        self.assertEqual([entry[0] for entry in calls], [
            local_auth.JUMP_URL, "https://ptlogin2.qzone.qq.com/check_sig?x=1",
            "https://qzs.qq.com/qzone/v5/loginsucc.html?para=izone",
        ])
        jump_kwargs = calls[0][1]
        self.assertEqual(jump_kwargs["params"]["keyindex"], "19")
        self.assertIn("clientkey=local-key", jump_kwargs["headers"]["Cookie"])
        self.assertIn("pt_local_token=tok", jump_kwargs["headers"]["Cookie"])


class ProviderLocalLoginTests(unittest.TestCase):
    def test_local_login_uses_local_transport_then_own_center_only(self):
        client = provider.Client(requests.Session())
        client.uin = ""
        def get(url, **kwargs):
            if "xlogin" in url:
                client.session.cookies.set("pt_local_token", "token", domain=".ptlogin2.qq.com")
                return Resp(body="ok")
            if url == "https://user.qzone.qq.com/10001/infocenter":
                return Resp(body='g_iLoginUin="10001";g_qzonetoken = (function(){ try{return "qztoken";}catch(e){} })();')
            raise AssertionError("unexpected remote URL " + url)
        client._get = Mock(side_effect=get)
        transport = Mock()
        transport.discover.return_value = (4301, [
            {"uin": "10002", "nickname": "乙"}, {"uin": "10001", "nickname": "甲"},
        ])
        transport.fetch_clientkey.return_value = ("local-key", "19")
        def exchange(*args, **kwargs):
            client.session.cookies.set("p_skey", "p-value", domain=".qzone.qq.com")
            client.session.cookies.set("p_uin", "o10001", domain=".qzone.qq.com")
            return "p-value"
        with patch("qzonewatch.core.local_auth.LocalQQTransport", return_value=transport), \
                patch("qzonewatch.core.local_auth.exchange_clientkey", side_effect=exchange) as exchange_mock:
            account = client.local_login(Mock(is_set=Mock(return_value=False)), preferred_uin="10001")
        self.assertEqual(account, "10001")
        self.assertEqual(client.uin, "10001")
        self.assertEqual(client.qzonetoken, "qztoken")
        self.assertEqual(client.session.cookies.get("p_skey"), "p-value")
        transport.discover.assert_called_once_with("token")
        transport.fetch_clientkey.assert_called_once_with(4301, "token", "10001")
        transport.close.assert_called_once()
        self.assertEqual(exchange_mock.call_args.kwargs["uin"], "10001")
        self.assertTrue(all("infocenter" in c.args[0] or "xlogin" in c.args[0] for c in client._get.call_args_list))

    def test_local_login_propagates_unavailable_without_remote_friend_calls(self):
        client = provider.Client(requests.Session())
        def get(url, **kwargs):
            if "xlogin" in url:
                client.session.cookies.set("pt_local_token", "token", domain=".ptlogin2.qq.com")
                return Resp(body="ok")
            raise AssertionError(url)
        client._get = Mock(side_effect=get)
        transport = Mock()
        transport.discover.side_effect = LocalLoginUnavailable("未检测到本机已登录的 QQ")
        with patch("qzonewatch.core.local_auth.LocalQQTransport", return_value=transport):
            with self.assertRaises(LocalLoginUnavailable):
                client.local_login(Mock(is_set=Mock(return_value=False)))
        transport.close.assert_called_once()
        self.assertEqual([c.args[0] for c in client._get.call_args_list], [local_auth.XLOGIN_URL])


if __name__ == "__main__":
    unittest.main()
