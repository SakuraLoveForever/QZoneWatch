"""Apply a separately confirmed QQ Space access restriction.

No call originates here unless the caller supplies three explicit denials.
The owner's entry settings and restriction list are read back after a write.
The public QQ settings script documents that a restriction only blocks comments
while the space is public, so that case never starts an account-changing request.
"""
from __future__ import annotations

import re
import time

from qzonewatch.core.provider import ProviderError, SessionExpired
from qzonewatch.core.traceless import TracelessViolation, assert_traceless


READ_ENDPOINT = "base.qzone.qq.com/cgi-bin/buddy/cgi_get_black"
ENTRY_ENDPOINT = "base.qzone.qq.com/cgi-bin/right/get_entryright.cgi"
WRITE_URL = "https://user.qzone.qq.com/proxy/domain/w.qzone.qq.com/cgi-bin/right/cgi_black_action_new"
MODULES = ("主页", "说说", "留言板")
ENTRY_VISIBILITY_MASK = 458752


def _valid_uin(value):
    return isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{4,11}", value) is not None


def _entry_is_public(client, account):
    """Read only the current owner's visibility mode, without changing it.

    Protocol reference is Tencent's public permit/scripts/limitlist.js.
    Its UI uses flag & 458752 == 0 for public access, where restrictions affect
    comments only. It uses nonzero modes for restricted or private access.
    """
    reply = client._query(ENTRY_ENDPOINT, {"uin": account, "ver": "1", "fupdate": "1", "rd": str(time.time())})
    if not isinstance(reply, dict) or type(reply.get("code")) is not int or reply["code"] != 0:
        code = reply.get("code") if isinstance(reply, dict) else None
        raise ValueError(f"空间访问范围接口未成功，code={code}")
    if "subcode" in reply and (type(reply["subcode"]) is not int or reply["subcode"] != 0):
        raise ValueError(f"空间访问范围接口未成功，subcode={reply.get('subcode')}")
    data = reply.get("data")
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        raise ValueError("空间访问范围格式无效")
    item = items[0]
    if "uin" in item and str(item["uin"]) != account:
        raise ValueError("空间访问范围账号不符")
    flag = item.get("flag")
    if type(flag) is not int or not 0 <= flag <= 0x7FFFFFFF:
        raise ValueError("空间访问范围未知")
    return flag & ENTRY_VISIBILITY_MASK == 0


def _blacklist(client, account):
    reply = client._query(READ_ENDPOINT, {"uin": account, "fupdate": "1", "useutf8": "1", "rd": str(time.time())})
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


def reciprocate(client, uin, states, stop, required_modules=MODULES):
    """Return an audit message, or empty string when the input is ineligible.

    The caller must obtain confirmation for the concrete owner and target list.
    Supplied results are used without visiting the target again.
    Only adding a restriction is supported. No automatic removal is performed.
    """
    required = tuple(m for m in MODULES if m in (required_modules or ()))
    if not required or not isinstance(states, dict) or any(states.get(k) != "拒绝" for k in required):
        return ""
    account = client.uin
    if not _valid_uin(account) or not _valid_uin(uin) or account == uin:
        return "未执行对等限制，目标 QQ 号无效或为本人"
    if stop.is_set():
        return "未执行对等限制，任务已停止"
    try:
        if _entry_is_public(client, account):
            return "未执行对等限制，当前空间为所有人可见，限制名单仅限制评论回复；请先在 QQ 调整谁能看我的空间"
    except (SessionExpired, TracelessViolation):
        raise
    except (ValueError, ProviderError) as exc:
        return f"未执行对等限制，未能确认本人空间的访问范围（{exc}）"
    except Exception:
        return "未执行对等限制，未能确认本人空间的访问范围"
    if stop.is_set():
        return "未执行对等限制，任务已停止"
    if client.uin != account:
        return "未执行对等限制，当前登录账号发生变化"
    try:
        before = _blacklist(client, account)
    except (SessionExpired, TracelessViolation):
        raise
    except (ValueError, ProviderError) as exc:
        return f"未执行对等限制，未能完整读取本人空间禁访名单（{exc}）"
    except Exception:
        return "未执行对等限制，未能完整读取本人空间禁访名单"
    if stop.is_set():
        return "未执行对等限制，任务已停止"
    if client.uin != account:
        return "未执行对等限制，当前登录账号发生变化"
    if uin in before:
        return "对方已在本人空间限制名单中，未重复提交；当前空间访问范围为非公开"
    p_skey = client._cookie("p_skey")
    if not p_skey or any(c in p_skey for c in "\r\n;"):
        return "未执行对等限制，当前登录凭据无效"
    try:
        token = client.gtk
    except Exception:
        return "未执行对等限制，当前登录凭据无效"
    assert_traceless(WRITE_URL, own_uin=account)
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
    except TracelessViolation:
        raise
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
        if stop.is_set():
            return "对等限制请求已尝试发送，任务已停止，结果尚未核实，请手动核对"
        if client.uin != account:
            return "对等限制请求已尝试发送，登录账号发生变化，结果尚未核实，请手动核对"
        public_after = _entry_is_public(client, account)
    except TracelessViolation:
        raise
    except Exception:
        return "对等限制请求已尝试发送，读取禁访名单复核失败，结果尚未确认，未自动重试"
    if stop.is_set():
        return "对等限制请求已尝试发送，任务已停止，结果尚未核实，请手动核对"
    if client.uin != account:
        return "对等限制请求已尝试发送，登录账号发生变化，结果尚未核实，请手动核对"
    if uin in after:
        if public_after:
            return "已加入本人空间限制名单，但访问范围已变为所有人可见，尚未确认禁止浏览，请在 QQ 核对"
        return "已核实对方进入本人空间限制名单，访问范围为非公开；请从对方账号核对实际浏览效果"
    return "对等限制结果未确认，未在本人空间禁访名单中查到对方，请手动核对，未自动重试"
