import threading
import unittest
from unittest.mock import Mock

from privacy import MODULES, reciprocate


def reply(*uins, **extra):
    result = {"code": 0, "data": {"items": [{"uin": u} for u in uins]}}
    result.update(extra)
    return result


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.uin = "10001"
        self.client.gtk = 12345
        self.client.home.return_value = "拒绝"
        self.client._cookie.return_value = "private-ticket"
        self.client._query.side_effect = [reply(), reply("20001")]
        self.stop = threading.Event()
        self.states = dict.fromkeys(MODULES, "拒绝")

    def run_action(self):
        return reciprocate(self.client, "20001", self.states, self.stop)

    def test_requires_all_three_explicit_denials(self):
        for module in MODULES:
            for value in ("开放", "空", "未知", None):
                states = dict(self.states, **{module: value})
                self.assertEqual(reciprocate(self.client, "20001", states, self.stop), "")
            states = {key: value for key, value in self.states.items() if key != module}
            self.assertEqual(reciprocate(self.client, "20001", states, self.stop), "")
        self.client.home.assert_not_called()
        self.client.session.post.assert_not_called()

    def test_legacy_album_status_does_not_participate(self):
        self.states["相册"] = "开放"
        self.assertIn("生效", self.run_action())
        self.client.session.post.assert_called_once()

    def test_recheck_failure_and_invalid_target_never_write(self):
        for state in ("未知", "空", "开放"):
            self.client.home.return_value = state
            self.assertIn("未确认", self.run_action())
        self.assertIn("无效", reciprocate(self.client, "10001", self.states, self.stop))
        self.assertIn("无效", reciprocate(self.client, "../../x", self.states, self.stop))
        self.client._query.assert_not_called()
        self.client.session.post.assert_not_called()

    def test_success_single_post_readback_and_cookie_scope(self):
        self.assertIn("生效", self.run_action())
        self.assertEqual(self.client._query.call_count, 2)
        self.client.session.post.assert_called_once()
        kwargs = self.client.session.post.call_args.kwargs
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["data"]["action"], "1")
        self.assertEqual(kwargs["data"]["act_uin"], "20001")
        self.assertNotIn("; skey=", kwargs["headers"]["Cookie"])
        self.client.session.post.return_value.close.assert_called_once()

    def test_existing_blacklist_no_write(self):
        self.client._query.side_effect = [reply("20001")]
        self.assertIn("未重复", self.run_action())
        self.client.session.post.assert_not_called()

    def test_incomplete_malformed_and_failed_blacklist_never_write(self):
        invalid = [reply(more=1), {"code": 0, "data": {}}, reply("20001", "20001"),
                   reply("bad"), reply(code=-3000), reply(subcode=1),
                   {"code": False, "data": {"items": []}},
                   {"code": 0, "data": {"items": [], "next_cursor": "abc"}}]
        for value in invalid:
            self.client._query.side_effect = [value]
            self.assertIn("未能完整读取", self.run_action())
        self.client.session.post.assert_not_called()

    def test_timeout_after_dispatch_still_readbacks_and_never_retries(self):
        self.client.session.post.side_effect = TimeoutError("do not expose ticket")
        self.assertIn("生效", self.run_action())
        self.client.session.post.assert_called_once()

    def test_unconfirmed_response_and_readback_failure(self):
        self.client._query.side_effect = [reply(), reply()]
        self.assertIn("未确认", self.run_action())
        self.client._query.side_effect = [reply(), RuntimeError("secret")]
        result = self.run_action()
        self.assertIn("尚未确认", result)
        self.assertNotIn("secret", result)

    def test_cancellation_before_write_and_after_post(self):
        self.stop.set()
        self.assertIn("已停止", self.run_action())
        self.client.home.assert_not_called()
        self.stop.clear()

        def stop_after_read(*args):
            self.stop.set()
            return reply()

        self.client._query.side_effect = stop_after_read
        self.assertIn("已停止", self.run_action())
        self.client.session.post.assert_not_called()
        self.stop.clear()
        self.client._query.side_effect = [reply()]
        self.client.session.post.side_effect = lambda *a, **k: self.stop.set()
        self.assertIn("尚未核实", self.run_action())
        self.assertEqual(self.client._query.call_count, 2)

    def test_account_switch_prevents_write(self):
        def switch_account(*args):
            self.client.uin = "10002"
            return reply()

        self.client._query.side_effect = switch_account
        self.assertIn("账号发生变化", self.run_action())
        self.client.session.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
