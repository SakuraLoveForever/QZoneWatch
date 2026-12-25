"""Local QQNT web quick-login helpers.

The request sequence follows NatoliumP/iss-qzone-bot's QQNT quick-login flow:
xlogin -> local /pt_get_uins -> local /pt_get_st -> Tencent /jump -> check_sig.
Local requests are forced to 127.0.0.1 and never leave the loopback interface.
Only the two read-only local endpoints are used; no local QQ database is read.
"""
from __future__ import annotations

import json
import random
import re
import warnings
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import InsecureRequestWarning
from urllib3.poolmanager import PoolManager, pool_classes_by_scheme

from qzonewatch.core.traceless import assert_traceless, LOCAL_LOGIN_HOST

warnings.filterwarnings("ignore", category=InsecureRequestWarning)

DEFAULT_PORTS = (4301, 4303, 4305, 4307, 4309)
XLOGIN_URL = "https://xui.ptlogin2.qq.com/cgi-bin/xlogin"
JUMP_URL = "https://ssl.ptlogin2.qq.com/jump"
XLOGIN_REFERER = "https://xui.ptlogin2.qq.com/"
QZONE_APPID = "549000912"
QZONE_DAID = "5"
QZONE_S_URL = "https://qzs.qq.com/qzone/v5/loginsucc.html?para=izone"
XLOGIN_PARAMS = {
    "proxy_url": "https://qzs.qq.com/qzone/v6/portal/proxy.html",
    "daid": QZONE_DAID, "hide_title_bar": "1", "low_login": "0",
    "qlogin_auto_login": "1", "no_verifyimg": "1", "link_target": "blank",
    "appid": QZONE_APPID, "style": "22", "target": "self",
    "s_url": QZONE_S_URL, "pt_qr_app": "手机QQ空间",
    "pt_qr_link": "https://z.qzone.com/download.html",
    "self_regurl": "https://qzs.qq.com/qzone/web/reg/index.html",
    "pt_qr_help_link": "https://z.qzone.com/download.html", "pt_no_auth": "0",
}


class LocalLoginUnavailable(RuntimeError):
    """No eligible local QQ session or local quick-login could not complete."""


class _LoopbackHTTPSConnection(HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Keep hostname/SNI but always dial IPv4 loopback, ignoring DNS/proxies.
        self._dns_host = "127.0.0.1"


class _LoopbackHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _LoopbackHTTPSConnection


class _LoopbackAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        self._pool_connections = connections
        self._pool_maxsize = maxsize
        self._pool_block = block
        manager = PoolManager(num_pools=connections, maxsize=maxsize, block=block, **pool_kwargs)
        manager.pool_classes_by_scheme = {**pool_classes_by_scheme, "https": _LoopbackHTTPSConnectionPool}
        self.poolmanager = manager

    def send(self, request, **kwargs):
        assert_traceless(request.url)
        return super().send(request, **kwargs)


def decode_response(response) -> str:
    content = getattr(response, "content", b"")
    if isinstance(content, (bytes, bytearray)):
        for encoding in ("utf-8", "gb18030"):
            try:
                return bytes(content).decode(encoding)
            except UnicodeDecodeError:
                continue
        return bytes(content).decode("utf-8", "replace")
    return str(getattr(response, "text", ""))


def _normalize_uin(value) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    digits = str(value).strip().lstrip("oO").lstrip("0")
    return digits if digits.isdigit() and 5 <= len(digits) <= 12 else ""


def extract_json_array(text: str) -> list:
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        value = json.loads(text[start:end + 1])
    except (ValueError, TypeError):
        return []
    return value if isinstance(value, list) else []


def extract_callback_args(text: str) -> list[str]:
    match = re.search(r"\((.*)\)", text, re.S)
    return re.findall(r"'([^']*)'", match.group(1)) if match else []


def normalize_accounts(items) -> list[dict]:
    accounts = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        uin = _normalize_uin(item.get("uin") or item.get("account"))
        if not uin:
            continue
        accounts.append({"uin": uin, "nickname": str(item.get("nickname") or ""),
                         "account": item.get("account")})
    return accounts


def select_account(accounts: list[dict], preferred_uin: str = "") -> dict:
    if not accounts:
        raise LocalLoginUnavailable("未检测到本机已登录的 QQ，请确认 PC QQ 正在运行并已登录，或使用扫码登录")
    wanted = _normalize_uin(preferred_uin)
    if wanted:
        for account in accounts:
            if account["uin"] == wanted:
                return account
    return accounts[0]


class LocalQQTransport:
    """Read local QQNT quick-login state through loopback HTTPS only."""
    def __init__(self, ports=DEFAULT_PORTS, timeout: float = 5.0):
        self.ports = tuple(ports)
        self.timeout = timeout
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.verify = False
        self.session.mount("https://", _LoopbackAdapter())

    def close(self):
        self.session.close()

    def _get(self, port: int, path: str, params: dict, token: str):
        url = f"https://{LOCAL_LOGIN_HOST}:{port}{path}"
        headers = {
            "Host": f"{LOCAL_LOGIN_HOST}:{port}",
            "Referer": XLOGIN_REFERER,
            "Cookie": f"pt_local_token={token}",
        }
        return self.session.get(url, params=params, headers=headers, timeout=self.timeout, allow_redirects=False)

    def discover(self, token: str) -> tuple[int, list[dict]]:
        for port in self.ports:
            try:
                response = self._get(port, "/pt_get_uins", {
                    "callback": "ptui_getuins_CB", "r": f"{random.random():.16f}", "pt_local_tk": token,
                }, token)
                try:
                    if response.status_code != 200:
                        continue
                    accounts = normalize_accounts(extract_json_array(decode_response(response)))
                    if accounts:
                        return port, accounts
                finally:
                    response.close()
            except requests.RequestException:
                continue
        raise LocalLoginUnavailable("未检测到本机已登录的 QQ，请确认 PC QQ 正在运行并已登录，或使用扫码登录")

    def fetch_clientkey(self, port: int, token: str, uin: str) -> tuple[str, str]:
        try:
            response = self._get(port, "/pt_get_st", {
                "clientuin": uin, "callback": "ptui_getst_CB",
                "r": f"{random.random():.16f}", "pt_local_tk": token,
            }, token)
        except requests.RequestException:
            raise LocalLoginUnavailable("读取本机 QQ 快捷登录凭据失败，请确认 QQ 仍在线后重试") from None
        try:
            if response.status_code != 200:
                raise LocalLoginUnavailable("读取本机 QQ 快捷登录凭据失败，请确认 QQ 仍在线后重试")
            body = decode_response(response)
            clientkey = ""
            keyindex = ""
            for jar in (response.cookies, self.session.cookies):
                clientkey = clientkey or jar.get("clientkey") or ""
                keyindex = keyindex or jar.get("keyindex") or ""
            if not clientkey:
                match = re.search(r"clientkey['\"]?\s*[:=]\s*['\"]?([A-Za-z0-9_\-]+)", body)
                clientkey = match.group(1) if match else ""
            if not keyindex:
                match = re.search(r"keyindex\s*[:=]\s*(\d+)", body)
                keyindex = match.group(1) if match else ""
            if not clientkey:
                raise LocalLoginUnavailable("本机 QQ 没有返回快捷登录凭据，请确认 QQ 仍在线后重试")
            return clientkey, keyindex
        finally:
            response.close()


def exchange_clientkey(client, *, uin: str, clientkey: str, keyindex: str, token: str,
                       initial_cookies: dict[str, str]) -> str:
    """Exchange the local clientkey through Tencent's jump/check_sig chain.

    ``client`` is a provider.Client; using its guarded _get keeps every remote hop
    inside the traceless allowlist. Returns the resulting p_skey.
    """
    candidates = []
    for candidate in (keyindex, "9", "19"):
        if candidate and str(candidate) not in candidates:
            candidates.append(str(candidate))
    for candidate in candidates:
        jump_cookies = dict(initial_cookies)
        jump_cookies.update({"pt_local_token": token, "clientuin": uin, "clientkey": clientkey})
        headers = {
            "Referer": XLOGIN_REFERER,
            "Cookie": "; ".join(f"{key}={value}" for key, value in jump_cookies.items() if value),
        }
        params = {
            "clientuin": uin, "keyindex": candidate, "pt_aid": QZONE_APPID,
            "daid": QZONE_DAID, "u1": QZONE_S_URL, "pt_local_tk": token,
            "pt_3rd_aid": "0", "ptopt": "1", "style": "40",
        }
        response = client._get(JUMP_URL, params=params, headers=headers)
        try:
            body = decode_response(response)
            location = response.headers.get("Location", "")
        finally:
            response.close()
        args = extract_callback_args(body)
        check_sig = location if location.startswith("http") else ""
        if not check_sig and len(args) >= 2 and args[0] == "0" and args[1].startswith("http"):
            check_sig = args[1]
        if not check_sig:
            continue
        seen = set()
        current = check_sig
        for _ in range(8):
            if not current or current in seen:
                break
            seen.add(current)
            response = client._get(current, headers={"Referer": XLOGIN_REFERER})
            try:
                next_url = response.headers.get("Location", "")
                status = response.status_code
            finally:
                response.close()
            if status in (301, 302, 303, 307, 308) and next_url:
                current = urljoin(current, next_url)
                continue
            break
        p_skey = client.session.cookies.get("p_skey")
        if p_skey:
            return p_skey
    raise LocalLoginUnavailable("本机 QQ 已登录，但换取 QQ 空间授权失败，请重试或改用扫码登录")
