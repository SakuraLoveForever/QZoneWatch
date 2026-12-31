"""Hard request boundary for traceless QZone reads.

QZone's recent-visitor list is normally triggered by opening a space page. This
module mirrors qq-fetch's TracelessViolationError idea, but enforces a strict
host + path allowlist at the requests adapter so redirects and future call sites
cannot silently reach a friend's homepage, mood detail page or album page.
"""
from __future__ import annotations

from urllib.parse import unquote, urlsplit


class TracelessViolation(RuntimeError):
    """Raised before network I/O when a URL would leave the data-API boundary."""


# Most QQ Space data APIs are proxied below /proxy/domain/. Keep this list
# explicit: fcg_list_album_v3 is intentionally absent because previous testing
# saw it create a visitor record; mood detail pages are also excluded.
API_PATHS = frozenset({
    "/proxy/domain/r.qzone.qq.com/cgi-bin/tfriend/friend_ship_manager.cgi",
    "/proxy/domain/r.qzone.qq.com/cgi-bin/tfriend/friend_show_qqfriends.cgi",
    "/proxy/domain/base.qzone.qq.com/cgi-bin/user/cgi_userinfo_get_all",
    "/proxy/domain/m.qzone.qq.com/cgi-bin/new/get_msgb",
    "/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6",
    "/proxy/domain/ic2.qzone.qq.com/cgi-bin/feeds/feeds3_html_more",
    "/proxy/domain/base.qzone.qq.com/cgi-bin/right/get_entryright.cgi",
    "/proxy/domain/base.qzone.qq.com/cgi-bin/buddy/cgi_get_black",
    "/proxy/domain/w.qzone.qq.com/cgi-bin/right/cgi_black_action_new",
})
API_HOSTS = frozenset({"user.qzone.qq.com", "h5.qzone.qq.com"})
LOGIN_PATHS = frozenset({
    ("xui.ptlogin2.qq.com", "/cgi-bin/xlogin"),
    ("ssl.ptlogin2.qq.com", "/ptqrshow"),
    ("ssl.ptlogin2.qq.com", "/ptqrlogin"),
    ("qzs.qq.com", "/qzone/v5/loginsucc.html"),
})
# Local QQNT quick-login service. Only these two read-only paths are allowed
# on loopback ports; the session is also forced to dial 127.0.0.1 directly.
LOCAL_LOGIN_HOST = "localhost.ptlogin2.qq.com"
LOCAL_LOGIN_PORTS = frozenset({4301, 4303, 4305, 4307, 4309})
LOCAL_LOGIN_PATHS = frozenset({"/pt_get_uins", "/pt_get_st"})


def _own_center_paths(own_uin: str) -> frozenset[str]:
    if not isinstance(own_uin, str) or not own_uin.isdigit() or not own_uin:
        return frozenset()
    return frozenset((f"/{own_uin}", f"/{own_uin}/", f"/{own_uin}/infocenter"))


def traceless_reason(url: str, *, own_uin: str = "", media: bool = False) -> str:
    """Return an empty string when URL is allowed, else a short refusal reason.

    ``media=True`` additionally accepts the CDN hosts used by the downloader,
    but still refuses every QZone page host such as user.qzone.qq.com.
    """

    try:
        parsed = urlsplit(str(url))
        port = parsed.port
    except (TypeError, ValueError):
        return "地址格式无效"
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return "只允许标准 HTTPS 地址"
    if not host:
        return "缺少主机名"
    raw_path = parsed.path or ""
    if "\\" in raw_path or "%5c" in raw_path.lower() or "\x00" in raw_path:
        return "地址路径无效"
    path = unquote(raw_path)
    if not path.startswith("/") or ".." in path.split("/") or "//" in path:
        return "地址路径无效"
    if (host == LOCAL_LOGIN_HOST and port in LOCAL_LOGIN_PORTS
            and path in LOCAL_LOGIN_PATHS):
        return ""
    if port not in (None, 443):
        return "只允许标准 HTTPS 地址"
    if host in API_HOSTS and path in API_PATHS:
        return ""
    if (host, path) in LOGIN_PATHS:
        return ""
    if (host == "ptlogin2.qq.com" or host.endswith(".ptlogin2.qq.com")
            or (host.startswith("ptlogin2.") and host.endswith(".qq.com"))
            or host == "qzs.qq.com"):
        return ""
    if host == "user.qzone.qq.com" and path in _own_center_paths(own_uin):
        return ""
    if host == "user.qzone.qq.com" and any(part.isdigit() for part in path.split("/")):
        return "目标是空间主页或页面"
    if media:
        if host == "qzone.qq.com" or host.endswith(".qzone.qq.com"):
            return "目标是空间页面或相册页"
        allowed = ("qpic.cn", "gtimg.cn", "gtimg.com", "qqvideo.tc.qq.com")
        if (host == "qq.com" or host.endswith(".qq.com")
                or any(host == d or host.endswith("." + d) for d in allowed)):
            return ""
    return "地址不在无痕数据接口白名单中"


def is_traceless(url: str, *, own_uin: str = "", media: bool = False) -> bool:
    return not traceless_reason(url, own_uin=own_uin, media=media)


def assert_traceless(url: str, *, own_uin: str = "", media: bool = False) -> None:
    """Block any URL outside the allowlist before a request can be sent."""
    reason = traceless_reason(url, own_uin=own_uin, media=media)
    if reason:
        raise TracelessViolation("无痕模式已拦截请求：" + reason)
