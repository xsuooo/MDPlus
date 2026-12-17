"""Frozen HTML, PDF, system printing and rich MIME without a browser runtime."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import html
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QMarginsF, QMimeData, QRectF, QSizeF, QUrl, QSaveFile, Qt
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QColor,
    QFont,
    QImage,
    QPageLayout,
    QPageSize,
    QPainter,
    QPalette,
    QPdfWriter,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
)
from PySide6.QtPrintSupport import QAbstractPrintDialog, QPrintDialog, QPrinter
from PySide6.QtWidgets import QDialog

from . import semantic
from .document import SpecialNode
from .editor import (
    FRAGMENT_MIME, MAX_CLIPBOARD_BYTES, SPECIAL_OBJECT, RichEditor,
    SpecialObjectRenderer, _clone_with_tokens, _media_image_tag, _portable_images,
    document_markdown, special_nodes,
)
from .fonts import BODY_FONTS, CODE_FONTS, ensure_selected_fonts
from .media import EditorImageLayout, decode_image_bytes
from .paths import APPLICATION_CONFIG, FONT_CACHE_ROOT, REPOSITORY_ROOT


MAX_HTML_BYTES = json.loads(APPLICATION_CONFIG.read_text(encoding="utf-8"))["limits"]["htmlExportBytes"]
_FACES = (
    ("MiSans", "MiSans-Regular", "400", "MiSans-License.pdf"),
    ("MiSans", "MiSans-Semibold", "600", "MiSans-License.pdf"),
    ("Sarasa Gothic SC", "SarasaGothicSC-Regular", "400", "Sarasa-OFL.txt"),
    ("Sarasa Gothic SC", "SarasaGothicSC-SemiBold", "600", "Sarasa-OFL.txt"),
    ("LXGW WenKai", "LXGWWenKai", "400", "LXGWWenKai-OFL.txt"),
    ("LXGW WenKai", "LXGWWenKai-Medium", "500", "LXGWWenKai-OFL.txt"),
    ("JetBrains Mono", "JetBrainsMono", "100 800", "JetBrainsMono-OFL.txt"),
    ("Fira Code", "FiraCode", "300 700", "FiraCode-OFL.txt"),
    ("Cascadia Code", "CascadiaCode", "200 700", "CascadiaCode-OFL.txt"),
)


class _FrozenRenderer:
    def __init__(self, values):
        self.values = values

    def render(self, kind: str, source: str, display: bool = True):
        return self.values[(kind, source, display)]


@dataclass
class ExportSnapshot:
    document: QTextDocument
    handler: SpecialObjectRenderer
    title: str
    body_font: str
    code_font: str
    selected: bool = False
    closed: bool = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.document.documentLayout().unregisterHandler(SPECIAL_OBJECT, self.handler)
            self.handler.clear_cache()
            self.handler.renderer.values.clear()
            self.document.deleteLater()

    def __enter__(self) -> ExportSnapshot:
        if self.closed:
            raise ValueError("导出快照已释放")
        return self

    def __exit__(self, *_exception):
        self.close()


def _png_bytes(image: QImage) -> bytes:
    data = QByteArray()
    buffer = QBuffer(data)
    if not buffer.open(QIODevice.OpenModeFlag.WriteOnly) or not image.save(buffer, "PNG"):
        raise ValueError("无法冻结导出图片")
    return bytes(data)


def _snapshot(
    editor: RichEditor, source: QTextDocument | None = None, *, owned_document=False,
) -> tuple[QTextDocument, SpecialObjectRenderer]:
    """Freeze text, image pixels and each rendered object before writing."""

    original = source if source is not None else editor.document()
    document = original if owned_document else original.clone()
    if not owned_document and getattr(original, "_mdplus_lazy_tables", None):
        from dataclasses import replace as _dc_replace
        document._mdplus_lazy_tables = {k: _dc_replace(v) for k, v in original._mdplus_lazy_tables.items()}
    try:
        return _snapshot_contents(editor, original, document, owned_document)
    except BaseException:
        document.deleteLater()
        raise


def _snapshot_contents(editor, original, document, owned_document):
    document.setUndoRedoEnabled(False)
    semantic.enable_export_table_borders(document)
    images: set[str] = set()
    block = document.begin()
    while block.isValid():
        fmt = block.blockFormat()
        if fmt.property(semantic.CODE_ID):
            semantic.clear_fence_layout(fmt)
            QTextCursor(block).setBlockFormat(fmt)
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and fragment.charFormat().isImageFormat():
                images.add(fragment.charFormat().toImageFormat().name())
            iterator += 1
        block = block.next()
    for name in images:
        resource = original.resource(QTextDocument.ResourceType.ImageResource, QUrl(name))
        if isinstance(resource, QByteArray):
            resource = decode_image_bytes(resource)
        if not isinstance(resource, QImage) or resource.isNull():
            raise ValueError(f"图片不可用，导出已停止：{name}")
        pixels = resource if owned_document else resource.copy()
        document.addResource(QTextDocument.ResourceType.ImageResource, QUrl(name), pixels)
        document.addResource(
            QTextDocument.ResourceType.ImageResource,
            document.baseUrl().resolved(QUrl(name)),
            pixels,
        )
    if images:
        document._image_layout = EditorImageLayout(document)

    values = {}
    live_renderer = getattr(editor.object_renderer, "renderer", None)
    light_render = getattr(live_renderer, "render_for_theme", None)
    for item in special_nodes(document):
        key = (item["kind"], item["source"], item["display"])
        if key in values:
            continue
        node = SpecialNode(item["kind"], item["source"], item["display"], item["raw"])
        if callable(light_render):
            result = light_render(node.kind, node.source, node.display, theme="light")
            if getattr(result, "error", None):
                raise ValueError(f"{node.kind} 渲染失败，导出已停止：{result.error}")
            svg_text = getattr(result, "svg", "") or ""
            png_data = getattr(result, "png", None)
            if not svg_text and not png_data:
                raise ValueError(f"{node.kind} 没有可绘制内容，导出已停止")
            values[key] = {
                "svg": svg_text,
                "png": bytes(png_data) if png_data else None,
                "width": float(getattr(result, "width", 180.0)),
                "height": float(getattr(result, "height", 24.0)),
                "error": None,
            }
            continue
        media = editor.object_renderer.media(node)
        if media.error:
            raise ValueError(f"{node.kind} 渲染失败，导出已停止：{media.error}")
        if getattr(media, "renderer", None) is None and getattr(media, "image", None) is None:
            raise ValueError(f"{node.kind} 没有可绘制内容，导出已停止")
        values[key] = {
            "svg": media.svg,
            "png": _png_bytes(media.image) if media.image is not None else None,
            "width": media.width,
            "height": media.height,
            "error": None,
        }
    handler = SpecialObjectRenderer(document, _FrozenRenderer(values))
    document.documentLayout().registerHandler(SPECIAL_OBJECT, handler)
    return document, handler


def _font_choice(editor, settings, key, choices, default):
    selected = settings.get(key) if settings else None
    if selected in choices:
        return selected
    property_name = "mdplus_body_families" if key == "body_font" else "mdplus_code_families"
    families = editor.property(property_name) or []
    return next((name for name, (_label, known) in choices.items() if families == known), default)


def _freeze_typography(document, body_font, code_font):
    font = document.defaultFont()
    font.setFamilies(BODY_FONTS[body_font][1])
    document.setDefaultFont(font)
    changes = []
    block = document.begin()
    while block.isValid():
        code_block = block.blockFormat().property(semantic.KIND) == "code"
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid():
                fmt = fragment.charFormat()
                if code_block or fmt.property(semantic.INLINE_CODE) or fmt.fontFixedPitch():
                    changes.append((fragment.position(), fragment.length()))
            iterator += 1
        block = block.next()
    for position, length in changes:
        cursor = QTextCursor(document)
        cursor.setPosition(position)
        cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
        fmt = QTextCharFormat()
        fmt.setFontFamilies(CODE_FONTS[code_font][1])
        cursor.mergeCharFormat(fmt)


def freeze_export(
    editor: RichEditor, *, title: str = "", selection: bool = False, settings=None,
) -> ExportSnapshot:
    """Capture on the GUI thread, after committing the current input method."""
    if selection and not (
        editor.textCursor().hasSelection() or editor.selected_image_positions()
    ):
        raise ValueError("请先选择要导出的内容")
    body = _font_choice(editor, settings, "body_font", BODY_FONTS, "misans")
    code = _font_choice(editor, settings, "code_font", CODE_FONTS, "jetbrains-sarasa")
    ensure_selected_fonts(body, code)
    # This owned document includes any live formula/diagram dialog draft and
    # already owns copied image pixels. Do not duplicate those large pixels.
    source = editor.snapshot_document(include_draft=True, selection=selection)
    document, handler = _snapshot(editor, source, owned_document=True)
    _freeze_typography(document, body, code)
    return ExportSnapshot(document, handler, title, body, code, selection)


def _acquire(editor, *, title="", selection=False, settings=None):
    if isinstance(editor, ExportSnapshot):
        if editor.closed:
            raise ValueError("导出快照已释放")
        return editor, False
    return freeze_export(editor, title=title, selection=selection, settings=settings), True


def _assert_html_size(size):
    if size > MAX_HTML_BYTES:
        raise ValueError(f"导出内容超过 {MAX_HTML_BYTES // (1024 * 1024)} MiB 上限")


def _font_css_chunks(snapshot, cache: Path, notices: list[str]):
    """Encode each face incrementally so file export never holds all font data."""
    selected = set(BODY_FONTS[snapshot.body_font][1] + CODE_FONTS[snapshot.code_font][1])
    licenses, total, first = set(), 0, True
    for family, stem, weight, license_name in _FACES:
        if family not in selected:
            continue
        # Use the same cached fonts as fonts.register_fonts. A checkout can use
        # the original local WOFF2 while its first cache conversion is running.
        candidates = [
            cache / (stem + ".ttf"),
            REPOSITORY_ROOT / "assets/fonts" / (stem + ".woff2"),
            REPOSITORY_ROOT / "assets/fonts" / (stem + ".ttf"),
        ]
        path = next((candidate for candidate in candidates if candidate.is_file()), None)
        if path is None:
            raise ValueError(f"离线字体不可用，导出已停止：{stem}")
        total += (path.stat().st_size + 2) // 3 * 4
        _assert_html_size(total)
        with path.open("rb") as stream:
            # A multiple of three keeps consecutive base64 chunks unpadded.
            data = stream.read(48 * 1024)
            if data[:4] not in {b"\x00\x01\x00\x00", b"OTTO", b"wOF2", b"true"}:
                raise ValueError(f"离线字体文件损坏：{path.name}")
            kind = "woff2" if data[:4] == b"wOF2" else "ttf"
            if not first:
                yield "\n"
            first = False
            yield f'@font-face{{font-family:"{family}";src:url("data:font/{kind};base64,'
            while data:
                yield base64.b64encode(data).decode("ascii")
                data = stream.read(48 * 1024)
            yield f'");font-weight:{weight};font-style:normal;font-display:block;}}'
        if license_name in licenses:
            continue
        licenses.add(license_name)
        license_path = REPOSITORY_ROOT / "assets/font-licenses" / license_name
        if not license_path.is_file():
            raise ValueError(f"离线字体许可文件缺失：{license_name}")
        if license_path.suffix.lower() == ".pdf":
            data = base64.b64encode(license_path.read_bytes()).decode("ascii")
            notices.append(
                f'<p><a download="{license_name}" href="data:application/pdf;base64,{data}">'
                f"{html.escape(license_name)}</a></p>"
            )
        else:
            notices.append(
                f"<details><summary>{html.escape(license_name)}</summary><pre>"
                f"{html.escape(license_path.read_text(encoding='utf-8'))}</pre></details>"
            )


def _embed_fonts(snapshot, cache: Path):
    notices = []
    css = "".join(_font_css_chunks(snapshot, cache, notices))
    return css, "\n".join(notices)


_SVG_KEYFRAMES = re.compile(r"@(?:-webkit-)?keyframes\s+([-\w]+)\s*(\{(?:[^{}]|\{[^{}]*\})*\})")


def _scope_animation_names(declarations: str, names: dict[str, str]) -> str:
    def replace(match):
        value = re.sub(r"[-\w]+", lambda token: names.get(token[0], token[0]), match[2])
        return match[1] + value
    return re.sub(r"((?<![-\w])(?:animation|animation-name)\s*:\s*)([^;}]*)", replace, declarations)


def _inline_svg(source: str, scope: str, label: str) -> str:
    """Share the standalone document's embedded fonts without leaking SVG CSS.

    Fonts declared outside a data:image SVG are unavailable inside that image.
    Inline SVG inherits them; every stylesheet and fragment id is scoped to this
    object so two diagrams can safely reuse the same engine-generated ids.
    """
    root = ET.fromstring(source)
    namespace = "http://www.w3.org/2000/svg"
    ET.register_namespace("", namespace)
    if root.tag != f"{{{namespace}}}svg":
        raise ValueError("导出图表不是 SVG")
    identifiers = {element.get("id"): f"{scope}-{index}" for index, element in enumerate(root.iter()) if element.get("id")}
    animations = {
        match[1]: f"{scope}-animation-{match[1]}"
        for element in root.iter() if element.tag == f"{{{namespace}}}style"
        for match in _SVG_KEYFRAMES.finditer(element.text or "")
    }
    reference = re.compile(r"url\(\s*['\"]?#([^)'\"\s]+)['\"]?\s*\)")
    for parent in list(root.iter()):
        for element in list(parent):
            if element.tag.rsplit("}", 1)[-1] in {"script", "foreignObject"}:
                parent.remove(element)
    for element in root.iter():
        for attribute, value in list(element.attrib.items()):
            local = attribute.rsplit("}", 1)[-1]
            if local.lower().startswith("on"):
                del element.attrib[attribute]
            elif local == "id":
                element.set(attribute, identifiers[value])
            elif local == "href":
                if value.startswith("#"):
                    element.set(attribute, "#" + identifiers.get(value[1:], value[1:]))
                elif not value.startswith("data:"):
                    del element.attrib[attribute]
            else:
                value = reference.sub(lambda match: f"url(#{identifiers.get(match[1], match[1])})", value)
                element.set(attribute, _scope_animation_names(value, animations) if local == "style" else value)
        if element.tag == f"{{{namespace}}}style":
            styles = [
                f"@keyframes {animations[match[1]]}{match[2]}"
                for match in _SVG_KEYFRAMES.finditer(element.text or "")
            ]
            regular = _SVG_KEYFRAMES.sub("", element.text or "")
            for selectors, declarations in re.findall(r"([^{}]+)\{([^{}]*)\}", regular):
                selectors = re.sub(r"#([\w:-]+)", lambda match: "#" + identifiers.get(match[1], match[1]), selectors)
                selectors = ", ".join(f"#{scope} {selector.strip()}" for selector in selectors.split(","))
                declarations = reference.sub(lambda match: f"url(#{identifiers.get(match[1], match[1])})", declarations)
                styles.append(selectors + "{" + _scope_animation_names(declarations, animations) + "}")
            element.text = "".join(styles)
    root.set("role", "img")
    root.set("aria-label", label)
    root.set("style", root.get("style", "") + ";max-width:100%;height:auto;vertical-align:middle")
    return f'<span id="{scope}" class="mdplus-media">' + ET.tostring(root, encoding="unicode") + "</span>"


def _snapshot_html(snapshot: ExportSnapshot, *, clipboard: bool) -> str:
    document = snapshot.document
    clone, nodes = _clone_with_tokens(document)
    try:
        result = clone.toHtml()
    finally:
        clone.deleteLater()

    def embed(match):
        name = html.unescape(match[1])
        if name.startswith("data:"):
            return match[0]
        image = document.resource(QTextDocument.ResourceType.ImageResource, QUrl(name))
        if not isinstance(image, QImage) or image.isNull():
            raise ValueError(f"图片不可用，导出已停止：{name}")
        data = base64.b64encode(_png_bytes(image)).decode("ascii")
        return f'src="data:image/png;base64,{data}"'

    result = re.sub(r'src="([^"]+)"', embed, result)
    result = re.sub(
        r'\s+href="([^"]*)"',
        lambda match: match[0] if re.match(r"^(https?:|mailto:|#)", html.unescape(match[1]), re.I) else "",
        result,
    )
    for index, (token, node) in enumerate(nodes.items()):
        media = snapshot.handler.media(node)
        if not clipboard and media.svg:
            result = result.replace(token, _inline_svg(media.svg, f"mdplus-export-media-{index}", node.source))
            continue
        result = result.replace(token, _media_image_tag(node, media, clipboard=clipboard))
    return result


def _utf8_chunks(text: str):
    for offset in range(0, len(text), 64 * 1024):
        yield text[offset:offset + 64 * 1024].encode("utf-8")


def _html_chunks(snapshot, title, fonts, *, stream_fonts):
    result = _snapshot_html(snapshot, clipboard=False)
    _assert_html_size(sum(map(len, _utf8_chunks(result))))
    before_head, head, after_head = result.partition("<head>")
    before_end, end, after_end = after_head.partition("</body>")
    if not head or not end:
        raise ValueError("无法生成完整的 HTML 文稿")
    yield before_head
    yield head
    yield (
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\';'
        " style-src 'unsafe-inline'; img-src data:; font-src data:;"
        ' base-uri \'none\'; form-action \'none\'">'
        f"<title>{html.escape(title or snapshot.title or 'MDPlus')}</title><style>\n"
    )
    cache = Path(fonts) if fonts is not None else FONT_CACHE_ROOT
    notices = []
    if stream_fonts:
        yield from _font_css_chunks(snapshot, cache, notices)
    else:
        font_css, notice = _embed_fonts(snapshot, cache)
        yield font_css
        notices.append(notice)
    body = ", ".join(f'"{family}"' for family in BODY_FONTS[snapshot.body_font][1])
    code = ", ".join(f'"{family}"' for family in CODE_FONTS[snapshot.code_font][1])
    yield (
        f"\nbody{{font-family:{body};max-width:900px;margin:32px auto;padding:0 24px;"
        "background:#fff;color:#172333;line-height:1.75;overflow-wrap:anywhere;}"
        f"pre,code{{font-family:{code};white-space:pre-wrap;}}"
        "img{max-width:100%;object-fit:contain;}"
        "table{border-collapse:collapse;}td,th{padding:8px 12px;}"
        ".export-notices{font:12px/1.5 sans-serif;margin-top:48px;color:#667085;}"
        ".export-notices pre{white-space:pre-wrap;}</style>"
    )
    yield before_end
    yield '<aside class="export-notices" aria-label="字体许可">'
    yield "\n".join(notices)
    yield "</aside>"
    yield end
    yield after_end


def render_html(
    editor: RichEditor | ExportSnapshot, title: str = "", *,
    fonts: Path | str | None = None, settings=None, selection: bool = False,
) -> str:
    """Build standalone HTML from frozen pixels, media and selected local fonts."""
    snapshot, owned = _acquire(editor, title=title, selection=selection, settings=settings)
    try:
        chunks, total = [], 0
        for chunk in _html_chunks(snapshot, title, fonts, stream_fonts=False):
            total += sum(map(len, _utf8_chunks(chunk)))
            _assert_html_size(total)
            chunks.append(chunk)
        return "".join(chunks)
    finally:
        if owned:
            snapshot.close()


def _write_html_chunks(path: Path, chunks) -> int:
    device = QSaveFile(str(path))
    device.setDirectWriteFallback(False)
    if not device.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(f"无法创建 HTML：{device.errorString()}")
    try:
        total = 0
        for text in chunks:
            for data in _utf8_chunks(text):
                total += len(data)
                _assert_html_size(total)
                if device.write(data) != len(data):
                    raise OSError(f"无法写入 HTML：{device.errorString()}")
        if not device.commit():
            raise OSError(f"无法保存 HTML：{device.errorString()}")
        return total
    except BaseException:
        if device.isOpen():
            device.cancelWriting()
            device.commit()
        raise


def export_html(
    editor: RichEditor | ExportSnapshot, output: Path | str, title: str = "", *,
    fonts: Path | str | None = None, settings=None, selection: bool = False,
) -> dict:
    output = Path(output).absolute()
    snapshot, owned = _acquire(
        editor, title=title or output.stem, selection=selection, settings=settings,
    )
    chunks = _html_chunks(snapshot, title or output.stem, fonts, stream_fonts=True)
    try:
        size = _write_html_chunks(output, chunks)
        return {"path": str(output), "bytes": size}
    finally:
        chunks.close()
        if owned:
            snapshot.close()


def selection_mime(
    editor: RichEditor, *, settings=None, fonts: Path | str | None = None,
) -> QMimeData:
    """Portable mixed selection, including source MIME and a plain-text fallback.

    Clipboard consumers generally drop style sheets. Explicit character formats
    and image data are provided here; font files belong to standalone HTML.
    """
    del fonts
    document = editor._selection_document()
    document.setDefaultFont(editor.document().defaultFont())
    try:
        try:
            _portable_images(document)
            snapshot, handler = _snapshot(editor, document)
            body = _font_choice(editor, settings, "body_font", BODY_FONTS, "misans")
            code = _font_choice(editor, settings, "code_font", CODE_FONTS, "jetbrains-sarasa")
            _freeze_typography(snapshot, body, code)
            with ExportSnapshot(snapshot, handler, "", body, code, True) as frozen:
                rendered = _snapshot_html(frozen, clipboard=True)
        except ValueError:
            rendered = None
        markdown = document_markdown(document)
        mime = QMimeData()
        mime.setText(markdown)
        mime.setHtml(rendered if rendered is not None else "<pre>" + html.escape(markdown) + "</pre>")
        payload = json.dumps({"version": 1, "markdown": markdown}, ensure_ascii=False).encode("utf-8")
        if len(payload) <= MAX_CLIPBOARD_BYTES:
            mime.setData(FRAGMENT_MIME, QByteArray(payload))
        return mime
    finally:
        document.deleteLater()


def _paint_pages(document: QTextDocument, device: QIODevice, title: str) -> int:
    # Use the same logical-pixel density as Qt's default text layout, while
    # preserving SVG paths and embedded fonts in the PDF paint engine.
    writer = QPdfWriter(device)
    writer.setResolution(96)
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setPageMargins(QMarginsF(18, 18, 18, 18), QPageLayout.Unit.Millimeter)
    writer.setCreator("MDPlus")
    writer.setTitle(title)
    pages, _total = _draw_pages(document, writer, float(writer.width()), float(writer.height()) - 26)
    return pages


def _draw_pages(document, device, width, height, *, scale=1.0, page_numbers=None):
    document.setDocumentMargin(0)
    document.setUseDesignMetrics(True)
    layout = document.documentLayout()
    # A fixed logical layout makes printer resolution independent of pagination.
    # The painter scales vector text and custom objects to the physical device.
    metrics = QImage(1, 1, QImage.Format.Format_RGB32)
    metrics.setDotsPerMeterX(round(96 / 0.0254))
    metrics.setDotsPerMeterY(round(96 / 0.0254))
    layout.setPaintDevice(metrics)
    document.setPageSize(QSizeF(width, height))
    # Force layout before reading pageCount; Qt then moves complete lines and
    # inline custom objects onto the next page instead of cropping continuous text.
    layout.documentSize()
    total = max(1, document.pageCount())
    order = list(page_numbers(total)) if page_numbers else list(range(total))
    painter = QPainter()
    try:
        if not painter.begin(device):
            raise OSError("无法开始绘制打印页面")
        print_palette = QPalette()
        print_palette.setColor(QPalette.ColorRole.Text, QColor("#172333"))
        print_palette.setColor(QPalette.ColorRole.WindowText, QColor("#172333"))
        print_palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
        print_palette.setColor(QPalette.ColorRole.Window, QColor("#ffffff"))
        print_palette.setColor(QPalette.ColorRole.Link, QColor("#245d9b"))
        for index, page in enumerate(order):
            if index and not device.newPage():
                raise OSError("无法创建打印页面")
            top = page * height
            context = QAbstractTextDocumentLayout.PaintContext()
            context.palette = print_palette
            context.clip = QRectF(0, top, width, height)
            painter.save()
            painter.scale(scale, scale)
            painter.setClipRect(QRectF(0, 0, width, height))
            painter.translate(0, -top)
            layout.draw(painter, context)
            painter.restore()
            painter.save()
            painter.scale(scale, scale)
            font = QFont(document.defaultFont())
            font.setPixelSize(11)
            painter.setFont(font)
            painter.setPen(QColor("#777777"))
            painter.drawText(
                QRectF(0, height + 8, width, 18),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
                f"{page + 1} / {total}",
            )
            painter.restore()
        if not painter.end():
            raise OSError("无法完成打印页面")
    finally:
        if painter.isActive():
            painter.end()
        layout.setPaintDevice(None)
    return len(order), total


def export_pdf(editor: RichEditor | ExportSnapshot, output: Path | str, *, title="", settings=None) -> dict:
    """Write an A4 PDF atomically, or raise without replacing an existing file.

    Call on the Qt GUI thread after committing any active input method. The
    source document, its cursor and its undo history are not changed.
    """

    output = Path(output).absolute()
    snapshot, owned = _acquire(editor, title=title or output.stem, settings=settings)
    device = QSaveFile(str(output))
    device.setDirectWriteFallback(False)
    try:
        if not device.open(QIODevice.OpenModeFlag.WriteOnly):
            raise OSError(f"无法创建 PDF：{device.errorString()}")
        pages = _paint_pages(snapshot.document, device, title or snapshot.title or output.stem)
        if not device.commit():
            raise OSError(f"无法保存 PDF：{device.errorString()}")
    except BaseException:
        if device.isOpen():
            # cancelWriting marks the transaction failed; commit closes and
            # removes its temporary file even when the Python traceback retains
            # this device after an exception.
            device.cancelWriting()
            device.commit()
        raise
    finally:
        if owned:
            snapshot.close()
    return {"path": str(output), "pages": pages, "bytes": output.stat().st_size}


def _printer_order(printer, total):
    if printer.printRange() == QPrinter.PrintRange.PageRange:
        first = max(0, min(total - 1, printer.fromPage() - 1))
        last = min(total, printer.toPage() or total)
        pages = list(range(first, max(first + 1, last)))
    else:
        pages = list(range(total))
    if printer.pageOrder() == QPrinter.PageOrder.LastPageFirst:
        pages.reverse()
    copies = 1 if printer.supportsMultipleCopies() else max(1, printer.copyCount())
    return pages * copies if printer.collateCopies() else [page for page in pages for _copy in range(copies)]


def print_document(
    editor: RichEditor | ExportSnapshot, parent=None, *, title: str = "",
    printer: QPrinter | None = None, show_dialog: bool = True,
    selection: bool = False, settings=None,
) -> dict:
    """QPrintDialog/QPrinter use the same frozen text and objects as PDF export."""
    snapshot, owned = _acquire(editor, title=title, selection=selection, settings=settings)
    selected = None
    try:
        if (
            not isinstance(editor, ExportSnapshot) and not selection
            and (editor.textCursor().hasSelection() or editor.selected_image_positions())
        ):
            selected = freeze_export(editor, title=title, selection=True, settings=settings)
        if printer is None:
            printer = QPrinter(QPrinter.PrinterMode.HighResolution)
            printer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
            printer.setPageMargins(QMarginsF(18, 18, 18, 18), QPageLayout.Unit.Millimeter)
        printer.setDocName(title or snapshot.title or "MDPlus")
        printer.setCreator("MDPlus")
        if show_dialog:
            dialog = QPrintDialog(printer, parent)
            dialog.setWindowTitle("打印文稿")
            dialog.setOption(QAbstractPrintDialog.PrintDialogOption.PrintSelection, selected is not None)
            dialog.setOption(QAbstractPrintDialog.PrintDialogOption.PrintCurrentPage, False)
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return {"cancelled": True, "pages": 0}
        if not printer.isValid():
            raise OSError("所选打印机不可用")
        chosen = selected if selected is not None and printer.printRange() == QPrinter.PrintRange.Selection else snapshot
        scale = max(1, printer.resolution()) / 96.0
        width, height = printer.width() / scale, printer.height() / scale - 26
        if width <= 0 or height <= 0:
            raise ValueError("打印页面没有可用的正文区域")
        try:
            pages, total = _draw_pages(
                chosen.document, printer, width, height, scale=scale,
                page_numbers=lambda count: _printer_order(printer, count),
            )
        except BaseException:
            printer.abort()
            raise
        return {"cancelled": False, "pages": pages, "total_pages": total}
    finally:
        if selected is not None:
            selected.close()
        if owned:
            snapshot.close()
