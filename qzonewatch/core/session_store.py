"""Windows current-user DPAPI storage for QQ Space login cookies.

Only QQ Space domain tickets are persisted. Files are atomically replaced and
never contain plaintext cookies. Restoring validates only the owner's account.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import tempfile
import time

import requests

from qzonewatch.core.provider import Cancelled, ProviderError, SessionExpired, _api_status


class SessionStoreError(OSError):
    pass


_MAX = 64 * 1024
_MAGIC = b"QZoneWatch session v1\0"
_UIN = re.compile(r"[1-9][0-9]{4,11}\Z")
_TRUSTED = {"qq.com", "qzone.qq.com", "user.qzone.qq.com"}
_NAMES = {"p_skey", "p_uin", "uin"}


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _blob(raw):
    buffer = ctypes.create_string_buffer(raw)
    return _Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer


def _crypt(raw, account, decrypt=False):
    if os.name != "nt":
        raise SessionStoreError("保存登录状态需要 Windows 用户数据保护服务")
    incoming, input_buffer = _blob(raw)
    entropy, entropy_buffer = _blob(("QZoneWatch/current-user/v1/" + account).encode("ascii"))
    outgoing = _Blob()
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    function = library.CryptUnprotectData if decrypt else library.CryptProtectData
    function.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    function.restype = wintypes.BOOL
    # UI_FORBIDDEN only. Omitting LOCAL_MACHINE binds protection to this user.
    try:
        if not function(ctypes.byref(incoming), None, ctypes.byref(entropy), None, None, 1,
                        ctypes.byref(outgoing)):
            raise SessionStoreError("本机登录状态无法读取，请重新扫码")
        if not 0 < outgoing.cbData <= _MAX:
            raise SessionStoreError("本机登录状态格式无效，请重新扫码")
        return ctypes.string_at(outgoing.pbData, outgoing.cbData)
    finally:
        if outgoing.pbData:
            ctypes.memset(outgoing.pbData, 0, outgoing.cbData)
            free(ctypes.cast(outgoing.pbData, ctypes.c_void_p))
        ctypes.memset(input_buffer, 0, len(input_buffer))
        ctypes.memset(entropy_buffer, 0, len(entropy_buffer))


def _account(value):
    if not isinstance(value, str) or not _UIN.fullmatch(value):
        raise SessionStoreError("登录账号格式无效")
    return value


def _path(data, account):
    base = Path(data).expanduser().resolve()
    folder = base / ".sessions"
    if folder.is_symlink() or not folder.resolve().is_relative_to(base):
        raise SessionStoreError("登录状态目录无效")
    target = folder / (account + ".dpapi")
    if target.is_symlink() or not target.resolve().is_relative_to(base):
        raise SessionStoreError("登录状态文件无效")
    return target


def _write(data, account, payload):
    raw = _MAGIC + json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if len(raw) > _MAX // 2:
        raise SessionStoreError("登录状态过大，未保存")
    encrypted = _crypt(raw, account)
    path = _path(data, account)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix="session-", suffix=".part", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(encrypted)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read(data, account):
    try:
        path = _path(data, account)
        if not 0 < path.stat().st_size <= _MAX:
            raise ValueError
        raw = _crypt(path.read_bytes(), account, decrypt=True)
        if not raw.startswith(_MAGIC):
            raise ValueError
        payload = json.loads(raw[len(_MAGIC):])
        if not isinstance(payload, dict) or payload.get("version") != 1 or payload.get("account") != account:
            raise ValueError
        return payload
    except (OSError, ValueError, TypeError, UnicodeError):
        raise SessionStoreError("本机登录状态无法读取，请重新扫码") from None


def _cookies(payload, account):
    rows = payload.get("cookies")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 3:
        raise SessionStoreError("本机登录状态格式无效，请重新扫码")
    found = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"name", "value", "expires"}:
            raise SessionStoreError("本机登录状态格式无效，请重新扫码")
        name, value, expires = row["name"], row["value"], row["expires"]
        if (not isinstance(name, str) or name not in _NAMES or name in found or not isinstance(value, str) or not value
                or len(value) > 8192 or any(c in value for c in "\r\n;\0")
                or (expires is not None and (type(expires) is not int or expires <= 0))):
            raise SessionStoreError("本机登录状态格式无效，请重新扫码")
        if name in {"p_uin", "uin"} and value.lstrip("o0") != account:
            raise SessionStoreError("保存的登录账号不匹配，请重新扫码")
        found[name] = row
    if "p_skey" not in found or "p_uin" not in found:
        raise SessionStoreError("本机登录状态不完整，请重新扫码")
    return found


def save(client, data: Path):
    account = _account(client.uin)
    candidates = {}
    for cookie in client.session.cookies:
        if (cookie.name in _NAMES and cookie.domain.lstrip(".").lower() in _TRUSTED
                and cookie.path == "/"):
            candidates[cookie.name] = {"name": cookie.name, "value": cookie.value,
                                       "expires": cookie.expires}
    if "p_uin" not in candidates and "uin" in candidates:
        candidates["p_uin"] = dict(candidates["uin"], name="p_uin")
    payload = {"version": 1, "account": account, "cookies": list(candidates.values())}
    rows = _cookies(payload, account)
    if rows["p_skey"]["expires"] is not None and rows["p_skey"]["expires"] <= time.time():
        raise SessionExpired("登录已失效，请重新扫码")
    _write(data, account, payload)
    _write(data, "last", {"version": 1, "account": "last", "uin": account})


def last_account(data: Path) -> str:
    try:
        return _account(_read(data, "last").get("uin"))
    except SessionStoreError:
        return ""


def has(data: Path, account: str) -> bool:
    try:
        _cookies(_read(data, _account(account)), account)
        return True
    except SessionStoreError:
        return False


def _clear(client):
    client.session.cookies.clear()
    client.uin = ""
    client.qzonetoken = ""
    client._cursor = {0: ("0", "")}


def restore(client, data: Path, account: str, stop) -> str:
    account = _account(account)
    rows = _cookies(_read(data, account), account)
    if stop.is_set():
        raise Cancelled("恢复登录已取消")
    _clear(client)
    try:
        if rows["p_skey"]["expires"] is not None and rows["p_skey"]["expires"] <= time.time():
            raise SessionExpired("保存的登录已过期，请重新扫码")
        for row in rows.values():
            client.session.cookies.set(row["name"], row["value"], domain=".qzone.qq.com",
                                       path="/", secure=True, expires=row["expires"])
        client.uin = account
        # This private owner-only list requires authentication. Public profile
        # data would not prove that the saved login was still accepted.
        result = client._query("r.qzone.qq.com/cgi-bin/tfriend/friend_ship_manager.cgi",
                               {"uin": account, "do": "1", "fupdate": "1", "clean": "1",
                                "format": "jsonp", "callback": "shine_Callback"})
        profile = result.get("data")
        if (_api_status(result) != "开放" or not isinstance(profile, dict)
                or not isinstance(profile.get("items_list"), list)
                or any(not isinstance(item, dict) or not _UIN.fullmatch(str(item.get("uin", "")))
                       for item in profile["items_list"])):
            raise ProviderError("保存的登录暂时无法验证，请稍后重试")
        for field in ("uin", "hostUin", "hostuin"):
            if profile.get(field) not in (None, "") and str(profile[field]).lstrip("o0") != account:
                raise SessionStoreError("登录账号验证不匹配，请重新扫码")
        if stop.is_set():
            raise Cancelled("恢复登录已取消")
        response = client._get(f"https://user.qzone.qq.com/{account}/infocenter")
        try:
            if response.status_code == 401 or (response.status_code in (301, 302, 303, 307, 308)
                    and "login" in response.headers.get("Location", "").lower()):
                raise SessionExpired("保存的登录已失效，请重新扫码")
            if response.status_code != 200 or len(response.content) > 12 * 1024 * 1024:
                raise ProviderError("本人空间暂时无法读取，请稍后重试")
            response.encoding = "utf-8"
            markup = response.text
            identity = re.search(r'\bg_iLoginUin\s*=\s*[\"\']?([0-9]+)', markup)
            if identity and identity.group(1).lstrip("0") != account:
                raise SessionExpired("保存的登录账号已变更，请重新扫码")
            token = re.search(r'g_qzonetoken\s*=\s*\(function\(\)\s*\{\s*try\s*\{\s*return\s*[\"\']([^\"\']+)', markup)
            if not token:
                token = re.search(r'g_qzonetoken\s*=\s*[\"\']([^\"\']+)', markup)
            client.qzonetoken = token.group(1) if token else ""
        finally:
            response.close()
        if stop.is_set():
            raise Cancelled("恢复登录已取消")
        save(client, data)
        return account
    except (SessionExpired, Cancelled, ProviderError, SessionStoreError):
        _clear(client)
        raise
    except (OSError, ValueError, TypeError, requests.RequestException):
        _clear(client)
        raise ProviderError("恢复登录失败，请检查网络后重试") from None


def forget(data: Path, account: str):
    account = _account(account)
    _path(data, account).unlink(missing_ok=True)
    if last_account(data) == account:
        _path(data, "last").unlink(missing_ok=True)
