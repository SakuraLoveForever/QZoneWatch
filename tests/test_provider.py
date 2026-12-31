import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from PIL import Image

from qzonewatch.core import provider


def response(body="", status=200, headers=None):
    item = Mock()
    item.status_code = status
    item.headers = headers or {}
    item.text = body
    item.content = body.encode("utf-8")
    return item


class ProviderTests(unittest.TestCase):
    def client(self):
        session = requests.Session()
        client = provider.Client(session)
        client.uin = "10001"
        session.cookies.set("p_skey", "secret-test-only", domain=".qzone.qq.com")
        return client

    def test_permission_status_requires_positive_evidence(self):
        self.assertEqual(provider._api_status({"code": 0}), "开放")
        self.assertEqual(provider._api_status({"code": -4009}), "拒绝")
        self.assertEqual(provider._api_status({"code": -10000, "message": "系统繁忙"}), "未知")
        self.assertEqual(provider._api_status({"code": -2, "message": "无权访问"}), "拒绝")
        self.assertEqual(provider._api_status({"code": -4009, "message": "操作频繁，请稍后重试"}), "未知")
        self.assertEqual(provider._api_status({}), "未知")
        for data in ({"code": -4001}, {"code": -87998}, {"code": -3, "message": "请重新登录"}):
            with self.assertRaises(provider.SessionExpired):
                provider._api_status(data)

    def test_jsonp_has_no_code_execution(self):
        self.assertEqual(provider._json('shine_Callback({"code":0,"data":[]});')["data"], [])
        for value in ('x({code:0})', 'x({"code":0}); alert(1)', '__import__("os")'):
            with self.assertRaises(provider.ProviderError):
                provider._json(value)

    def test_probe_empty_is_distinct_from_unknown_and_rejected(self):
        client = self.client()
        client.home = Mock(return_value="开放")
        client._query = Mock(side_effect=[{"code": 0, "msglist": [], "usrinfo": {"msgnum": 5}}, {"code": 0, "data": {"commentList": []}}])
        self.assertEqual(client.probe("20002"), {"主页": "开放", "说说": "未知", "留言板": "空"})
        # Real QZone often returns msglist: null with msgnum/total == 0 for 0-post friends
        client._query = Mock(side_effect=[{"code": 0, "msglist": None, "total": 0}, {"code": 0, "data": {"commentList": []}}])
        self.assertEqual(client.probe("20002"), {"主页": "开放", "说说": "空", "留言板": "空"})
        client._query = Mock(side_effect=provider.ProviderError("network"))
        states = client.probe("20002")
        self.assertEqual(states["说说"], "未知")
        self.assertEqual(states["留言板"], "未知")

    def test_probe_requests_only_three_selected_endpoints(self):
        client = self.client()
        replies = [
            {"code": 0, "data": {"uin": 20002}},
            {"code": 0, "msglist": [], "usrinfo": {"msgnum": 0}},
            {"code": 0, "data": {"commentList": []}},
        ]
        client.session.get = Mock(side_effect=[response(json.dumps(item)) for item in replies])
        client.session.post = Mock()
        states = client.probe("20002")
        self.assertEqual(states, {"主页": "开放", "说说": "空", "留言板": "空"})
        self.assertEqual([call.args[0] for call in client.session.get.call_args_list], [
            provider.BASE + "base.qzone.qq.com/cgi-bin/user/cgi_userinfo_get_all",
            provider.BASE + "taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6",
            provider.BASE + "m.qzone.qq.com/cgi-bin/new/get_msgb",
        ])
        client.session.post.assert_not_called()

    def test_probe_stops_on_expired_session(self):
        client = self.client()
        client.home = Mock(return_value="开放")
        client._query = Mock(side_effect=provider.SessionExpired("expired"))
        with self.assertRaises(provider.SessionExpired):
            client.probe("20002")
        self.assertEqual(client._query.call_count, 1)

    def test_probe_cancellation_before_home_and_between_requests(self):
        client = self.client()
        stop = threading.Event()
        client.home = Mock(return_value="开放")
        client._query = Mock(return_value={"code": 0})
        stop.set()
        with self.assertRaises(provider.Cancelled):
            client.probe("20002", stop)
        client.home.assert_not_called()
        stop.clear()
        def cancelled_home(uin):
            stop.set()
            return "开放"
        client.home = Mock(side_effect=cancelled_home)
        with self.assertRaises(provider.Cancelled):
            client.probe("20002", stop)
        client._query.assert_not_called()
        stop.clear()
        client.home = Mock(return_value="开放")
        def cancelled_query(*args):
            stop.set()
            return {"code": 0}
        client._query = Mock(side_effect=cancelled_query)
        with self.assertRaises(provider.Cancelled):
            client.probe("20002", stop)
        self.assertEqual(client._query.call_count, 1)

    def test_home_unknown_does_not_request_static_page(self):
        client = self.client()
        client._query = Mock(return_value={"code": -2})
        client._get = Mock()
        self.assertEqual(client.home("20002"), "未知")
        client._get.assert_not_called()
        endpoint, params = client._query.call_args.args
        self.assertTrue(endpoint.endswith("cgi_userinfo_get_all"))
        self.assertEqual(params["vuin"], "10001")

    def test_home_api_success_skips_static_page(self):
        client = self.client()
        client._query = Mock(return_value={"code": 0, "data": {"owner": "20002"}})
        client._get = Mock()
        self.assertEqual(client.home("20002"), "开放")
        client._get.assert_not_called()

    def test_raw_error_never_contains_credentials(self):
        client = self.client()
        client.session.get = Mock(side_effect=requests.ConnectionError("https://example/?secret=123"))
        with self.assertRaises(provider.ProviderError) as raised:
            client._raw("m.qzone.qq.com/cgi-bin/new/get_msgb", {})
        self.assertNotIn("secret", str(raised.exception))
        self.assertNotIn("https", str(raised.exception))

    def test_raw_501_with_waf_marker_is_a_fixed_safe_error(self):
        for marker in ("waf", "WAF", "WaF"):
            with self.subTest(marker=marker):
                client = self.client()
                reply = response(f"<html>{marker} request=fake-private-id cookie=fake-secret</html>", status=501)
                client.session.get = Mock(return_value=reply)
                with self.assertRaises(provider.WafBlocked) as raised:
                    client._raw("taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6", {})
                self.assertEqual(str(raised.exception), "请求被腾讯 WAF 拦截（HTTP 501），已停止请求，请稍后再试")
                self.assertIsInstance(raised.exception, provider.ProviderError)
                reply.close.assert_called_once()

    def test_raw_501_without_waf_marker_is_an_unclassified_http_error(self):
        client = self.client()
        reply = response("Not implemented: fake-private-id", status=501)
        client.session.get = Mock(return_value=reply)
        with self.assertRaises(provider.ProviderError) as raised:
            client._raw("taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6", {})
        self.assertIs(type(raised.exception), provider.ProviderError)
        self.assertEqual(str(raised.exception), "接口请求未成功（HTTP 501）")
        reply.close.assert_called_once()

    def test_friends_requires_valid_list(self):
        client = self.client()
        client._query = Mock(return_value={"code": 0, "data": {"items": [{"uin": 20002, "name": "名字", "remark": "备注"}]}})
        self.assertEqual(client.friends(), {"20002": "备注"})
        client._query = Mock(return_value={"code": 0})
        with self.assertRaises(provider.ProviderError):
            client.friends()

    def test_friends_fetches_entire_qq_roster_and_excludes_self(self):
        client = self.client()
        items = [{"uin": 20000 + i, "name": f"好友{i}", "groupid": i % 2} for i in range(256)]
        items[0]["remark"] = "好友备注"
        items.append({"uin": int(client.uin), "name": "本人", "groupid": 0})
        client._query = Mock(return_value={"code": 0, "data": {
            "items": items,
            "gpnames": [{"gpid": 0, "gpname": "我的好友"}, {"gpid": 1, "gpname": "同学"}],
        }})

        friends = client.friends()

        self.assertEqual(len(friends), 256)
        self.assertNotIn(client.uin, friends)
        self.assertEqual(friends["20000"], "好友备注")
        self.assertEqual(friends["20255"], "好友255")
        self.assertEqual(client.friend_groups["20000"], "我的好友")
        self.assertEqual(client.friend_groups["20255"], "同学")
        self.assertEqual(set(client.friend_groups), set(friends))
        client._query.assert_called_once_with(
            "r.qzone.qq.com/cgi-bin/tfriend/friend_show_qqfriends.cgi",
            {"uin": client.uin, "follow_flag": "1", "groupface_flag": "0",
             "fupdate": "1", "format": "jsonp", "callback": "shine_Callback"},
        )

    def test_friends_rejects_partial_or_wrong_schema_without_changing_groups(self):
        client = self.client()
        client.friend_groups = {"20002": "原分组"}
        valid = {"uin": 20002, "name": "好友"}
        for data in (
            {"items_list": [valid]},
            {"items": {}},
            {"items": [valid, None]},
            {"items": [valid, {"name": "缺少QQ号"}]},
            {"items": [valid, {"uin": "错误QQ号"}]},
            {"items": [valid, dict(valid)]},
        ):
            with self.subTest(data=data):
                client._query = Mock(return_value={"code": 0, "data": data})
                with self.assertRaises(provider.ProviderError):
                    client.friends()
                self.assertEqual(client.friend_groups, {"20002": "原分组"})

    def test_feed_html_cards_parse_actual_content_comments_and_counts(self):
        client = self.client()
        markup = '''<li class="f-single" data-key="abc" data-uin="20002" data-nickname="好友" data-abstime="1700000000" data-cmtnum="3">
          <div class="f-info">昨天</div><div class="f-ct"><pre class="content">春天来了 &amp; 晴<img alt="[笑]"></pre>
          <img src="https://a.qpic.cn/small.jpg" data-origin="https://a.qpic.cn/large.jpg">
          <video src="https://v.qq.com/example.mp4"></video></div>
          <div class="comments-item" data-uin="30003"><a class="nickname">评论人</a><span class="comment-content">真好</span></div>
          <a class="item" data-likecnt="0">赞(0)</a>
          <div class="f-repost f-single" data-key="old" data-uin="40004"><pre class="content">旧内容</pre></div></li>'''
        client._raw = Mock(return_value=json.dumps({"code": 0, "data": {"html": markup}}, ensure_ascii=False))
        items = client.feed(0)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "春天来了 & 晴[笑]")
        self.assertEqual(items[0]["id"], "20002:abc")
        self.assertEqual(items[0]["name"], "好友")
        self.assertEqual(items[0]["comments"]["count"], 3)
        self.assertEqual(items[0]["comments"]["items"][0]["text"], "真好")
        self.assertEqual(items[0]["likes"]["count"], 0)
        self.assertEqual(items[0]["media"], ["https://a.qpic.cn/large.jpg", "https://v.qq.com/example.mp4"])

    def test_feed_js_and_json_quoted_keys(self):
        client = self.client()
        client._raw = Mock(return_value="""_Callback({code:0,data:[{ver:1,key:'key1',uin:'20002',nickname:'你好',abstime:1700000000,html:'<div class="f-info">可见动态</div>'}]});""")
        item = client.feed(0)[0]
        self.assertEqual(item["text"], "可见动态")
        self.assertIsNone(item["comments"]["count"])
        self.assertIsNone(item["likes"]["count"])
        client._raw = Mock(return_value=json.dumps({"code": 0, "data": [{"ver": 1, "key": "key2", "uin": "20002", "content": "JSON正文", "likecount": 2}]}))
        item = client.feed(1)[0]
        self.assertEqual(item["text"], "JSON正文")
        self.assertEqual(item["likes"]["count"], 2)

    def test_feed_schema_failure_is_not_empty(self):
        client = self.client()
        for raw in ('{"code":0,"data":{}}', 'garbage', '<html>请登录</html>'):
            client._raw = Mock(return_value=raw)
            with self.assertRaises(provider.ProviderError):
                client.feed(0)
        client._raw = Mock(return_value='{"code":0,"data":[]}')
        self.assertEqual(client.feed(0), [])

    def test_mood_page_uses_only_mood_list_and_preserves_post_fields(self):
        client = self.client()
        payload = {"code": 0, "usrinfo": {"uin": 20002, "name": "目标好友", "msgnum": 3}, "msglist": [
            {"tid": "older", "uin": 20002, "name": "目标好友", "created_time": 1700000000, "content": "旧内容", "is_top": 1},
            {"tid": "newer", "uin": 40004, "created_time": 1700001000,
             "conlist": [{"type": 2, "con": "今日 "}, {"type": 2, "uin": 30003, "nick": "朋友"}, {"con": " 晴天"}],
             "pic": [{"url1": "https://a.qpic.cn/small.jpg", "url3": "https://a.qpic.cn/large.jpg"}, {"url3": "https://evil.example/private"}],
             "video": [{"play_url": "https://v.qq.com/movie.mp4"}],
             "rt_uinname": "原作者", "rt_con": {"content": "原说说"}, "rt_tid": "origin",
             "cmtnum": 2, "commentlist": [{"uin": 30003, "name": "评论者", "content": "不错", "list_3": [{"uin": 20002, "content": "谢谢"}]}],
             "likecount": 0, "likemans": [], "has_more_con": 1}]}
        client.session.get = Mock(return_value=response("shine_Callback(" + json.dumps(payload) + ");"))
        client.session.post = Mock()
        posts, more = client.mood_page("20002", 0, 2)
        self.assertTrue(more)
        self.assertEqual([item["id"] for item in posts], ["20002:newer", "20002:older"])
        self.assertEqual(posts[0]["uin"], "20002")
        self.assertEqual(posts[0]["name"], "目标好友")
        self.assertIn("今日 @朋友 晴天", posts[0]["text"])
        self.assertIn("转发自 原作者\n原说说", posts[0]["text"])
        self.assertEqual(posts[0]["media"], ["https://a.qpic.cn/large.jpg", "https://v.qq.com/movie.mp4"])
        self.assertEqual(posts[0]["comments"]["items"][0]["replies"][0]["text"], "谢谢")
        self.assertEqual(posts[0]["likes"]["count"], 0)
        self.assertTrue(posts[0]["text_truncated"])
        self.assertTrue(posts[1]["pinned"])
        self.assertEqual(client.session.get.call_count, 1)
        self.assertEqual(client.session.get.call_args.args[0], provider.BASE + "taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6")
        params = client.session.get.call_args.kwargs["params"]
        self.assertEqual((params["uin"], params["sort"], params["pos"], params["num"]), ("20002", "0", "0", "2"))
        self.assertNotIn("cgi_host", params)
        self.assertNotIn("Origin", client.session.get.call_args.kwargs["headers"])
        client.session.post.assert_not_called()

    def test_mood_page_logical_pagination_counts_hidden_slots(self):
        client = self.client()
        client._query = Mock(return_value={"code": 0, "usrinfo": {"msgnum": 45}, "msglist": [{"tid": "visible", "created_time": 1700000000}]})
        posts, more = client.mood_page("20002", 20)
        self.assertEqual(len(posts), 1)
        self.assertTrue(more)
        self.assertEqual(client._query.call_args.args[1]["pos"], "20")
        _, more = client.mood_page("20002", 40)
        self.assertFalse(more)

    def test_mood_page_distinguishes_end_and_unavailable_tail(self):
        client = self.client()
        for records in ([], None):
            for pos, total in ((0, 0), (20, 20)):
                client._query = Mock(return_value={"code": 0, "usrinfo": {"msgnum": total}, "msglist": records})
                self.assertEqual(client.mood_page("20002", pos), ([], False))
            client._query = Mock(return_value={"code": 0, "usrinfo": {"msgnum": 40}, "msglist": records})
            with self.assertRaises(PermissionError):
                client.mood_page("20002", 20)
        client._query = Mock(return_value={"code": 0, "msglist": []})
        self.assertEqual(client.mood_page("20002", 0), ([], False))

    def test_mood_page_errors_do_not_become_completed_archive(self):
        client = self.client()
        for item in ({"code": 0}, {"code": 0, "msglist": None}, {"code": 0, "msglist": {}},
                     {"code": 0, "msglist": [{"content": "ID missing"}]},
                     {"code": -10000, "message": "使用人数过多，请稍后再试"}):
            client._query = Mock(return_value=item)
            with self.subTest(item=item), self.assertRaises(provider.ProviderError):
                client.mood_page("20002", 0)
        client._query = Mock(return_value={"code": -4009})
        with self.assertRaises(PermissionError):
            client.mood_page("20002", 0)
        client._query = Mock(return_value={"code": -3000})
        with self.assertRaises(provider.SessionExpired):
            client.mood_page("20002", 0)
        client._query = Mock(side_effect=provider.ProviderError("network"))
        with self.assertRaises(provider.ProviderError):
            client.mood_page("20002", 0)

    def test_mood_page_rejects_invalid_arguments_before_network(self):
        client = self.client()
        client._query = Mock()
        for args in (("bad", 0), ("20002", -1), ("20002", True), ("20002", 0, 0), ("20002", 0, 101)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                client.mood_page(*args)
        client._query.assert_not_called()

    def test_download_denies_external_redirects_and_removes_partial(self):
        client = self.client()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "media.bin"
            with patch("qzonewatch.core.provider.requests.get", return_value=response(status=302, headers={"Location": "http://127.0.0.1/private"})) as get:
                with self.assertRaises(provider.ProviderError):
                    client.download("https://a.qpic.cn/a.jpg", path)
                self.assertEqual(get.call_count, 1)
                self.assertNotIn("cookies", get.call_args.kwargs)
                self.assertNotIn("Cookie", get.call_args.kwargs["headers"])
            self.assertFalse(path.exists())
            self.assertFalse(path.with_suffix(".bin.part").exists())

    def test_download_size_limit_keeps_existing_file(self):
        client = self.client()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "media.bin"
            path.write_bytes(b"original")
            with patch("qzonewatch.core.provider.requests.get", return_value=response(status=200, headers={"Content-Length": str(provider.MAX_MEDIA + 1)})):
                with self.assertRaises(provider.ProviderError):
                    client.download("https://a.qpic.cn/a.jpg", path)
            self.assertEqual(path.read_bytes(), b"original")

    def test_login_cancelled_does_not_request_network(self):
        client = self.client()
        client._get = Mock()
        stop = threading.Event()
        stop.set()
        with self.assertRaises(provider.Cancelled):
            client.login(Mock(), stop)
        client._get.assert_not_called()

    def test_legacy_privacy_read_endpoints_strip_global_skey_cookie(self):
        client = self.client()
        client.session.cookies.set("skey", "@global_bad_skey", domain=".qq.com")
        client.session.cookies.set("p_skey", "domain_good_pskey", domain=".qzone.qq.com")
        captured = []

        def fake_get(url, **kwargs):
            captured.append((url, kwargs.get("headers", {})))
            return response('{"code":0,"data":{"items":[]}}')

        client._get = fake_get
        client._query("base.qzone.qq.com/cgi-bin/right/get_entryright.cgi", {"uin": "10001"})
        client._query("base.qzone.qq.com/cgi-bin/buddy/cgi_get_black", {"uin": "10001"})
        self.assertEqual(len(captured), 2)
        for _, headers in captured:
            self.assertIn("p_skey=domain_good_pskey", headers.get("Cookie", ""))
            self.assertNotIn("; skey=", headers.get("Cookie", ""))
            self.assertEqual(headers.get("Referer"), "https://user.qzone.qq.com/10001")

    def test_legacy_qzone_js_literal_parser_handles_real_cgi_quirks_and_rejects_code(self):
        # Unquoted keys, trailing commas, single quotes, comments, try/catch wrapper
        sample = "/* ok */ try { _Callback({code:0, subcode:0, data:{items:[{'uin':10001, flag:131073,}],},}); } catch(e){}"
        parsed = provider._parse_qzone_js(sample)
        self.assertEqual(parsed["code"], 0)
        self.assertEqual(parsed["data"]["items"][0]["flag"], 131073)

        # HTML script callback wrapper
        html_sample = '<html><script>frameElement.callback({"code":0,"data":{"items":[{"uin":10001,"flag":131073}]}});</script></html>'
        parsed_html = provider._parse_qzone_js(html_sample)
        self.assertEqual(parsed_html["data"]["items"][0]["flag"], 131073)

        # Still rejects code execution / trailing statements / HTML without callback
        for bad in ('_Callback({"code":0}); alert(1)', '__import__("os")', '<html><body>login</body></html>', ''):
            with self.assertRaises(provider.ProviderError):
                provider._parse_qzone_js(bad)

    def test_nested_feed_errors_and_risk_messages(self):
        self.assertEqual(provider._api_status({"code": 0, "data": {"main": {"code": -4009, "message": "操作失败，请稍后再试"}}}), "未知")
        self.assertEqual(provider._api_status({"data": {"main": {"code": 0}}}), "开放")
        for message in ("登录态已失效", "请您先登录", "登录状态已经过期"):
            with self.assertRaises(provider.SessionExpired):
                provider._api_status({"code": -4009, "message": message})
        with self.assertRaises(provider.SessionExpired):
            provider._api_status({"code": 0, "data": {"main": {"code": -4001}}})

    def test_outer_login_and_risk_override_inner_permission(self):
        for inner in ({"code": -4009}, {"code": -2}, {"code": 0}):
            for outer in ({"code": -3000}, {"code": -2, "message": "登录失效"}, {"code": -4009, "msg": "请先登录"}):
                with self.subTest(outer=outer, inner=inner), self.assertRaises(provider.SessionExpired):
                    provider._api_status(dict(outer, data={"main": inner}))
            for message in ("操作频繁", "安全验证", "请稍后重试"):
                self.assertEqual(provider._api_status({"code": -4009, "message": message, "data": {"main": inner}}), "未知")
        self.assertEqual(provider._api_status({"code": -2, "data": {"main": {"code": -4009}}}), "未知")
        self.assertEqual(provider._api_status({"code": 0, "data": {"main": {"code": -4009}}}), "拒绝")
        with self.assertRaises(provider.SessionExpired):
            provider._api_status({"code": -4009, "message": "无权访问", "msg": "登录失效"})

    def test_login_success_uses_own_center_only(self):
        client = self.client()
        png_buffer = io.BytesIO()
        Image.new("RGB", (32, 32), "white").save(png_buffer, format="PNG")
        qr = response()
        qr.content = png_buffer.getvalue()
        def get(url, **kwargs):
            if "xlogin" in url:
                client.session.cookies.set("pt_login_sig", "sig", domain=".ptlogin2.qq.com")
                return response()
            if "ptqrshow" in url:
                client.session.cookies.set("qrsig", "qr", domain=".ptlogin2.qq.com")
                return qr
            if "ptqrlogin" in url:
                return response("ptuiCB('0','0','https://ptlogin2.qzone.qq.com/check_sig?x=1','0','成功','昵称');")
            if "check_sig" in url:
                client.session.cookies.set("p_skey", "session", domain=".qzone.qq.com")
                client.session.cookies.set("p_uin", "o10001", domain=".qzone.qq.com")
                return response(status=302, headers={"Location": "https://qzs.qq.com/"})
            if url == "https://user.qzone.qq.com/10001/infocenter":
                return response('g_qzonetoken = (function(){ try{return "token";}catch(e){}})();')
            self.fail("Unexpected login request " + url)
        client._get = Mock(side_effect=get)
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = False
        show_qr = Mock()
        self.assertEqual(client.login(show_qr, stop), "10001")
        show_qr.assert_called_once_with(qr.content)
        self.assertEqual(client.qzonetoken, "token")
        self.assertEqual(client._get.call_count, 5)


if __name__ == "__main__":
    unittest.main()
