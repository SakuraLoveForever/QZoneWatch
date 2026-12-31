"""QQ 空间无痕只读请求适配器。只调用白名单内的数据接口，不打开目标空间页面。

协议依据 qinjintian/qq-zone、Mioyui/qq-fetch 与 2015winter/QZoneExporter
的公开请求形状，本文件独立实现。TracelessAdapter 在 socket 写入前拦截
主页、说说详情页、相册页及未知地址。不调用点赞、发文、访问上报或访客删除接口。
登录凭据仅保存在进程内存，错误信息不包含请求地址或响应原文。
"""
from __future__ import annotations

import html
import io
import json
import re
import threading
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter
from PIL import Image

from qzonewatch.core.traceless import TracelessViolation, assert_traceless

BASE = "https://user.qzone.qq.com/proxy/domain/"
LOGIN_CODES = {-3000, -4001, -87998}
MAX_MEDIA = 128 * 1024 * 1024


class ProviderError(RuntimeError):
    pass


class WafBlocked(ProviderError):
    def __init__(self):
        super().__init__("请求被腾讯 WAF 拦截（HTTP 501），已停止请求，请稍后再试")


class SessionExpired(ProviderError):
    pass


class Cancelled(ProviderError):
    pass


def _token(value: str, seed: int = 5381) -> int:
    for character in value:
        seed = (seed * 33 + ord(character)) & 0x7FFFFFFF
    return seed


def _decode_js(value: str) -> str:
    def replace(match):
        code = match.group(1)
        if code.startswith(("x", "u")):
            return chr(int(code[1:], 16))
        return {"n": "\n", "r": "\r", "t": "\t"}.get(code, code)
    return re.sub(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)", replace, value)


def _field(raw: str, name: str) -> str:
    match = re.search(r"(?:^|[,{}])\s*[\"']?" + re.escape(name) +
                      r"[\"']?\s*:\s*(?:'((?:\\.|[^'\\])*)'|\"((?:\\.|[^\"\\])*)\"|(-?\d+))", raw, re.S)
    if not match:
        return ""
    return _decode_js(next(value for value in match.groups() if value is not None))


def _json(raw: str) -> dict:
    raw = raw.strip().lstrip("\ufeff")
    if not raw.startswith("{"):
        match = re.fullmatch(r"[\w.$]+\s*\(\s*(\{.*\})\s*\)\s*;?", raw, re.S)
        if not match:
            raise ProviderError("接口返回格式无法识别，请稍后重试")
        raw = match.group(1)
    try:
        result = json.loads(raw)
    except (ValueError, TypeError):
        raise ProviderError("接口返回格式无法识别，请稍后重试") from None
    if not isinstance(result, dict):
        raise ProviderError("接口返回格式无法识别，请稍后重试")
    return result


class _JsLiteralParser:
    """Pure-data, non-executing parser for legacy QZone JS object literals."""

    def __init__(self, src: str):
        self.src = src
        self.n = len(src)
        self.i = 0

    def skip_ws_and_comments(self):
        src, n = self.src, self.n
        while self.i < n:
            ch = src[self.i]
            if ch in " \t\r\n\f\v":
                self.i += 1
            elif ch == "/" and self.i + 1 < n and src[self.i + 1] == "/":
                self.i += 2
                while self.i < n and src[self.i] not in "\r\n":
                    self.i += 1
            elif ch == "/" and self.i + 1 < n and src[self.i + 1] == "*":
                end = src.find("*/", self.i + 2)
                if end == -1:
                    raise ValueError("unclosed_comment")
                self.i = end + 2
            else:
                break

    def parse(self):
        self.skip_ws_and_comments()
        val = self._value(0)
        self.skip_ws_and_comments()
        if self.i != self.n:
            raise ValueError("trailing_tokens")
        return val

    def _value(self, depth: int):
        if depth > 64:
            raise ValueError("max_depth")
        self.skip_ws_and_comments()
        if self.i >= self.n:
            raise ValueError("unexpected_eof")
        ch = self.src[self.i]
        if ch == "{":
            return self._object(depth + 1)
        if ch == "[":
            return self._array(depth + 1)
        if ch in ('"', "'"):
            return self._string()
        if ch == "-" or ch.isdigit():
            return self._number()
        for word, val in (("true", True), ("false", False), ("null", None), ("undefined", None)):
            if self.src.startswith(word, self.i):
                end = self.i + len(word)
                if end == self.n or not (self.src[end].isalnum() or self.src[end] in "_$"):
                    self.i = end
                    return val
        raise ValueError("unexpected_token")

    def _object(self, depth: int) -> dict:
        self.i += 1  # '{'
        out = {}
        while True:
            self.skip_ws_and_comments()
            if self.i >= self.n:
                raise ValueError("unclosed_object")
            if self.src[self.i] == "}":
                self.i += 1
                return out
            ch = self.src[self.i]
            if ch in ('"', "'"):
                key = self._string()
            elif ch.isdigit():
                key = str(self._number())
            elif ch.isalpha() or ch in "_$":
                start = self.i
                while self.i < self.n and (self.src[self.i].isalnum() or self.src[self.i] in "_$"):
                    self.i += 1
                key = self.src[start:self.i]
            else:
                raise ValueError("invalid_key")
            self.skip_ws_and_comments()
            if self.i >= self.n or self.src[self.i] != ":":
                raise ValueError("expected_colon")
            self.i += 1
            val = self._value(depth)
            if key != "__proto__":
                out[key] = val
            self.skip_ws_and_comments()
            if self.i < self.n and self.src[self.i] == ",":
                self.i += 1
                continue
            if self.i < self.n and self.src[self.i] == "}":
                self.i += 1
                return out
            raise ValueError("expected_comma_or_brace")

    def _array(self, depth: int) -> list:
        self.i += 1  # '['
        out = []
        while True:
            self.skip_ws_and_comments()
            if self.i >= self.n:
                raise ValueError("unclosed_array")
            if self.src[self.i] == "]":
                self.i += 1
                return out
            if self.src[self.i] == ",":
                self.i += 1
                out.append(None)
                continue
            out.append(self._value(depth))
            self.skip_ws_and_comments()
            if self.i < self.n and self.src[self.i] == ",":
                self.i += 1
                continue
            if self.i < self.n and self.src[self.i] == "]":
                self.i += 1
                return out
            raise ValueError("expected_comma_or_bracket")

    def _string(self) -> str:
        quote = self.src[self.i]
        self.i += 1
        chars = []
        escapes = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "\\": "\\", "'": "'", '"': '"', "/": "/"}
        while self.i < self.n:
            ch = self.src[self.i]
            if ch == quote:
                self.i += 1
                return "".join(chars)
            if ch == "\\":
                self.i += 1
                if self.i >= self.n:
                    raise ValueError("unclosed_escape")
                esc = self.src[self.i]
                if esc in escapes:
                    chars.append(escapes[esc])
                    self.i += 1
                elif esc == "x" and self.i + 2 < self.n:
                    chars.append(chr(int(self.src[self.i + 1:self.i + 3], 16)))
                    self.i += 3
                elif esc == "u" and self.i + 4 < self.n:
                    chars.append(chr(int(self.src[self.i + 1:self.i + 5], 16)))
                    self.i += 5
                elif esc in "\r\n":
                    if esc == "\r" and self.i + 1 < self.n and self.src[self.i + 1] == "\n":
                        self.i += 2
                    else:
                        self.i += 1
                else:
                    chars.append(esc)
                    self.i += 1
            else:
                chars.append(ch)
                self.i += 1
        raise ValueError("unclosed_string")

    def _number(self):
        start = self.i
        if self.src[self.i] == "-":
            self.i += 1
        if self.src.startswith(("0x", "0X"), self.i):
            self.i += 2
            hex_start = self.i
            while self.i < self.n and self.src[self.i] in "0123456789abcdefABCDEF":
                self.i += 1
            if self.i == hex_start:
                raise ValueError("invalid_hex")
            return int(self.src[start:self.i], 16)
        is_float = False
        while self.i < self.n and self.src[self.i].isdigit():
            self.i += 1
        if self.i < self.n and self.src[self.i] == ".":
            is_float = True
            self.i += 1
            while self.i < self.n and self.src[self.i].isdigit():
                self.i += 1
        if self.i < self.n and self.src[self.i] in "eE":
            is_float = True
            self.i += 1
            if self.i < self.n and self.src[self.i] in "+-":
                self.i += 1
            while self.i < self.n and self.src[self.i].isdigit():
                self.i += 1
        token = self.src[start:self.i]
        return float(token) if is_float else int(token)


def _parse_qzone_js(raw: str) -> dict:
    """Parse legacy QZone JSONP/JS-literal/HTML-script callback payloads without eval."""
    try:
        return _json(raw)
    except ProviderError:
        pass
    text = str(raw or "").strip().lstrip("\ufeff")
    if not text:
        raise ProviderError("接口返回空响应")
    # Extract inline <script> callback payload if CGI returned an HTML wrapper.
    if text.startswith("<"):
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", text, re.I | re.S)
        extracted = ""
        for script in scripts:
            m = re.search(r"[\w.$]+\s*\(\s*(\{.*\})\s*\)\s*;?", script, re.S)
            if m:
                extracted = m.group(1)
                break
        if not extracted:
            raise ProviderError("接口返回了 HTML 页面，请重新授权或扫码登录")
        text = extracted
    else:
        text = re.sub(r"^(?:\s*(?://[^\r\n]*|/\*.*?\*/))*\s*", "", text, flags=re.S)
        text = re.sub(r"\s*(?:(?://[^\r\n]*|/\*.*?\*/)\s*)*$", "", text, flags=re.S)
        # Strip optional try { ... } catch (...) { ... } wrapper around JSONP callback.
        try_match = re.fullmatch(r"try\s*\{\s*(.*?)\s*\}\s*catch\s*\([^)]*\)\s*\{[^}]*\}\s*;?", text, re.S)
        if try_match:
            text = try_match.group(1).strip()
        cb_match = re.fullmatch(r"[\w.$]+\s*\(\s*(\{.*\})\s*\)\s*;?", text, re.S)
        if cb_match:
            text = cb_match.group(1)
    try:
        result = _JsLiteralParser(text).parse()
    except ValueError as exc:
        raise ProviderError(f"接口返回格式无法识别（{exc}）") from None
    if not isinstance(result, dict):
        raise ProviderError("接口返回非对象结构")
    return result


def _api_status(result: dict) -> str:
    """只认明确拒绝。未知返回、空列表及 HTTP 错误均不能推断屏蔽。"""
    layers = []
    layer = result
    while isinstance(layer, dict):
        message = " ".join(str(layer.get(key) or "") for key in ("message", "msg"))
        raw_code = layer.get("code", layer.get("ret"))
        try:
            code = int(raw_code) if raw_code is not None else None
        except (ValueError, TypeError):
            code = None
        if raw_code is not None or message.strip():
            layers.append((code, message))
        data = layer.get("data")
        layer = data.get("main") if isinstance(data, dict) else None
    # 先检查全部层级，避免内层拒绝遮蔽外层登录失效或风控提示。
    for code, message in layers:
        if code in LOGIN_CODES or re.search(r"登录.{0,5}(?:失效|过期)|(?:请.{0,5}登录)|未登录", message):
            raise SessionExpired("登录已失效，请重新扫码")
    if any(any(term in message for term in ("频繁", "系统繁忙", "网络异常", "稍后重试", "稍后再试", "验证码", "安全验证", "风控", "操作过快")) for _, message in layers):
        return "未知"
    states = []
    for code, message in layers:
        if code == -4009 or any(term in message for term in ("无权访问", "没有权限", "无权限", "禁止访问", "不允许访问", "没有访问权限")):
            states.append("拒绝")
        else:
            states.append("开放" if code == 0 else "未知")
    if not states or "未知" in states:
        return "未知"
    return "拒绝" if "拒绝" in states else "开放"


def _media_url(raw: str) -> str:
    raw = html.unescape(raw.strip())
    if raw.startswith("//"):
        raw = "https:" + raw
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    allowed = ("qpic.cn", "qq.com", "gtimg.cn", "gtimg.com", "video.qq.com", "qqvideo.tc.qq.com")
    if (parsed.scheme not in ("http", "https") or parsed.username or parsed.password or
            parsed.port not in (None, 80, 443) or not any(host == d or host.endswith("." + d) for d in allowed)):
        raise ProviderError("媒体地址不在允许的腾讯域名范围内")
    return parsed._replace(scheme="https").geturl()


class _Node:
    def __init__(self, tag="", attrs=()):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []

    def has(self, *names):
        return bool(set(self.attrs.get("class", "").split()) & set(names))

    def walk(self, skip_nested=False):
        yield self
        for child in self.children:
            if isinstance(child, _Node) and not (skip_nested and child.has("f-single", "f-repost", "f-forward")):
                yield from child.walk(skip_nested)

    def text(self):
        if self.tag in ("script", "style"):
            return ""
        if self.tag == "img":
            return self.attrs.get("alt", "")
        return "".join(c.text() if isinstance(c, _Node) else c for c in self.children).strip()


class _Tree(HTMLParser):
    def __init__(self, markup):
        super().__init__(convert_charrefs=True)
        self.root = _Node()
        self.stack = [self.root]
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"):
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self.stack[-1].tag == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        for index in range(len(self.stack)-1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, text):
        self.stack[-1].children.append(text)


def _stamp(value):
    try:
        return datetime.fromtimestamp(int(value)).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError, OverflowError, OSError):
        return str(value or "")


def _count(value):
    try:
        return max(0, int(value)) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _card_post(card, metadata=None):
    metadata = metadata or {}
    nodes = list(card.walk(skip_nested=True))
    def attr(*keys):
        for key in keys:
            for node in nodes:
                value = node.attrs.get(key)
                if value:
                    return value
        return ""
    owner = attr("data-uin") or str(metadata.get("uin") or metadata.get("opuin") or "")
    key = attr("data-key", "data-feedkey", "data-fkey", "data-tid") or str(metadata.get("key") or metadata.get("tid") or "")
    if not owner.isdigit() or not key:
        return None
    author = next((n.text() for n in nodes if n.has("f-name")), "")
    text_nodes = [n for n in nodes if n.has("content", "f-ct-txt", "f-info-txt", "txt-box", "f-title")]
    if not text_nodes:
        text_nodes = [n for n in nodes if n.has("f-info")]
    text = "\n".join(dict.fromkeys(n.text() for n in text_nodes if n.text())) or str(metadata.get("content") or "")
    media = []
    for node in nodes:
        if node.tag not in ("img", "video", "source"):
            continue
        raw_url = next((node.attrs[k] for k in ("data-originurl", "data-origin", "data-src", "src") if node.attrs.get(k)), "")
        try:
            url = _media_url(raw_url)
            if not any(s in (urlparse(url).hostname or "") for s in ("qlogo", "qzonestyle")) and url not in media:
                media.append(url)
        except (ProviderError, ValueError):
            continue
    comments = []
    for node in nodes:
        if node.has("comments-item", "comment-item", "f-comment"):
            parts = list(node.walk())
            content = "\n".join(n.text() for n in parts if n.has("comment-content", "comments-content", "comments-content-text", "text"))
            name = next((n.text() for n in parts if n.has("nickname", "comments-name")), "")
            comments.append({"uin": node.attrs.get("data-uin", ""), "name": name, "text": content or node.text()})
    comment_count = _count(attr("data-cmtnum", "data-cmtcount", "data-commentnum") or metadata.get("cmtnum"))
    like_count = _count(attr("data-likecnt", "data-likenum", "data-like") or metadata.get("likecount"))
    for node in nodes:
        if node.tag == "a" and node.has("item"):
            match = re.fullmatch(r"(赞|评论)\s*[（(](\d+)[)）]", node.text())
            if match:
                if match[1] == "赞":
                    like_count = int(match[2])
                else:
                    comment_count = int(match[2])
    liked = [{"uin": n.attrs.get("data-uin", ""), "name": n.text()} for n in nodes if n.has("like-user", "like-nick", "likes-name")]
    return {"id": owner + ":" + key, "uin": owner, "name": attr("data-nickname", "data-name") or metadata.get("remark") or metadata.get("nickname") or author or owner, "time": _stamp(attr("data-abstime") or metadata.get("abstime") or metadata.get("feedstime")), "text": text, "media": media, "comments": {"count": comment_count, "items": comments}, "likes": {"count": like_count, "items": liked}}


def _html_posts(markup):
    tree = _Tree(markup)
    def cards(node):
        if node.has("f-single"):
            yield node
        else:
            for child in node.children:
                if isinstance(child, _Node):
                    yield from cards(child)
    return [post for node in cards(tree.root) if (post := _card_post(node))]


def _mood_text(item):
    conlist_text = ""
    parts = item.get("conlist")
    if isinstance(parts, list) and parts:
        text = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            content = part.get("con", part.get("content", ""))
            if part.get("type") in (2, "2") and str(part.get("uin") or "") not in ("", "0"):
                text.append("@" + str(part.get("nick") or part.get("name") or part["uin"]))
            else:
                text.append(str(content or ""))
        conlist_text = "".join(text).strip()
    raw_text = str(item.get("content") or item.get("con") or "").strip()
    if len(raw_text) > len(conlist_text):
        return raw_text
    return conlist_text or raw_text


def _mood_media(item):
    urls = []
    def add(value):
        if not isinstance(value, str) or not value.strip():
            return False
        try:
            url = _media_url(value)
        except (ProviderError, ValueError):
            return False
        if url not in urls:
            urls.append(url)
        return True
    for category in ("pic", "video", "voice"):
        records = item.get(category) or []
        if not isinstance(records, list):
            continue
        for media in records:
            if not isinstance(media, dict):
                continue
            if category == "pic":
                video = media.get("video_info")
                if isinstance(video, dict):
                    for key in ("play_url", "video_url", "url3", "url2", "url1", "url"):
                        if add(video.get(key)):
                            break
                keys = ("origin_url", "raw", "o_url", "url3", "url2", "url1", "url", "custom_url")
            else:
                keys = ("play_url", "video_url", "url3", "url2", "url1", "url", "voiceUrl", "voice_url")
            for key in keys:
                if add(media.get(key)):
                    break
    return urls


def _mood_comments(records, depth=0):
    if not isinstance(records, list) or depth > 5:
        return []
    comments = []
    for item in records:
        if not isinstance(item, dict):
            continue
        comments.append({"id": str(item.get("tid") or item.get("commentid") or item.get("id") or ""),
                         "uin": str(item.get("uin") or item.get("fuin") or ""),
                         "name": str(item.get("name") or item.get("nick") or item.get("uinname") or ""),
                         "time": _stamp(item.get("create_time") or item.get("created_time") or item.get("createTime")),
                         "text": _mood_text(item), "media": _mood_media(item),
                         "replies": _mood_comments(item.get("list_3") or item.get("list_2"), depth+1)})
    return comments


def _mood_post(item, owner, nickname):
    tid = item.get("tid")
    if not isinstance(tid, (str, int)) or isinstance(tid, bool) or not str(tid).strip():
        raise ProviderError("说说缺少有效 ID，已停止本页处理")
    text = _mood_text(item)
    media = _mood_media(item)
    original = item.get("rt_con")
    if isinstance(original, dict):
        original_text = _mood_text(original)
        if original_text or item.get("rt_tid"):
            name = str(item.get("rt_uinname") or item.get("rt_uin") or "原作者")
            text += ("\n\n" if text else "") + "转发自 " + name + "\n" + (original_text or "原说说已删除或不可见")
    if isinstance(item.get("rt_pic"), list):
        media = list(dict.fromkeys(media + _mood_media({"pic": item["rt_pic"]})))
    comments = _mood_comments(item.get("commentlist"))
    liked = item.get("likemans", item.get("like_uin_info"))
    likes = [{"uin": str(like.get("uin") or like.get("fuin") or ""),
              "name": str(like.get("name") or like.get("nick") or "")}
             for like in liked if isinstance(like, dict)] if isinstance(liked, list) else []
    name = item.get("name") if str(item.get("uin") or owner) == owner else ""
    post = {"id": owner + ":" + str(tid).strip(), "uin": owner, "name": str(name or nickname or owner),
            "time": _stamp(item.get("created_time") or item.get("createdTime") or item.get("createTime")),
            "text": text, "media": media,
            "comments": {"count": _count(item.get("cmtnum")), "items": comments},
            "likes": {"count": _count(item.get("likecount", item.get("likenum", item.get("like")))), "items": likes},
            "pinned": any(item.get(key) in (True, 1, "1") for key in ("is_top", "istop", "isTop", "top")),
            "text_truncated": item.get("has_more_con") in (True, 1, "1")}
    return post


class TracelessAdapter(HTTPAdapter):
    """Requests adapter that enforces the allowlist before any socket write."""
    def __init__(self, client):
        super().__init__(pool_connections=16, pool_maxsize=32)
        self._client = client

    def send(self, request, **kwargs):
        assert_traceless(request.url, own_uin=self._client._own_uin())
        return super().send(request, **kwargs)


class Client:
    def __init__(self, session=None):
        self.session = session or requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        adapter = TracelessAdapter(self)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.uin = ""
        self.qzonetoken = ""
        self._cursor = {0: ("0", "")}

    @property
    def gtk(self):
        return _token(self._cookie("p_skey"))

    def _cookie(self, key: str) -> str:
        lock = getattr(self.session.cookies, "_cookies_lock", None)
        with (lock if lock is not None else nullcontext()):
            candidates = [c.value for c in self.session.cookies if c.name == key]
        return candidates[-1] if candidates else ""

    def _own_uin(self) -> str:
        if self.uin and str(self.uin).isdigit():
            return str(self.uin)
        for key in ("p_uin", "uin"):
            digits = self._cookie(key).lstrip("o0")
            if digits.isdigit():
                return digits
        return ""

    def _get(self, url, **kwargs):
        assert_traceless(url, own_uin=self._own_uin())
        try:
            response = self.session.get(url, timeout=(5, 12), allow_redirects=False, **kwargs)
        except requests.RequestException:
            raise ProviderError("网络请求失败，请检查连接或稍后重试") from None
        return response

    _LEGACY_JS_ENDPOINTS = frozenset({
        "base.qzone.qq.com/cgi-bin/right/get_entryright.cgi",
        "base.qzone.qq.com/cgi-bin/buddy/cgi_get_black",
    })
    _PSKEY_ONLY_ENDPOINTS = frozenset({
        "base.qzone.qq.com/cgi-bin/right/get_entryright.cgi",
        "base.qzone.qq.com/cgi-bin/buddy/cgi_get_black",
        "taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6",
        "m.qzone.qq.com/cgi-bin/new/get_msgb",
    })

    def _raw(self, endpoint, params) -> str:
        p_skey = self._cookie("p_skey")
        if not self.uin or not p_skey:
            raise SessionExpired("请先扫码登录")
        params = dict(params, g_tk=_token(p_skey))
        referer = (
            f"https://user.qzone.qq.com/{self.uin}"
            if endpoint in self._LEGACY_JS_ENDPOINTS
            else f"https://user.qzone.qq.com/{self.uin}/infocenter"
        )
        headers = {"Referer": referer}
        if endpoint in self._PSKEY_ONLY_ENDPOINTS and not any(c in p_skey for c in "\r\n;"):
            # QZone CGI endpoints return HTTP 500/403 when a global skey is sent
            # alongside the qzone domain p_skey.
            headers["Cookie"] = f"uin=o{self.uin}; p_uin=o{self.uin}; p_skey={p_skey}"
        response = self._get(BASE + endpoint, params=params, headers=headers)
        try:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("Location", "")
                if "login" in location:
                    raise SessionExpired("登录已失效，请重新扫码")
                raise ProviderError("接口发生重定向，请稍后重试")
            if response.status_code in (401,):
                raise SessionExpired("登录已失效，请重新扫码")
            if response.status_code == 501 and b"waf" in response.content.lower():
                raise WafBlocked()
            if response.status_code != 200:
                raise ProviderError(f"接口请求未成功（HTTP {response.status_code}）")
            if len(response.content) > 12 * 1024 * 1024:
                raise ProviderError("接口响应过大，已停止处理")
            response.encoding = "utf-8" if b"charset=gb" not in response.content[:500].lower() else "gb18030"
            return response.text
        finally:
            response.close()

    def _query(self, endpoint, params) -> dict:
        raw = self._raw(endpoint, params)
        result = _parse_qzone_js(raw) if endpoint in self._LEGACY_JS_ENDPOINTS else _json(raw)
        _api_status(result)
        return result

    def login(self, show_qr, stop: threading.Event) -> str:
        jump = "https://qzs.qq.com/qzone/v5/loginsucc.html?para=izone"
        self.uin = ""
        self.session.cookies.clear()
        for refresh in range(5):
            if stop.is_set():
                raise Cancelled("登录已取消")
            response = self._get("https://xui.ptlogin2.qq.com/cgi-bin/xlogin", params={"appid": "549000912", "daid": "5", "s_url": jump, "style": "22", "pt_no_auth": "0"})
            response.close()
            response = self._get("https://ssl.ptlogin2.qq.com/ptqrshow", params={"appid": "549000912", "e": "2", "l": "M", "s": "3", "d": "72", "v": "4", "t": str(time.time()), "daid": "5"})
            try:
                if response.status_code != 200 or len(response.content) > 1024 * 1024:
                    raise ProviderError("二维码获取失败，请重试")
                qr = response.content
                Image.open(io.BytesIO(qr)).verify()
            except (OSError, ValueError):
                raise ProviderError("二维码图片无效，请重试") from None
            finally:
                response.close()
            qrsig = self._cookie("qrsig")
            if not qrsig:
                raise ProviderError("二维码登录会话创建失败")
            show_qr(qr)
            for attempt in range(90):
                if stop.wait(2):
                    raise Cancelled("登录已取消")
                response = self._get("https://ssl.ptlogin2.qq.com/ptqrlogin", params={"u1": jump, "ptqrtoken": _token(qrsig, 0), "ptredirect": "0", "h": "1", "t": "1", "g": "1", "from_ui": "1", "ptlang": "2052", "action": f"0-0-{int(time.time()*1000)}", "js_ver": "21010623", "js_type": "1", "login_sig": self._cookie("pt_login_sig"), "pt_uistyle": "40", "aid": "549000912", "daid": "5", "has_onekey": "1"})
                try:
                    fields = re.findall(r"'((?:\\.|[^'\\])*)'", response.text)
                    if response.status_code != 200 or len(fields) < 3:
                        raise ProviderError("扫码登录响应异常，请重试")
                finally:
                    response.close()
                status = fields[0]
                if status == "65":
                    break
                if status in ("66", "67"):
                    continue
                if status != "0":
                    raise ProviderError("扫码登录未成功，请重试")
                target = _decode_js(fields[2])
                for _ in range(5):
                    if stop.is_set():
                        raise Cancelled("登录已取消")
                    parsed = urlparse(target)
                    host = parsed.hostname or ""
                    if parsed.scheme != "https" or not (host == "qq.com" or host.endswith(".qq.com")) or parsed.username or parsed.password:
                        raise ProviderError("登录跳转地址无效")
                    response = self._get(target)
                    try:
                        next_url = response.headers.get("Location", "")
                        redirect = response.status_code in (301, 302, 303, 307, 308)
                    finally:
                        response.close()
                    if self._cookie("p_skey") or not redirect or not next_url:
                        break
                    target = urljoin(target, next_url)
                self.uin = (self._cookie("p_uin") or self._cookie("uin")).lstrip("o0")
                if not self.uin.isdigit() or not self._cookie("p_skey"):
                    self.uin = ""
                    raise ProviderError("登录凭据获取失败，请重新扫码")
                # 仅打开自己的个人中心以取得 qzonetoken，不打开好友主页。
                if stop.is_set():
                    raise Cancelled("登录已取消")
                response = self._get(f"https://user.qzone.qq.com/{self.uin}/infocenter")
                try:
                    token = re.search(r'g_qzonetoken\s*=\s*\(function\(\)\s*\{\s*try\s*\{\s*return\s*[\"\']([^\"\']+)', response.text)
                    self.qzonetoken = token.group(1) if token else ""
                finally:
                    response.close()
                self._cursor = {0: ("0", "")}
                return self.uin
        raise ProviderError("二维码多次过期，请重新发起登录")

    def local_login(self, stop: threading.Event, preferred_uin: str = "") -> str:
        """Authorize from an already logged-in PC QQNT via loopback quick login.

        The protocol follows NatoliumP/iss-qzone-bot's local QQNT flow. Local
        endpoints are dialed at 127.0.0.1 only; the resulting cookies then go
        through the same guarded Client session used by QR login.
        """
        from qzonewatch.core.local_auth import (
            LocalLoginUnavailable, LocalQQTransport, XLOGIN_PARAMS, XLOGIN_URL,
            exchange_clientkey, select_account,
        )
        def check_cancelled():
            if stop.is_set():
                raise Cancelled("本机 QQ 授权已取消")
        check_cancelled()
        self.uin = ""
        self.qzonetoken = ""
        self.session.cookies.clear()
        self._cursor = {0: ("0", "")}
        check_cancelled()
        response = self._get(XLOGIN_URL, params=XLOGIN_PARAMS)
        try:
            if response.status_code != 200 or len(response.content) > 1024 * 1024:
                raise LocalLoginUnavailable("本机 QQ 授权准备失败，请重试或使用扫码登录")
            token = self.session.cookies.get("pt_local_token") or response.cookies.get("pt_local_token")
            initial_cookies = {cookie.name: cookie.value for cookie in self.session.cookies if cookie.value}
        finally:
            response.close()
        if not token:
            raise LocalLoginUnavailable("本机 QQ 授权准备失败，请重试或使用扫码登录")
        check_cancelled()
        transport = LocalQQTransport()
        try:
            port, accounts = transport.discover(token)
            if stop.is_set():
                raise Cancelled("本机 QQ 授权已取消")
            account = select_account(accounts, preferred_uin)
            uin = account["uin"]
            clientkey, keyindex = transport.fetch_clientkey(port, token, uin)
        finally:
            transport.close()
        check_cancelled()
        exchange_clientkey(self, uin=uin, clientkey=clientkey, keyindex=keyindex,
                           token=token, initial_cookies=initial_cookies)
        check_cancelled()
        self.uin = uin
        self._cursor = {0: ("0", "")}
        response = self._get(f"https://user.qzone.qq.com/{uin}/infocenter")
        try:
            location = response.headers.get("Location", "").lower()
            if response.status_code in (401, 302, 303, 307, 308) and (response.status_code == 401 or "login" in location):
                raise LocalLoginUnavailable("本机 QQ 已登录，但本人空间授权验证失败，请重试或使用扫码登录")
            if response.status_code != 200 or len(response.content) > 12 * 1024 * 1024:
                raise ProviderError("本人空间暂时无法读取，请稍后重试")
            response.encoding = "utf-8"
            markup = response.text
            identity = re.search(r'\bg_iLoginUin\s*=\s*[\"\']?([0-9]+)', markup)
            if identity and identity.group(1).lstrip("0") != uin:
                raise SessionExpired("本机 QQ 授权账号不一致，请重试")
            match = re.search(r'g_qzonetoken\s*=\s*\(function\(\)\s*\{\s*try\s*\{\s*return\s*[\"\']([^\"\']+)', markup)
            if not match:
                match = re.search(r'g_qzonetoken\s*=\s*[\"\']([^\"\']+)[\"\']', markup)
            self.qzonetoken = match.group(1) if match else ""
        finally:
            response.close()
        check_cancelled()
        if not self.session.cookies.get("p_skey"):
            raise LocalLoginUnavailable("本机 QQ 授权未获得空间登录态，请重试或使用扫码登录")
        return uin

    def friends(self) -> dict[str, str]:
        # The relationship manager returns a ranked subset capped at 200 users.
        # The QQ friend roster includes every friend, plus the current account.
        result = self._query("r.qzone.qq.com/cgi-bin/tfriend/friend_show_qqfriends.cgi", {
            "uin": self.uin, "follow_flag": "1", "groupface_flag": "0",
            "fupdate": "1", "format": "jsonp", "callback": "shine_Callback",
        })
        if _api_status(result) != "开放":
            raise ProviderError("好友名单接口未返回有效结果")
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        items = data.get("items")
        if not isinstance(items, list):
            raise ProviderError("好友名单格式发生变化，请稍后重试")

        gp_map: dict[str, str] = {}
        gpnames = data.get("gpnames")
        if isinstance(gpnames, list):
            for entry in gpnames:
                if isinstance(entry, dict) and entry.get("gpid") is not None:
                    gp_map[str(entry["gpid"])] = str(entry.get("gpname") or "").strip()
        elif isinstance(gpnames, dict):
            for k, v in gpnames.items():
                gp_map[str(k)] = str(v or "").strip()

        names: dict[str, str] = {}
        groups: dict[str, str] = {}
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict) or not re.fullmatch(r"[0-9]{1,20}", str(item.get("uin", ""))):
                raise ProviderError("好友名单包含无效记录，未更新已有名单")
            uin = str(item["uin"])
            if uin in seen:
                raise ProviderError("好友名单包含重复记录，未更新已有名单")
            seen.add(uin)
            if uin == str(self.uin):
                continue
            names[uin] = str(item.get("remark") or item.get("name") or uin)
            group_name = str(item.get("gpname") or item.get("group_name") or "").strip()
            if not group_name and item.get("groupid") is not None:
                group_name = gp_map.get(str(item["groupid"]), "")
            groups[uin] = group_name
        self.friend_groups = groups
        return names

    def home(self, uin: str) -> str:
        if not str(uin).isdigit():
            raise ValueError("QQ 号必须为数字")
        if not self.uin or not self._cookie("p_skey"):
            raise SessionExpired("请先扫码登录")
        try:
            result = self._query("base.qzone.qq.com/cgi-bin/user/cgi_userinfo_get_all", {"uin": str(uin), "vuin": self.uin, "fupdate": "1", "rd": str(time.time()), "qzonetoken": self.qzonetoken})
            state = _api_status(result)
            if state == "拒绝" or state == "开放" and isinstance(result.get("data"), (dict, list)):
                return state
        except SessionExpired:
            raise
        except ProviderError:
            pass
        # 服务端未返回可靠结论时保留未知，不追加好友主页请求。
        return "未知"

    def probe(self, uin: str, stop: threading.Event | None = None, *, parallel: bool = False) -> dict[str, str]:
        if not str(uin).isdigit():
            raise ValueError("QQ 号必须为数字")

        def check_cancelled():
            if stop is not None and stop.is_set():
                raise Cancelled("权限检测已取消")

        check_cancelled()
        requests_to_make = {
            "说说": ("taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6", {"uin": uin, "ftype": "0", "sort": "0", "pos": "0", "num": "1", "replynum": "0", "code_version": "1", "format": "jsonp", "callback": "shine_Callback"}),
            "留言板": ("m.qzone.qq.com/cgi-bin/new/get_msgb", {"uin": self.uin, "hostUin": uin, "start": "0", "num": "1", "format": "jsonp", "inCharset": "utf-8", "outCharset": "utf-8", "hostword": "0", "iNotice": "0"}),
        }

        def query_module(name: str, endpoint: str, params: dict) -> str:
            check_cancelled()
            try:
                result = self._query(endpoint, params)
                check_cancelled()
                state = _api_status(result)
                if state == "开放":
                    data = result.get("data")
                    if name == "说说":
                        records = result.get("msglist")
                        owner = result.get("usrinfo") if isinstance(result.get("usrinfo"), dict) else {}
                        total = _count(owner.get("msgnum"))
                        if total is None:
                            total = _count(result.get("total"))
                        if isinstance(records, list) and records:
                            state = "开放"
                        elif (records == [] or records is None) and total == 0:
                            state = "空"
                        else:
                            state = "未知"
                    elif name == "留言板":
                        records = data.get("commentList") if isinstance(data, dict) else None
                        state = "开放" if isinstance(records, list) and records else "空" if records == [] else "未知"
                    elif not isinstance(data, (dict, list)):
                        state = "未知"
                return state
            except (SessionExpired, Cancelled):
                raise
            except (ProviderError, ValueError, TypeError, AttributeError):
                return "未知"

        if parallel:
            answer: dict[str, str] = {}
            with ThreadPoolExecutor(max_workers=3, thread_name_prefix="qzone-probe-mod") as pool:
                futures = {"主页": pool.submit(self.home, uin)}
                for name, (endpoint, params) in requests_to_make.items():
                    futures[name] = pool.submit(query_module, name, endpoint, params)
                for name, fut in futures.items():
                    answer[name] = fut.result()
            check_cancelled()
            return answer

        answer = {"主页": self.home(uin)}
        check_cancelled()
        for name, (endpoint, params) in requests_to_make.items():
            answer[name] = query_module(name, endpoint, params)
        return answer

    def mood_page(self, uin: str, pos: int, num: int = 20) -> tuple[list[dict], bool]:
        """Read one newest-first page. Advance pos by requested num, including hidden slots.

        Only the existing mood-list endpoint is used. A server-declared inaccessible
        tail raises PermissionError so a partial archive cannot be marked complete.
        """
        if not isinstance(uin, str) or not re.fullmatch(r"[1-9][0-9]{4,11}", uin):
            raise ValueError("QQ 号必须为 5 到 12 位数字")
        if type(pos) is not int or pos < 0 or type(num) is not int or not 1 <= num <= 100:
            raise ValueError("说说分页位置或数量无效")
        result = self._query("taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6", {
            "uin": uin,
            "ftype": "0",
            "sort": "0",
            "pos": str(pos),
            "num": str(num),
            "replynum": "20",
            "code_version": "1",
            "format": "json",
        })
        state = _api_status(result)
        if state == "拒绝":
            raise PermissionError("当前账号没有权限查看该好友说说")
        if state != "开放":
            code = result.get("code")
            suffix = f"（code={code}）" if isinstance(code, int) and code != 0 else ""
            raise ProviderError(f"说说接口未返回可用数据{suffix}，请稍后重试")
        if "msglist" not in result:
            raise ProviderError("说说列表格式发生变化，未当作抓取完成")
        owner = result.get("usrinfo")
        if not isinstance(owner, dict):
            owner = {}
        total = _count(owner.get("msgnum"))
        if total is None:
            total = _count(result.get("total"))
        if total is not None:
            totals = getattr(self, "last_mood_total", None)
            if not isinstance(totals, dict):
                totals = {}
                self.last_mood_total = totals
            totals[uin] = total
        records = result["msglist"]
        if records is None or records == []:
            if total is not None and total > pos:
                raise PermissionError("较早的说说被封存或不可见，已保留抓到的内容")
            if records is None and total is None:
                raise ProviderError("说说列表为空但缺少结束依据，未当作抓取完成")
            return [], False
        if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
            raise ProviderError("说说列表格式发生变化，未当作抓取完成")
        posts = [_mood_post(item, uin, owner.get("name")) for item in records]
        posts.sort(key=lambda item: item["time"], reverse=True)
        more = pos + num < total if total is not None else len(records) >= num
        return posts, more

    def feed(self, page: int) -> list[dict]:
        if not isinstance(page, int) or page < 0 or page > 1000:
            raise ValueError("页码必须在 0 到 1000 之间")
        begin, external = self._cursor.get(page, ("0", ""))
        raw = self._raw("ic2.qzone.qq.com/cgi-bin/feeds/feeds3_html_more", {"uin": self.uin, "scope": "0", "view": "1", "filter": "all", "flag": "1", "applist": "all", "pagenum": str(page+1), "count": "10", "format": "json", "useutf8": "1", "outputhtmlfeed": "1", "begintime": begin, "externparam": external, "refresh": "0"})
        try:
            result = _json(raw)
        except ProviderError:
            result = None
        if result is not None:
            state = _api_status(result)
            if state != "开放":
                raise ProviderError("动态接口未返回可用数据")
        else:
            status = _field(raw, "code") or _field(raw, "ret")
            if not status:
                raise ProviderError("动态格式无法识别，未当作空动态处理")
            state = _api_status({"code": status, "message": _field(raw, "message") or _field(raw, "msg")})
            if state != "开放":
                raise ProviderError("动态接口未返回可用数据")
        self._cursor[page+1] = (_field(raw, "lastFeedTime") or begin, _field(raw, "externparam") or "")
        # 信息流存在 JSON 字符串 HTML、完整 HTML 卡片以及 JS 对象三种形状。
        html_payloads = []
        structured = []
        def collect(value):
            if isinstance(value, dict):
                if (value.get("key") or value.get("tid")) and (value.get("uin") or value.get("opuin")):
                    structured.append(value)
                else:
                    for item in value.values():
                        collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, str) and "f-single" in value:
                html_payloads.append(value)
        if result is not None:
            collect(result)
        direct_html = _field(raw, "html")
        if direct_html:
            html_payloads.append(direct_html)
        output = []
        for payload in html_payloads:
            output.extend(_html_posts(payload))
        for item in structured:
            tree = _Tree(str(item.get("html") or ""))
            post = _card_post(tree.root, item)
            if post:
                output.append(post)
        if output:
            return list({p["id"]: p for p in output}.values())
        chunks = re.split(r"\{\s*[\"']?ver[\"']?\s*:", raw)[1:]
        if not chunks:
            if re.search(r"(?:hasMoreFeeds|hasmore)\s*[\"']?\s*:\s*(?:false|0)", raw, re.I) or re.search(r"[\"']?(?:items|feeds|data)[\"']?\s*:\s*\[\s*\]", raw):
                return []
            raise ProviderError("动态条目格式无法识别，未当作空动态处理")
        for chunk in chunks:
            identifier = _field(chunk, "key")
            owner = _field(chunk, "uin") or _field(chunk, "opuin")
            if not identifier or not owner.isdigit():
                continue
            metadata = {k: _field(chunk, k) for k in ("key", "uin", "opuin", "remark", "nickname", "abstime", "feedstime", "cmtnum", "likecount", "content")}
            tree = _Tree(_field(chunk, "html"))
            post = _card_post(tree.root, metadata)
            if post:
                output.append(post)
        if not output:
            raise ProviderError("动态返回条目无法解析，未当作空动态处理")
        return output

    def download(self, url: str, path: Path):
        """无 Cookie 下载媒体，逐跳验证域名，失败不会覆盖已有文件。"""
        target = _media_url(url)
        assert_traceless(target, own_uin=self._own_uin(), media=True)
        destination = Path(path)
        temporary = destination.with_name(destination.name + ".part")
        try:
            for redirect in range(6):
                try:
                    response = requests.get(target, timeout=(8, 30), allow_redirects=False, stream=True, headers={"User-Agent": self.session.headers["User-Agent"], "Referer": "https://user.qzone.qq.com/"})
                except requests.RequestException:
                    raise ProviderError("媒体下载失败，请稍后重试") from None
                try:
                    if response.status_code in (301, 302, 303, 307, 308):
                        target = _media_url(urljoin(target, response.headers.get("Location", "")))
                        assert_traceless(target, own_uin=self._own_uin(), media=True)
                        continue
                    if response.status_code != 200:
                        raise ProviderError(f"媒体下载未成功（HTTP {response.status_code}）")
                    size = int(response.headers.get("Content-Length", "0"))
                    if size > MAX_MEDIA:
                        raise ProviderError("媒体超过 128 MB，已跳过")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    total = 0
                    with temporary.open("wb") as output:
                        for chunk in response.iter_content(65536):
                            total += len(chunk)
                            if total > MAX_MEDIA:
                                raise ProviderError("媒体超过 128 MB，已停止下载")
                            output.write(chunk)
                    if not total:
                        raise ProviderError("媒体文件为空")
                    temporary.replace(destination)
                    return
                finally:
                    response.close()
            raise ProviderError("媒体重定向次数过多")
        except requests.RequestException:
            raise ProviderError("媒体下载中断，请稍后重试") from None
        finally:
            temporary.unlink(missing_ok=True)

    def close(self):
        self.session.cookies.clear()
        self.uin = ""
        self.qzonetoken = ""
        self.session.close()
