"""Bounded HTTP image previews; callers retain the original Markdown URL.

Run ``resource`` in a document worker. The returned raster is a snapshot for
display/export, never a replacement for the source URL or a saved local asset.
"""

from __future__ import annotations

import base64
from collections import OrderedDict
from concurrent.futures import CancelledError
from http.client import HTTPException
import json
import math
import re
import socket
import ssl
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener
from xml.etree import ElementTree as ET

from PySide6.QtCore import QBuffer, QByteArray, QIODevice
from PySide6.QtGui import QImageReader

from .paths import APPLICATION_CONFIG

_limits = json.loads(APPLICATION_CONFIG.read_text(encoding="utf-8"))["limits"]
MAX_DOWNLOAD_BYTES = _limits["imageFileBytes"]
MAX_DECODED_BYTES = _limits["imageMemoryBytes"]
MAX_CACHE_BYTES = 16 * 1024 * 1024
MAX_CACHE_ENTRIES = 4
MAX_SVG_BYTES = 4 * 1024 * 1024
_CSS_URL = re.compile(r"url\s*\(\s*(['\"]?)(.*?)\1\s*\)", re.I | re.S)


class RemoteImageError(ValueError):
    """A failed preview must not prevent opening or saving document text."""


def normalize_url(value: str) -> str:
    if not isinstance(value, str) or not value or any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise RemoteImageError("远程图片地址无效")
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname or parts.username is not None or parts.password is not None:
            raise ValueError("unsupported URL")
        # Accessing port validates its syntax/range. IPv6 brackets are retained.
        port = parts.port
        hostname = parts.hostname.encode("idna").decode("ascii").lower()
        if "\\" in parts.netloc or "%" in hostname:
            raise ValueError("ambiguous host")
        host = f"[{hostname}]" if ":" in hostname else hostname
        if port is not None:
            host += f":{port}"
        return urlunsplit((
            parts.scheme.lower(), host,
            quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~"),
            quote(parts.query, safe="!$&'()*+,-./:;=?@_%~"),
            "",
        ))
    except (ValueError, UnicodeError) as error:
        raise RemoteImageError("远程图片仅支持有效的 HTTP 或 HTTPS 地址") from error


class _SafeRedirect(HTTPRedirectHandler):
    max_repeats = 3
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        clock = getattr(req, "_mdplus_clock", None)
        deadline = getattr(req, "_mdplus_deadline", None)
        cancelled = getattr(req, "_mdplus_cancelled", None)
        if cancelled is not None and cancelled.is_set():
            raise CancelledError()
        if clock is not None and deadline is not None and clock() >= deadline:
            raise TimeoutError()
        next_req = super().redirect_request(req, fp, code, msg, headers, normalize_url(newurl))
        if next_req is not None:
            next_req._mdplus_clock = clock
            next_req._mdplus_deadline = deadline
            next_req._mdplus_cancelled = cancelled
        return next_req


def _css_references(value: str):
    # Reject escape/comment tricks before inspecting the CSS URL tokens.
    if "\\" in value or "/*" in value or "@" in value:
        raise RemoteImageError("远程 SVG 包含不支持的样式引用")
    for match in _CSS_URL.finditer(value):
        if not match[2].strip().startswith("#"):
            raise RemoteImageError("远程 SVG 不可读取其他网络或本地资源")


def _safe_svg(data: bytes, max_download: int, max_decoded: int) -> tuple[bytes, int]:
    if len(data) > min(MAX_SVG_BYTES, max_download):
        raise RemoteImageError("远程 SVG 超过预览容量限制")
    # Null removal catches UTF-16/32 declarations without interpreting entities.
    declarations = data.replace(b"\0", b"").lower()
    if b"<!doctype" in declarations or b"<!entity" in declarations:
        raise RemoteImageError("远程 SVG 不支持文档类型或实体声明")
    try:
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError) as error:
        raise RemoteImageError("远程 SVG 格式无效") from error
    if root.tag.rsplit("}", 1)[-1].lower() != "svg":
        raise RemoteImageError("远程 SVG 格式无效")
    embedded_size = 0
    for element in root.iter():
        name = element.tag.rsplit("}", 1)[-1].lower()
        if name in ("script", "foreignobject", "iframe", "animate", "animatemotion", "animatetransform", "set"):
            raise RemoteImageError("远程 SVG 包含不支持的活动内容")
        if name == "style":
            _css_references(element.text or "")
        for attribute, value in list(element.attrib.items()):
            local = attribute.rsplit("}", 1)[-1].lower()
            if local.startswith("on") or local == "base":
                raise RemoteImageError("远程 SVG 包含不支持的活动属性")
            if local in ("href", "src"):
                if value.startswith("#"):
                    continue
                embedded = re.fullmatch(r"data:image/(?:png|jpeg|gif|webp);base64,([A-Za-z0-9+/=\s]+)", value, re.I)
                if name not in ("image", "feimage") or embedded is None:
                    raise RemoteImageError("远程 SVG 不可读取其他网络或本地资源")
                try:
                    nested = base64.b64decode(re.sub(r"\s+", "", embedded[1]), validate=True)
                except ValueError as error:
                    raise RemoteImageError("远程 SVG 的内嵌图片无效") from error
                png, decoded_size = _raster(nested, max_download, max_decoded, allow_svg=False)
                embedded_size += decoded_size
                if embedded_size > max_decoded:
                    raise RemoteImageError("远程 SVG 内嵌图片超过解码容量限制")
                element.set(attribute, "data:image/png;base64," + base64.b64encode(png).decode("ascii"))
            elif "url" in value.lower() or local in (
                "style", "fill", "stroke", "filter", "mask", "clip-path",
                "cursor", "marker-start", "marker-mid", "marker-end",
            ):
                _css_references(value)
    return ET.tostring(root, encoding="utf-8"), embedded_size


def _raster(data: bytes, max_download: int, max_decoded: int, *, allow_svg=True) -> tuple[bytes, int]:
    if not data or len(data) > max_download:
        raise RemoteImageError("远程图片为空或超过文件容量限制")
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    reader.setDecideFormatFromContent(True)
    image_format = bytes(reader.format()).lower()
    embedded_size = 0
    if image_format in (b"svg", b"svgz"):
        if not allow_svg or image_format == b"svgz":
            raise RemoteImageError("不支持压缩或嵌套的远程 SVG")
        data, embedded_size = _safe_svg(data, max_download, max_decoded)
        buffer.close()
        buffer.setData(QByteArray(data))
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(buffer, b"svg")
    size = reader.size()
    if size.width() <= 0 or size.height() <= 0:
        raise RemoteImageError("远程文件不是可解码的图片")
    if size.width() * size.height() * 4 + embedded_size > max_decoded:
        raise RemoteImageError("远程图片超过解码容量限制")
    reader.setAutoTransform(True)
    image = reader.read()
    if image.isNull():
        raise RemoteImageError("远程图片解码失败")
    decoded_size = image.sizeInBytes()
    if decoded_size + embedded_size > max_decoded:
        raise RemoteImageError("远程图片超过解码容量限制")
    output = QBuffer()
    output.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(output, "PNG"):
        raise RemoteImageError("远程图片无法生成预览")
    png = bytes(output.data())
    if len(png) > max_download:
        raise RemoteImageError("远程图片预览超过文件容量限制")
    return png, decoded_size


class RemoteImages:
    def __init__(
        self, *, opener=None, timeout: float = 8.0, max_download: int = MAX_DOWNLOAD_BYTES,
        max_decoded: int = MAX_DECODED_BYTES, cache_bytes: int = MAX_CACHE_BYTES,
        cache_entries: int = MAX_CACHE_ENTRIES, clock=time.monotonic, failure_cooldown: float = 0.0,
    ):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        if min(max_download, max_decoded) <= 0 or min(cache_bytes, cache_entries) < 0:
            raise ValueError("image limits must be positive; cache limits must be nonnegative")
        self.opener = opener or build_opener(_SafeRedirect(), HTTPSHandler(context=ssl.create_default_context()))
        self.timeout, self.clock = timeout, clock
        self.max_download, self.max_decoded = max_download, max_decoded
        self.cache_bytes, self.cache_entries = cache_bytes, cache_entries
        self.failure_cooldown = max(0.0, float(failure_cooldown))
        self._cache: OrderedDict[str, str] = OrderedDict()
        self._failed: OrderedDict[str, tuple[float, str]] = OrderedDict()
        self._cache_size = 0
        self._lock = threading.Lock()

    def clear_failures(self) -> None:
        with self._lock:
            self._failed.clear()

    def _download(self, url: str, cancelled=None) -> bytes:
        deadline = self.clock() + self.timeout
        request = Request(url, headers={"User-Agent": "MDPlusNative/1", "Accept": "image/*", "Accept-Encoding": "identity"})
        request._mdplus_clock = self.clock
        request._mdplus_deadline = deadline
        request._mdplus_cancelled = cancelled
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                # The standard opener checks every hop; custom openers must also
                # leave us at an HTTP(S) URL before any bytes are consumed.
                normalize_url(response.geturl())
                status = getattr(response, "status", 200)
                if status is not None and not 200 <= status < 300:
                    raise RemoteImageError(f"远程图片请求失败（HTTP {status}）")
                encoding = response.headers.get("Content-Encoding", "identity").lower().strip()
                if encoding not in ("", "identity"):
                    raise RemoteImageError("远程图片使用了不支持的传输压缩")
                advertised = response.headers.get("Content-Length")
                if advertised is not None:
                    try:
                        length = int(advertised)
                    except (TypeError, ValueError) as error:
                        raise RemoteImageError("远程图片长度无效") from error
                    if length < 0 or length > self.max_download:
                        raise RemoteImageError("远程图片超过文件容量限制")
                raw_fp = getattr(response, "fp", None)
                raw_sock = getattr(getattr(raw_fp, "raw", None), "_sock", None)
                chunks, total = [], 0
                read = getattr(response, "read1", response.read)
                while True:
                    if cancelled is not None and cancelled.is_set():
                        if raw_sock is not None:
                            try:
                                raw_sock.close()
                            except OSError:
                                pass
                        raise CancelledError()
                    remaining = deadline - self.clock()
                    if remaining <= 0:
                        raise TimeoutError()
                    if raw_sock is not None:
                        try:
                            raw_sock.settimeout(max(0.05, remaining))
                        except OSError:
                            pass
                    chunk = read(min(64 * 1024, self.max_download - total + 1))
                    if self.clock() >= deadline:
                        raise TimeoutError()
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self.max_download:
                        raise RemoteImageError("远程图片超过文件容量限制")
                    chunks.append(chunk)
                return b"".join(chunks)
        except (RemoteImageError, CancelledError):
            raise
        except (TimeoutError, socket.timeout) as error:
            raise RemoteImageError("远程图片加载超时") from error
        except HTTPError as error:
            error.close()
            raise RemoteImageError(f"远程图片请求失败（HTTP {error.code}）") from error
        except URLError as error:
            message = "远程图片加载超时" if isinstance(error.reason, TimeoutError) else "远程图片连接失败"
            raise RemoteImageError(message) from error
        except (OSError, ValueError, HTTPException) as error:
            raise RemoteImageError("远程图片连接失败") from error

    def resource(self, url: str, *, cancelled=None) -> dict[str, str]:
        if cancelled is not None and cancelled.is_set():
            raise CancelledError()
        key = normalize_url(url)
        with self._lock:
            encoded = self._cache.get(key)
            if encoded is not None:
                self._cache.move_to_end(key)
                return {"mime": "image/png", "dataBase64": encoded}
            if self.failure_cooldown > 0:
                failed = self._failed.get(key)
                if failed is not None:
                    if failed[0] > self.clock():
                        raise RemoteImageError(failed[1])
                    self._failed.pop(key, None)
        try:
            data = self._download(key, cancelled)
            if cancelled is not None and cancelled.is_set():
                raise CancelledError()
            png, _ = _raster(data, self.max_download, self.max_decoded)
        except RemoteImageError as error:
            if self.failure_cooldown > 0:
                with self._lock:
                    self._failed[key] = (self.clock() + self.failure_cooldown, str(error))
                    self._failed.move_to_end(key)
                    while len(self._failed) > 64:
                        self._failed.popitem(last=False)
            raise
        encoded = base64.b64encode(png).decode("ascii")
        with self._lock:
            self._failed.pop(key, None)
            if self.cache_entries and len(encoded) <= self.cache_bytes:
                previous = self._cache.pop(key, None)
                self._cache_size -= len(previous) if previous is not None else 0
                self._cache[key] = encoded
                self._cache_size += len(encoded)
                while len(self._cache) > self.cache_entries or self._cache_size > self.cache_bytes:
                    _, evicted = self._cache.popitem(last=False)
                    self._cache_size -= len(evicted)
        return {"mime": "image/png", "dataBase64": encoded}


_shared: RemoteImages | None = None
_shared_lock = threading.Lock()


def resource(url: str, *, cancelled=None) -> dict[str, str]:
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = RemoteImages(failure_cooldown=15.0)
        images = _shared
    return images.resource(url, cancelled=cancelled)
