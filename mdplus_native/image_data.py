"""RFC 2397 image data URLs, shared by display and native storage preparation."""

from __future__ import annotations

import base64
import json
import re
from urllib.parse import unquote_to_bytes

from .paths import APPLICATION_CONFIG

MAX_IMAGE_BYTES = json.loads(APPLICATION_CONFIG.read_text(encoding="utf-8"))["limits"]["imageFileBytes"]
_EXTENSIONS = {
    "image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg",
    "image/gif": "gif", "image/webp": "webp", "image/svg+xml": "svg",
    "image/bmp": "bmp",
}


def decode_data_image(url: str, *, limit=MAX_IMAGE_BYTES) -> tuple[str, str, str]:
    # Gate escaped input before allocating its unescaped byte representation.
    if not isinstance(url, str) or len(url) > limit * 3 + 1024:
        raise ValueError("图片数据超过文件容量限制")
    header, separator, payload = url.partition(",")
    if not separator or not header.lower().startswith("data:") or len(header) > 1024:
        raise ValueError("无效图片数据地址")
    parameters = header[5:].split(";")
    mime = parameters.pop(0).lower()
    if mime not in _EXTENSIONS:
        raise ValueError("不支持的图片数据类型")
    encoded = bool(parameters and parameters[-1].lower() == "base64")
    if encoded:
        parameters.pop()
    if any("=" not in parameter or not parameter.split("=", 1)[0] for parameter in parameters):
        raise ValueError("无效图片数据参数")
    if re.search(r"%(?![0-9a-fA-F]{2})", payload):
        raise ValueError("图片数据含无效百分号编码")
    raw = unquote_to_bytes(payload)
    if encoded:
        raw = re.sub(rb"\s+", b"", raw)
        if len(raw) > (limit + 2) // 3 * 4:
            raise ValueError("图片数据超过文件容量限制")
        try:
            data = base64.b64decode(raw, validate=True)
        except ValueError as error:
            raise ValueError("图片 Base64 数据无效") from error
    else:
        data = raw
    if not data or len(data) > limit:
        raise ValueError("图片数据为空或超过文件容量限制")
    return mime, base64.b64encode(data).decode("ascii"), "image." + _EXTENSIONS[mime]
