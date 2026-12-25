import threading
import unittest
from unittest.mock import Mock, patch

from qzonewatch.core.privacy import ENTRY_ENDPOINT, READ_ENDPOINT, WRITE_URL, MODULES, reciprocate
from qzonewatch.core.provider import SessionExpired
from qzonewatch.core.traceless import TracelessViolation


def reply(*uins, **extra):
    result = {"code": 0, "data": {"items": [{"uin": u} for u in uins]}}
    result.update(extra)
    return result


def entry(flag=131073, **extra):
    result = {"code": 0, "data": {"items": [{"uin": 10001, "flag": flag}]}}
    result.update(extra)
    return result


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.uin = "10001"
        self.client.gtk = 12345
        self.client.home.return_value = "拒绝"
        self.client._cookie.return_value = "private-ticket"
        self.client._query.side_effect = [entry(), reply(), reply("20001"), entry()]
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
        self.assertIn("已核实", self.run_action())
        self.client.session.post.assert_called_once()

    def test_invalid_target_never_reads_or_writes(self):
        self.assertIn("无效", reciprocate(self.client, "10001", self.states, self.stop))
        self.assertIn("无效", reciprocate(self.client, "../../x", self.states, self.stop))
        self.client._query.assert_not_called()
        self.client.session.post.assert_not_called()

    def test_public_space_never_changes_comment_permissions(self):
        for flag in (0, 1, 1024):
            self.client._query.side_effect = [entry(flag)]
            self.assertIn("所有人可见", self.run_action())
        self.client.home.assert_not_called()
        self.client.session.post.assert_not_called()

    def test_unknown_or_mismatched_owner_entry_never_writes(self):
        invalid = [entry(code=-3000), entry(subcode=1), entry(flag=True), entry(flag=-1),
                   entry(flag="131073"), {"code": 0, "data": {}},
                   {"code": 0, "data": {"items": [{"uin": 10002, "flag": 131073}]}}]
        for item in invalid:
            self.client._query.side_effect = [item]
            self.assertIn("未能确认", self.run_action())
        self.client.session.post.assert_not_called()

    def test_success_single_post_readback_and_cookie_scope(self):
        self.assertIn("已核实", self.run_action())
        self.assertEqual(self.client._query.call_count, 4)
        self.assertEqual([call.args[0] for call in self.client._query.call_args_list],
                         [ENTRY_ENDPOINT, READ_ENDPOINT, READ_ENDPOINT, ENTRY_ENDPOINT])
        for call in self.client._query.call_args_list:
            self.assertEqual(call.args[1]["uin"], "10001")
            self.assertIn("rd", call.args[1])
            self.assertEqual(call.args[1]["fupdate"], "1")
        self.client.home.assert_not_called()
        self.client.session.post.assert_called_once()
        self.assertEqual(self.client.session.post.call_args.args[0], WRITE_URL)
        kwargs = self.client.session.post.call_args.kwargs
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["data"]["action"], "1")
        self.assertEqual(kwargs["data"]["act_uin"], "20001")
        self.assertEqual(kwargs["data"]["uin"], "10001")
        self.assertEqual(set(kwargs["data"]), {"uin", "act_uin", "action", "fupdate", "g_tk", "qzreferrer"})
        self.assertNotIn("; skey=", kwargs["headers"]["Cookie"])
        self.client.session.post.return_value.close.assert_called_once()

    def test_existing_blacklist_no_write(self):
        self.client._query.side_effect = [entry(), reply("20001")]
        self.assertIn("未重复", self.run_action())
        self.client.session.post.assert_not_called()

    def test_incomplete_malformed_and_failed_blacklist_never_write(self):
        invalid = [reply(more=1), {"code": 0, "data": {}}, reply("20001", "20001"),
                   reply("bad"), reply(code=-3000), reply(subcode=1),
                   {"code": False, "data": {"items": []}},
                   {"code": 0, "data": {"items": [], "next_cursor": "abc"}}]
        for value in invalid:
            self.client._query.side_effect = [entry(), value]
            self.assertIn("未能完整读取", self.run_action())
        self.client.session.post.assert_not_called()

    def test_timeout_after_dispatch_still_readbacks_and_never_retries(self):
        self.client.session.post.side_effect = TimeoutError("do not expose ticket")
        self.assertIn("已核实", self.run_action())
        self.client.session.post.assert_called_once()

    def test_unconfirmed_response_and_readback_failure(self):
        self.client._query.side_effect = [entry(), reply(), reply(), entry()]
        self.assertIn("未确认", self.run_action())
        self.client._query.side_effect = [entry(), reply(), RuntimeError("secret")]
        result = self.run_action()
        self.assertIn("尚未确认", result)
        self.assertNotIn("secret", result)

    def test_owner_becoming_public_after_write_never_claims_blocked(self):
        self.client._query.side_effect = [entry(), reply(), reply("20001"), entry(0)]
        self.assertIn("尚未确认禁止浏览", self.run_action())
        self.client.session.post.assert_called_once()

    def test_cancellation_before_write_and_after_post(self):
        self.stop.set()
        self.assertIn("已停止", self.run_action())
        self.client.home.assert_not_called()
        self.stop.clear()

        def stop_after_read(*args):
            self.stop.set()
            return entry()

        self.client._query.side_effect = stop_after_read
        self.assertIn("已停止", self.run_action())
        self.client.session.post.assert_not_called()
        self.stop.clear()
        self.client._query.side_effect = [entry(), reply()]
        self.client.session.post.side_effect = lambda *a, **k: self.stop.set()
        self.assertIn("尚未核实", self.run_action())
        self.assertEqual(self.client._query.call_count, 3)

    def test_account_switch_prevents_write(self):
        def switch_account(*args):
            self.client.uin = "10002"
            return entry()

        self.client._query.side_effect = switch_account
        self.assertIn("账号发生变化", self.run_action())
        self.client.session.post.assert_not_called()

    def test_expired_session_before_write_propagates_for_batch_abort(self):
        for values in ([SessionExpired("expired")], [entry(), SessionExpired("expired")]):
            self.client._query.side_effect = values
            with self.assertRaises(SessionExpired):
                self.run_action()
        self.client.session.post.assert_not_called()

    def test_write_url_guard_blocks_page_url_and_send_violation(self):
        with patch("qzonewatch.core.privacy.WRITE_URL", "https://user.qzone.qq.com/20001"):
            with self.assertRaises(TracelessViolation):
                self.run_action()
        self.client.session.post.assert_not_called()
        self.client._query.side_effect = [entry(), reply(), reply()]
        self.client.session.post.side_effect = TracelessViolation("blocked")
        with self.assertRaises(TracelessViolation):
            self.run_action()

    def test_cancel_during_readback_never_starts_second_read(self):
        def cancelled_readback(*args):
            self.stop.set()
            return reply("20001")
        # Use an actual callable side effect to stop after the first readback.
        values = iter([lambda *a: entry(), lambda *a: reply(), cancelled_readback])
        self.client._query.side_effect = lambda *args: next(values)(*args)
        self.assertIn("尚未核实", self.run_action())
        self.assertEqual(self.client._query.call_count, 3)
        self.client.session.post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
