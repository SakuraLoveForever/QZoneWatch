"""Apply an explicitly enabled reciprocal QQ Space access restriction.

No call originates here unless the caller supplies four explicit denials.
The remote blacklist is the authority for confirming a write.
"""
from __future__ import annotations

import re


READ_ENDPOINT = "base.qzone.qq.com/cgi-bin/buddy/cgi_get_black"
WRITE_URL = "https://user.qzone.qq.com/proxy/domain/w.qzone.qq.com/cgi-bin/right/cgi_black_action_new"
MODULES = ("主页", "说说", "相册", "留言板")


def _valid_uin(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{4,11}", value) is not None


def _blacklist(client, account):
    reply = client._query(READ_ENDPOINT, {"uin": account, "fupdate": "1", "useutf8": "1"})
    if (not isinstance(reply, dict) or type(reply.get("code")) is not int or reply["code"] != 0
            or ("subcode" in reply and (type(reply["subcode"]) is not int or reply["subcode"] != 0))):
        raise ValueError("名单接口未成功")
    data = reply.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("名单格式无效")
    for container in (reply, data):
        for key in ("hasMore", "has_more", "more"):
            if key in container and container[key] is not False and container[key] != 0:
                raise ValueError("名单未读取完整")
        for key in ("next", "next_offset", "next_cursor"):
            if container.get(key) not in (None, "", 0):
                raise ValueError("名单未读取完整")
    rows = data["items"]
    if len(rows) > 1000:
        raise ValueError("名单数量异常")
    result = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("名单条目无效")
        value = row.get("uin")
        if type(value) not in (str, int):
            raise ValueError("名单号码无效")
        uin = str(value)
        if not _valid_uin(uin) or uin in result:
            raise ValueError("名单号码无效或重复")
        result.add(uin)
    return result


def reciprocate(client, uin, states, stop):
    """Return an audit message, or empty string when the input is ineligible.

    The caller must expose this as a separately enabled account-changing option.
    Only adding a restriction is supported. No automatic removal is performed.
    """
    if not isinstance(states, dict) or any(states.get(k) != "拒绝" for k in MODULES):
        return ""
    account = client.uin
    if not _valid_uin(account) or not _valid_uin(uin) or account == uin:
        return "未执行对等限制，目标 QQ 号无效或为本人"
    if stop.is_set():
        return "未执行对等限制，任务已停止"
    try:
        if client.home(uin) != "拒绝":
            return "未执行对等限制，主页复核未确认拒绝访问"
    except Exception:
        return "未执行对等限制，主页复核失败"
    if stop.is_set():
        return "未执行对等限制，任务已停止"
    try:
        before = _blacklist(client, account)
    except Exception:
        return "未执行对等限制，未能完整读取本人空间禁访名单"
    if uin in before:
        return "对方已在本人空间禁访名单中，未重复提交"
    if stop.is_set():
        return "未执行对等限制，任务已停止"
    if client.uin != account:
        return "未执行对等限制，当前登录账号发生变化"
    p_skey = client._cookie("p_skey")
    if not p_skey or any(c in p_skey for c in "\r\n;"):
        return "未执行对等限制，当前登录凭据无效"
    try:
        token = client.gtk
    except Exception:
        return "未执行对等限制，当前登录凭据无效"
    if stop.is_set():
        return "未执行对等限制，任务已停止"
    headers = {
        "Referer": f"https://user.qzone.qq.com/{account}",
        "Origin": "https://user.qzone.qq.com",
        # These legacy CGI endpoints reject a global skey alongside a domain ticket.
        "Cookie": f"uin=o{account}; p_uin=o{account}; p_skey={p_skey}",
    }
    response = None
    try:
        response = client.session.post(
            WRITE_URL, params={"g_tk": token},
            data={"uin": account, "act_uin": uin, "action": "1", "fupdate": "1",
                  "g_tk": token, "qzreferrer": f"https://user.qzone.qq.com/{account}"},
            headers=headers, timeout=(8, 25), allow_redirects=False,
        )
    except Exception:
        # A timeout may happen after the server accepts the write. Never retry it.
        pass
    finally:
        if response is not None:
            response.close()
    if stop.is_set():
        return "对等限制请求已尝试发送，任务已停止，结果尚未核实，请手动核对"
    if client.uin != account:
        return "对等限制请求已尝试发送，登录账号发生变化，结果尚未核实，请手动核对"
    try:
        after = _blacklist(client, account)
    except Exception:
        return "对等限制请求已尝试发送，读取禁访名单复核失败，结果尚未确认，未自动重试"
    if client.uin != account:
        return "对等限制请求已尝试发送，登录账号发生变化，结果尚未核实，请手动核对"
    if uin in after:
        return "已核实对方进入本人空间禁访名单，对等限制生效"
    return "对等限制结果未确认，未在本人空间禁访名单中查到对方，请手动核对，未自动重试"
