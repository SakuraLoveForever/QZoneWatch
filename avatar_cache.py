"""Explicitly requested public avatar caching, without login cookies."""
from __future__ import annotations
import io
from pathlib import Path
import re
import threading
import warnings
import requests
from PIL import Image, ImageOps

MAX_BYTES = 4 * 1024 * 1024
MAX_PIXELS = 4_000_000

def cache_avatar(uin: str, account_dir: Path, stop: threading.Event) -> bool:
    if not isinstance(uin, str) or not re.fullmatch(r'[1-9][0-9]{4,11}', uin):
        raise ValueError('QQ 号无效')
    if stop.is_set():
        return False
    base = Path(account_dir).resolve()
    folder = base / 'avatars'
    folder.mkdir(parents=True, exist_ok=True)
    if not folder.resolve().is_relative_to(base):
        raise ValueError('头像目录超出账号目录')
    target = folder / (uin + '.png')
    if not target.resolve().is_relative_to(base):
        raise ValueError('头像文件超出账号目录')
    # The public host receives only the requested QQ number, never account cookies.
    with requests.get('https://q1.qlogo.cn/g', params={'b': 'qq', 'nk': uin, 's': '100'},
                      headers={'User-Agent': 'QZoneWatch/1'}, timeout=(8, 15),
                      allow_redirects=False, stream=True) as reply:
        if reply.status_code != 200:
            raise OSError('头像服务未返回可用图片')
        raw = bytearray()
        for block in reply.iter_content(65536):
            if stop.is_set():
                return False
            raw.extend(block)
            if len(raw) > MAX_BYTES:
                raise OSError('头像文件过大')
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(raw)) as image:
            if image.format not in {'PNG', 'JPEG', 'WEBP', 'GIF'} or image.width * image.height > MAX_PIXELS:
                raise OSError('头像格式或尺寸不支持')
            image = ImageOps.exif_transpose(image).convert('RGB')
            image.thumbnail((256, 256))
            if stop.is_set():
                return False
            temporary = target.with_suffix('.png.part')
            if not temporary.resolve().is_relative_to(base):
                raise ValueError('头像临时文件超出账号目录')
            try:
                image.save(temporary, 'PNG')
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
    return True
