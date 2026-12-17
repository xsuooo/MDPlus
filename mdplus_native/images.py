"""Document image ownership using the existing parser and native asset receipts.

No document-controlled path is read by Python. The Rust boundary validates local
images, keeps stash identities and decides which newly allocated files may be
discarded. Historical references stay reachable until the owning tab closes.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import threading
from urllib.parse import unquote


from .image_data import decode_data_image
from .paths import SOURCE_TOOLS_PATH, node_executable, path_key
_url_cache: OrderedDict[str, list[str]] = OrderedDict()
_parse_lock = threading.Lock()
_AMBIGUOUS_IMAGE_SYNTAX_RE = re.compile(
    r"[`~$\\<>&]|^(?: {4}|\t| {0,3}\[[^\]]+\]:| {0,3}(?:[-+*]|\d{1,9}[.)]) {5})|\]\([^)\r\n]*!\[|(?:https?://|www\.)\S*!\[",
    re.I | re.M,
)
_SIMPLE_IMAGE_RE = re.compile(r"!\[[^\[\]\r\n|]*\]\(([A-Za-z0-9._/\-+:]+)\)")


def _fast_simple_image_urls(markdown: str) -> list[str] | None:
    """Exact URL extraction when no Markdown construct can mask or alter ![alt](url)."""
    if len(markdown) > 4 * 1024 * 1024 or _AMBIGUOUS_IMAGE_SYNTAX_RE.search(markdown):
        return None
    urls: list[str] = []
    pos = markdown.find("![")
    while pos != -1:
        match = _SIMPLE_IMAGE_RE.match(markdown, pos)
        if match is None:
            return None
        urls.append(match.group(1))
        pos = markdown.find("![", match.end())
    return urls


def source_tools(markdown: str, replacements: dict[str, str] | None = None, positions=None) -> dict:
    if "![" not in markdown:
        return {"urls": [], "markdown": markdown, "edits": [], "positions": list(positions or [])}
    if not replacements and not positions:
        with _parse_lock:
            cached = _url_cache.get(markdown)
            if cached is not None:
                _url_cache.move_to_end(markdown)
                return {"urls": list(cached), "markdown": markdown, "edits": [], "positions": []}
        fast_urls = _fast_simple_image_urls(markdown)
        if fast_urls is not None:
            with _parse_lock:
                _url_cache[markdown] = fast_urls
                _url_cache.move_to_end(markdown)
                while len(_url_cache) > 4 or sum(map(len, _url_cache)) > 4 * 1024 * 1024:
                    _url_cache.popitem(last=False)
            return {"urls": list(fast_urls), "markdown": markdown, "edits": [], "positions": []}
    script = SOURCE_TOOLS_PATH
    node = node_executable()
    if not node or not script.is_file():
        raise RuntimeError("图片语法工具尚未准备，请运行 setup.ps1。")
    payload = {
        "markdown": markdown,
        "references": [
            {"placeholder": before, "relativePath": after}
            for before, after in (replacements or {}).items()
        ],
        "positions": list(positions or []),
    }
    result = subprocess.run(
        [node, str(script)], input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", errors="replace") or "图片语法分析失败")
    parsed = json.loads(result.stdout)
    if len(markdown) <= 4 * 1024 * 1024:
        with _parse_lock:
            _url_cache[markdown] = parsed["urls"]
            _url_cache.move_to_end(markdown)
            while len(_url_cache) > 4 or sum(map(len, _url_cache)) > 4 * 1024 * 1024:
                _url_cache.popitem(last=False)
    return parsed


def image_urls(markdown: str) -> list[str]:
    return list(dict.fromkeys(source_tools(markdown)["urls"]))


def relative_image(url: str) -> bool:
    return re.match(r"^(?:mdplus-image:|https?:|data:|file:|[a-z]:[\\/]|/|//)", url, re.I) is None


@dataclass
class ImageAsset:
    key: str | None
    mime: str
    filename: str
    digest: str
    token: str
    file: dict | None = None


@dataclass
class ImageMigration:
    markdown: str
    replacements: dict[str, str] = field(default_factory=dict)
    allocations: list[str] = field(default_factory=list)
    images: dict[str, ImageAsset] = field(default_factory=dict)
    edits: list[dict] = field(default_factory=list)


class ImageLibrary:
    def __init__(self, backend, identity: str):
        self.backend = backend
        self.identity = identity
        self.aliases: dict[tuple[str, str], ImageAsset] = {}
        self.by_digest: dict[str, ImageAsset] = {}
        self._source_tokens: dict[tuple[str, str], str] = {}
        self._token_sources: dict[str, tuple[str, str | None]] = {}
        self._disk_urls: dict[str, str] = {}
        self.url_revision = 0
        self._lock = threading.RLock()

    def _alias(self, url: str, document_path: str | None) -> tuple[str, str]:
        if document_path and relative_image(url):
            # Markdown-it escapes CJK and spaces in destinations. Match the same
            # decoded local path used by read_image_file; retain each source
            # spelling in its block metadata for exact serialization.
            return path_key(Path(document_path).parent), unquote(url)
        return "", url

    def resolve_token(self, url: str, document_path: str | None) -> str:
        """Allocate image identity without I/O, including not-yet-loaded images."""
        if url.startswith("mdplus-image:"):
            return url
        alias = self._alias(url, document_path)
        with self._lock:
            token = self._source_tokens.get(alias)
            if token is None:
                fingerprint = hashlib.sha256((self.identity + "\0" + "\0".join(alias)).encode("utf-8")).hexdigest()
                token = "mdplus-image:" + fingerprint[:32]
                self._source_tokens[alias] = token
                self._token_sources[token] = (url, document_path)
            asset = self.aliases.get(alias)
            if asset:
                self.aliases[("", token)] = asset
            return token

    def disk_url(self, token: str, original_url=None) -> str:
        """Serialization only: adopting a save never rewrites live Qt history."""
        with self._lock:
            original = original_url or self._token_sources.get(token, (token, None))[0]
            saved = self._disk_urls.get(token)
        if saved is None or saved == original:
            return original
        if relative_image(original) and relative_image(saved) and unquote(original) == unquote(saved):
            return original
        return saved

    def bytes(self, asset: ImageAsset) -> dict:
        if asset.key:
            return self.backend.call("read_stashed_image", key=asset.key)
        if asset.file:
            content = self.backend.call("read_image_file", **asset.file)
            digest = hashlib.sha256(base64.b64decode(content["dataBase64"], validate=True)).hexdigest()
            if digest != asset.digest:
                raise ValueError("图片文件已改变，未使用未经核验的新图片替换旧内容")
            return content
        raise ValueError("图片缓存不可用")

    def ingest(self, data: dict, filename="image.png", key=None) -> ImageAsset:
        """Own imported bytes before any reference becomes visible in a document."""
        encoded = data["dataBase64"]
        digest = hashlib.sha256(base64.b64decode(encoded, validate=True)).hexdigest()
        with self._lock:
            asset = self.by_digest.get(digest)
            if asset is None:
                if key is None:
                    key = self.backend.call("stash_image", filename=filename, dataBase64=encoded)["key"]
                asset = ImageAsset(key, data["mime"], filename, digest, "mdplus-image:" + digest[:32])
                self.by_digest[digest] = asset
            elif key and key != asset.key:
                self.backend.call("discard_stashed_images", keys=[key])
            self.aliases[("", asset.token)] = asset
            return asset

    @staticmethod
    def recovery_key(asset):
        extension = "jpg" if asset.mime == "image/jpeg" else asset.mime.split("/")[-1].replace("+xml", "")
        return asset.digest[:32] + "." + extension

    def protect_assets(self, assets):
        """Cache the entire in-flight batch before publishing image tokens."""
        with self._lock:
            retained = [self.recovery_key(asset) for asset in self.by_digest.values()]
        for asset in assets:
            params = dict(id=self.identity, key=self.recovery_key(asset), retainedKeys=retained)
            if asset.key:
                self.backend.call("cache_recovery_image", **params, stashKey=asset.key)
            else:
                self.backend.call("cache_recovery_document_image", **params, **asset.file, digest=asset.digest)

    def has_stashed(self, url: str, document_path: str | None) -> bool:
        alias = self._alias(url, document_path)
        with self._lock:
            asset = self.aliases.get(alias)
            if asset is None and url.startswith("mdplus-image:"):
                asset = self.aliases.get(("", url))
            return asset is not None and asset.key is not None

    def prepare(self, markdown: str, document_path: str | None, *, errors=None, _fresh=None) -> dict[str, ImageAsset]:
        with self._lock:
            assets = {}
            for url in image_urls(markdown):
                if url.lower().startswith(("https:", "http:")):
                    continue
                try:
                    assets[url] = self._prepare_url(url, document_path, _fresh=_fresh)
                except Exception as error:
                    if errors is None:
                        raise
                    errors.append(f"{url[:160]}：{error}")
            return assets

    def _prepare_url(self, url, document_path, *, _fresh=None):
        alias = self._alias(url, document_path)
        cached = self.aliases.get(alias)
        if cached:
            return cached
        if url.startswith("mdplus-image:") and url in self._token_sources:
            original, origin_path = self._token_sources[url]
            asset = self._prepare_url(original, origin_path, _fresh=_fresh)
            self.aliases[alias] = asset
            return asset
        file = None
        if url.lower().startswith("data:"):
            mime, encoded, name = decode_data_image(url)
        elif relative_image(url) and document_path:
            file = {"docPath": str(document_path), "relativePath": unquote(url)}
            content = self.backend.call("read_image_file", **file)
            mime, encoded = content["mime"], content["dataBase64"]
            name = Path(unquote(url).replace("\\", "/")).name
        else:
            raise ValueError(f"图片引用不可用：{url[:160]}")
        digest = hashlib.sha256(base64.b64decode(encoded, validate=True)).hexdigest()
        asset = self.by_digest.get(digest)
        if asset is None:
            key = None
            try:
                key = self.backend.call("stash_image", filename=name, dataBase64=encoded)["key"]
            except Exception as error:
                if getattr(error, "code", None) != "STASH_FULL" or file is None:
                    raise
            asset = ImageAsset(key, mime, name, digest, "mdplus-image:" + digest[:32], file)
            self.by_digest[digest] = asset
        if _fresh is not None:
            _fresh[digest] = {"mime": mime, "dataBase64": encoded}
        self.aliases[alias] = asset
        self.aliases[("", asset.token)] = asset
        if token := self._source_tokens.get(alias):
            self.aliases[("", token)] = asset
        return asset

    def _is_remote_url(self, url: str) -> bool:
        if url.lower().startswith(("http:", "https:")):
            return True
        if url.startswith("mdplus-image:"):
            with self._lock:
                source = self._token_sources.get(url)
            if source is not None:
                return source[0].lower().startswith(("http:", "https:"))
        return False

    def display_resources(self, markdown, document_path, *, strict_local=False, available=(), live_urls=None):
        """Prepare local bytes and identify remote previews for a separate worker."""
        if (not strict_local and live_urls is not None
                and all(url in available and (self._is_remote_url(url)
                                              or self.has_stashed(url, document_path))
                        for url in live_urls)):
            return {}, [], []
        errors, resources, fresh = [], {}, {}
        assets = self.prepare(markdown, document_path, errors=None if strict_local else errors, _fresh=fresh)
        for url, asset in assets.items():
            try:
                token = self.resolve_token(url, document_path)
                if not strict_local and asset.key and all(name in available for name in (url, asset.token, token)):
                    continue
                data = fresh.get(asset.digest)
                if data is None:
                    data = self.bytes(asset)
                resources[url] = data
                resources[asset.token] = data
                resources[token] = data
            except Exception as error:
                if strict_local:
                    raise
                errors.append(f"{url[:160]}：{error}")
        remote = [url for url in image_urls(markdown) if url.lower().startswith(("http:", "https:"))]
        return resources, errors, remote

    def migrate(self, markdown: str, source_path: str | None, target: str) -> ImageMigration:
        prepared = self.prepare(markdown, source_path)
        migration = ImageMigration(markdown, images=prepared)
        try:
            for url, asset in prepared.items():
                data = self.bytes(asset)
                receipt = self.backend.call(
                    "save_image_asset", docPath=target, filename=asset.filename,
                    dataBase64=data["dataBase64"],
                )
                if receipt.get("allocationId"):
                    migration.allocations.append(receipt["allocationId"])
                migration.replacements[url] = receipt["relativePath"]
            if migration.replacements:
                rewrite = source_tools(markdown, migration.replacements)
                migration.markdown = rewrite["markdown"]
                migration.edits = rewrite["edits"]
            return migration
        except Exception as cause:
            try:
                self.finish(migration, "unchanged")
            except Exception as cleanup:
                cause.add_note("未提交图片清理失败：" + str(cleanup))
            raise

    def adopt(self, migration: ImageMigration, target: str):
        with self._lock:
            # Undo in either representation can restore any older disk URL.
            # Keep those bytes addressable after moving to another directory.
            directory = path_key(Path(target).parent)
            for (base, url), asset in list(self.aliases.items()):
                if base:
                    self.aliases.setdefault((directory, url), asset)
            for old, new in migration.replacements.items():
                asset = migration.images[old]
                if asset.key is None:
                    asset.file = {"docPath": str(target), "relativePath": new}
                self.aliases[self._alias(new, target)] = asset
                self._disk_urls[asset.token] = new
                for (base, alias), cached in list(self.aliases.items()):
                    if not base and alias.startswith("mdplus-image:") and cached is asset:
                        self._disk_urls[alias] = new
            if migration.replacements:
                self.url_revision += 1

    def finish(self, migration: ImageMigration, state: str):
        if migration.allocations:
            command = "discard_image_assets" if state == "unchanged" else "commit_image_assets"
            self.backend.call(command, allocationIds=migration.allocations)
            migration.allocations.clear()

    def protect(self, source: str, path: str | None, title: str, current=lambda: True, *, resource_path=None):
        assets = self.prepare(source, resource_path or path)
        replacements = {url: asset.token for url, asset in assets.items()}
        images = []
        for asset in {value.token: value for value in assets.values()}.values():
            images.append({"placeholder": asset.token, "filename": asset.filename, "key": self.recovery_key(asset)})
        retained = [item["key"] for item in images]
        indexed = {asset.token: asset for asset in assets.values()}
        for image in images:
            if not current():
                return False
            asset = indexed[image["placeholder"]]
            params = dict(id=self.identity, key=image["key"], retainedKeys=retained)
            if asset.key:
                self.backend.call("cache_recovery_image", **params, stashKey=asset.key)
            else:
                self.backend.call("cache_recovery_document_image", **params, **asset.file, digest=asset.digest)
        if not current():
            return False
        self.backend.call(
            "write_recovery_snapshot",
            snapshot={"id": self.identity, "title": title, "originalPath": path,
                      "markdown": source_tools(source, replacements)["markdown"], "images": images},
            retainedKeys=retained,
        )
        return True

    def restore(self, restored: dict) -> str:
        replacements = {}
        for image in restored["images"]:
            asset = self.ingest(image, image["filename"])
            replacements[image["placeholder"]] = asset.token
        return source_tools(restored["snapshot"]["markdown"], replacements)["markdown"]

    def close(self):
        with self._lock:
            keys = list({asset.key for asset in self.by_digest.values() if asset.key})
            self.aliases.clear()
            self.by_digest.clear()
            self._source_tokens.clear()
            self._token_sources.clear()
            self._disk_urls.clear()
        if keys:
            self.backend.call("discard_stashed_images", keys=keys)
