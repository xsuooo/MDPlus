"""Browser-free rendering experiments, separate from the production editor.

Merman produces diagram geometry in-process. MathJax uses a finite Node worker
which exits after each batch. The document owns source strings even on failure;
these preview limits never authorize changing or discarding document contents.
"""

from __future__ import annotations

from collections import OrderedDict
import base64
import colorsys
from copy import deepcopy
from dataclasses import dataclass, replace
from importlib.metadata import version
import json
import html
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Iterable
from xml.etree import ElementTree as ET

from .paths import PROTOTYPE_ROOT, node_executable

SVG_NAMESPACE = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG_NAMESPACE)
ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
MAX_SOURCE_BYTES = 128 * 1024
MAX_FORMULA_CHARACTERS = 32768
MAX_SVG_BYTES = 4 * 1024 * 1024
MAX_BATCH_BYTES = 1024 * 1024
MAX_BATCH_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_CACHE_BYTES = 16 * 1024 * 1024
MAX_CACHE_ENTRIES = 48
MERMAN_VERSION = "0.12.2"
MATH_ENGINE = "KaTeX 0.18.2 MathML / MathJax 3.2.2 SVG / finite Node worker"
DIAGRAM_ENGINE = f"Merman {MERMAN_VERSION} / Qt SVG adaptation"
_SIMPLE_SELECTOR = re.compile(
    r"^(?:[a-zA-Z_][\w-]*|\*)?(?:[.#][\w-]+)*(?:\s+(?:[a-zA-Z_][\w-]*|\*)?(?:[.#][\w-]+)*)*$"
)
_LENGTH = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))(px|em|ex|pt)?$")


@dataclass(frozen=True, slots=True)
class RenderedMedia:
    svg: str = ""
    width: float = 440.0
    height: float = 68.0
    error: str | None = None
    engine: str = ""
    png: bytes | None = None
    ink_template: str | None = None
    transient: bool = False


def _error(message: object, engine: str, *, transient: bool = False) -> RenderedMedia:
    # Native diagnostics may include large parse context; keep the preview small.
    return RenderedMedia(error=str(message)[:1800], engine=engine, transient=transient)


def _local_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _split_css_animations(css: str) -> tuple[str, list[str]]:
    """Separate Qt 6.12 keyframes from unsupported CSS at-rules."""
    result: list[str] = []
    animations: list[str] = []
    index = 0
    while index < len(css):
        if css[index] != "@":
            result.append(css[index])
            index += 1
            continue
        brace = css.find("{", index)
        semicolon = css.find(";", index)
        if semicolon != -1 and (brace == -1 or semicolon < brace):
            index = semicolon + 1
            continue
        if brace == -1:
            break
        start = index
        header = css[index:brace].strip()
        depth = 1
        index = brace + 1
        while index < len(css) and depth:
            depth += (css[index] == "{") - (css[index] == "}")
            index += 1
        block = css[brace + 1:index - 1]
        if (
            depth == 0 and re.fullmatch(r"@keyframes\s+[\w-]+", header)
            and not re.search(r"(?:url|expression)\s*\(|[\\@]", block, re.I)
        ):
            frames = re.findall(r"([^{}]+)\{([^{}]*)\}", block)
            allowed = {
                "stroke-dashoffset", "stroke-dasharray", "fill", "stroke", "opacity",
                "fill-opacity", "stroke-opacity", "stroke-width", "transform",
            }
            if frames and all(
                all(re.fullmatch(r"from|to|(?:\d+(?:\.\d+)?)%", part.strip()) for part in selector.split(","))
                and all(
                    ":" in pair and pair.split(":", 1)[0].strip() in allowed
                    for pair in declarations.split(";") if pair.strip()
                )
                for selector, declarations in frames
            ):
                animations.append(css[start:index])
    return "".join(result), animations


def _embedded_image_loader():
    """Decode bounded data images once per diagram, without resource fetching."""
    from PySide6.QtGui import QImage
    from .image_data import decode_data_image
    from .remote_images import _raster

    cache = {}
    total_decoded = total_encoded = 0

    def load(url):
        nonlocal total_decoded, total_encoded
        if url in cache:
            return cache[url]
        if not isinstance(url, str) or not url.lower().startswith("data:"):
            raise ValueError("External diagram images are not embedded in this prototype.")
        _mime, encoded, _name = decode_data_image(url, limit=MAX_SVG_BYTES)
        png, decoded = _raster(
            base64.b64decode(encoded, validate=True), MAX_SVG_BYTES,
            max(0, MAX_CACHE_BYTES - total_decoded),
        )
        total_decoded += decoded
        total_encoded += len(png)
        if total_encoded > MAX_SVG_BYTES:
            raise ValueError("Embedded diagram images exceed the SVG output limit.")
        image = QImage.fromData(png)
        if image.isNull():
            raise ValueError("Qt cannot decode an embedded diagram image.")
        value = ("data:image/png;base64," + base64.b64encode(png).decode("ascii"), image)
        cache[url] = value
        cache[value[0]] = value
        return value

    return load


def _length(value: str | None, em: float, default: float = 0.0) -> float:
    if value is None:
        return default
    match = _LENGTH.fullmatch(value.strip())
    if match is None:
        raise ValueError(f"Qt SVG adaptation cannot place text coordinate {value!r}.")
    scale = {"em": em, "ex": em / 2, "pt": 4 / 3}.get(match[2], 1)
    number = float(match[1]) * scale
    if not math.isfinite(number):
        raise ValueError("The diagram contains a non-finite text coordinate.")
    return number


def _inline_font_size(element: ET.Element, inherited: float) -> float:
    value = element.get("font-size")
    match = re.search(r"(?:^|;)\s*font-size\s*:\s*([^;]+)", element.get("style", ""))
    if match:
        value = match[1].strip()
    return _length(value, inherited, inherited)


def _qt_colors(value: str) -> str:
    """Qt SVG does not understand Mermaid's HSL, float RGB or !important."""
    def color(match):
        kind, arguments = match[1].lower(), re.split(r"\s*,\s*|\s+/\s+|\s+", match[2].strip())
        try:
            if kind.startswith("hsl"):
                hue = float(arguments[0].removesuffix("deg")) % 360 / 360
                saturation = float(arguments[1].removesuffix("%")) / 100
                lightness = float(arguments[2].removesuffix("%")) / 100
                channels = colorsys.hls_to_rgb(hue, min(1, max(0, lightness)), min(1, max(0, saturation)))
                channels = [round(channel * 255) for channel in channels]
            else:
                channels = [
                    round(float(part[:-1]) * 2.55 if part.endswith("%") else float(part))
                    for part in arguments[:3]
                ]
            if len(channels) != 3:
                return match[0]
            return "#" + "".join(f"{min(255, max(0, channel)):02x}" for channel in channels)
        except (ValueError, IndexError, OverflowError):
            return match[0]

    # Preserve alpha separately where SVG exposes an exact presentation property.
    value = re.sub(
        r"(?<![\w-])(fill|stroke)\s*:\s*((?:rgba|hsla)\([^)]*,\s*([0-9.]+)\s*\))",
        lambda match: f"{match[1]}:{match[2]};{match[1]}-opacity:{match[3]}",
        value, flags=re.I,
    )
    value = re.sub(r"\b(hsla?|rgba?)\(([^)]+)\)", color, value, flags=re.I)
    return re.sub(r"\s*!important\b", "", value, flags=re.I)


def _native_text_services():
    """Measure HTML labels with the same font/layout API that paints them."""
    from merman import (
        MermanEngineServices, MermanTextMeasurer, MermanTextMeasureResult,
        MermanTextMeasurementResultKind as ResultKind,
    )
    from PySide6.QtGui import QFont, QFontMetricsF, QTextDocument, QTextOption

    class NativeTextMeasurer(MermanTextMeasurer):
        def measure(self, request):
            operation = request.operation.name
            if request.wrap_mode.name != "HTML_LIKE" or operation not in {
                "WRAPPED", "WRAPPED_WITH_RAW_WIDTH", "CANVAS_MEASURE_TEXT_WIDTH",
            }:
                # The remaining SVG baseline/overhang operations have distinct
                # contracts; retain Merman's result instead of approximating.
                return None
            font = QFont(request.font_family or "Microsoft YaHei")
            font.setPixelSize(max(1, round(request.font_size)))
            weight = request.font_weight or "400"
            if weight == "bold":
                weight = "700"
            if weight.isdigit():
                font.setWeight(QFont.Weight(max(1, min(1000, int(weight)))))
            font.setItalic(request.font_style in {"italic", "oblique"})
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, request.letter_spacing)
            font.setWordSpacing(request.word_spacing)
            metrics = QFontMetricsF(font)
            raw_width = max((metrics.horizontalAdvance(line) for line in request.text.split("\n")), default=0.0)
            width, height, count = raw_width, request.line_height, 1
            result_kind = ResultKind.LENGTH
            if operation != "CANVAS_MEASURE_TEXT_WIDTH":
                document = QTextDocument()
                document.setDocumentMargin(0)
                document.setDefaultFont(font)
                options = document.defaultTextOption()
                options.setWrapMode(
                    QTextOption.WrapMode.NoWrap if request.white_space.name == "NOWRAP"
                    else QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere
                )
                document.setDefaultTextOption(options)
                document.setPlainText(request.text)
                document.setTextWidth(request.max_width if request.max_width is not None else -1)
                document.documentLayout().documentSize()
                count = 0
                block = document.begin()
                while block.isValid():
                    count += max(1, block.layout().lineCount())
                    block = block.next()
                width, height = document.idealWidth(), count * request.line_height
                result_kind = (
                    ResultKind.WRAPPED_WITH_RAW_WIDTH if operation == "WRAPPED_WITH_RAW_WIDTH"
                    else ResultKind.METRICS
                )
            return MermanTextMeasureResult(
                result_kind=result_kind, width=width, height=height, length=raw_width,
                line_count=count, bbox_left=None, bbox_right=None,
                raw_width=raw_width if operation == "WRAPPED_WITH_RAW_WIDTH" else None,
            )

    return MermanEngineServices().with_text_measurer(NativeTextMeasurer())


def _label_styles(root: ET.Element, rules: list[tuple[str, str]]):
    """Resolve the simple inherited styles used by native HTML label painting."""
    parents = {child: parent for parent in root.iter() for child in parent}
    inherited = {"color", "fill", "font-family", "font-size", "font-weight", "font-style", "text-align"}
    cache: dict[ET.Element, dict[str, str]] = {}

    def token_matches(element, token):
        tag = re.match(r"^[\w*-]+", token)
        if tag and tag[0] != "*" and _local_name(element) != tag[0]:
            return False
        classes = element.get("class", "").split()
        return all(
            element.get("id") == value if kind == "#" else value in classes
            for kind, value in re.findall(r"([.#])([\w-]+)", token)
        )

    parsed = []
    for selector, declarations in rules:
        tokens = selector.split()
        values = {
            key.strip(): value.strip()
            for pair in declarations.split(";") if ":" in pair
            for key, value in [pair.split(":", 1)]
            if key.strip() in inherited
        }
        if values:
            specificity = (selector.count("#"), selector.count("."), sum(not token.startswith((".", "#", "*")) for token in tokens))
            parsed.append((specificity, tokens, values))
    parsed.sort(key=lambda item: item[0])

    def resolve(element):
        if element in cache:
            return cache[element]
        parent = parents.get(element)
        values = dict(resolve(parent)) if parent is not None else {}
        values.update({key: value for key, value in element.attrib.items() if key in inherited})
        for _specificity, tokens, declarations in parsed:
            if not token_matches(element, tokens[-1]):
                continue
            ancestor = parent
            matches = True
            for token in reversed(tokens[:-1]):
                while ancestor is not None and not token_matches(ancestor, token):
                    ancestor = parents.get(ancestor)
                if ancestor is None:
                    matches = False
                    break
                ancestor = parents.get(ancestor)
            if matches:
                values.update(declarations)
        for pair in element.get("style", "").split(";"):
            if ":" in pair:
                key, value = pair.split(":", 1)
                if key.strip() in inherited:
                    values[key.strip()] = value.strip()
        cache[element] = values
        return values

    return resolve


def _html_label(foreign: ET.Element, font_family: str, font_size: float, styles, images) -> ET.Element:
    """Render Merman's inert XHTML label with Qt's native rich-text layout."""
    from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QRectF, QSize, QSizeF, QUrl
    from PySide6.QtGui import QFont, QPainter, QPyTextObject, QTextCharFormat, QTextCursor, QTextDocument, QTextFormat
    from PySide6.QtSvg import QSvgGenerator, QSvgRenderer

    permitted = {
        "div", "span", "p", "br", "b", "strong", "i", "em", "u", "s", "del", "code",
        "small", "sup", "sub", "a", "mark", "table", "thead", "tbody", "tfoot", "tr",
        "td", "th", "caption", "ul", "ol", "li", "dl", "dt", "dd", "blockquote",
        "pre", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "center", "font",
        "kbd", "samp", "var", "cite", "abbr", "big", "tt", "strike", "ins", "img",
    }
    if not list(foreign) or any(_local_name(child) not in permitted for child in list(foreign)):
        raise ValueError("Qt SVG adaptation cannot display this foreignObject.")

    embedded: list[tuple[ET.Element, float, float]] = []
    rasters = []
    vector_positions = []

    def inert(element, inherited_size):
        name = _local_name(element)
        if name == "svg":
            # Merman's prepared formula labels already contain font-independent
            # native paths. Keep them vector objects in QTextDocument's layout.
            copy = deepcopy(element)
            for entry in copy.iter():
                if _local_name(entry) not in {"svg", "g", "path", "rect", "circle", "ellipse", "line", "polygon", "polyline", "defs", "clipPath"}:
                    raise ValueError("Unsupported embedded diagram label SVG.")
                if any(key.lower().startswith("on") or key.rsplit("}", 1)[-1] == "href" for key in entry.attrib):
                    raise ValueError("Interactive embedded diagram SVG is not supported.")
            image_width = _length(copy.get("width"), inherited_size)
            image_height = _length(copy.get("height"), inherited_size)
            if not all(0 < value <= 32768 for value in (image_width, image_height)):
                raise ValueError("Embedded diagram label has invalid bounds.")
            copy.set("width", str(image_width))
            copy.set("height", str(image_height))
            copy.attrib.pop("style", None)
            svg = QSvgRenderer(ET.tostring(copy))
            if not svg.isValid():
                raise ValueError("Qt rejected the embedded diagram label SVG.")
            index = len(embedded)
            embedded.append((copy, image_width, image_height))
            return f'<img src="native-vector:{index}" width="{image_width:g}" height="{image_height:g}">'
        if name not in permitted:
            raise ValueError(f"Qt SVG adaptation cannot display foreignObject {name}.")
        if any(key.lower().startswith("on") for key in element.attrib):
            raise ValueError("Interactive diagram HTML is not supported.")
        style = _qt_colors(element.get("style", ""))
        if re.search(r"(?:url|expression)\s*\(", style, re.I):
            raise ValueError("External diagram HTML resources are not supported.")
        resolved = styles(element)
        font_size_value = resolved.get("font-size", "")
        size = inherited_size if font_size_value in {"", "inherit"} else _length(font_size_value, inherited_size)
        if name == "img":
            _url, image = images(element.get("src", ""))
            declarations = {
                key.strip(): value.strip() for pair in style.split(";") if ":" in pair
                for key, value in [pair.split(":", 1)]
            }

            def dimension(key, default):
                value = declarations.get(key, element.get(key))
                if value and value.endswith("%"):
                    number = float(value[:-1]) / 100 * width
                else:
                    number = _length(value, size, default)
                if not math.isfinite(number) or not 0 < number <= 32768:
                    raise ValueError("Embedded diagram label image has invalid bounds.")
                return number

            image_width = dimension("width", image.width())
            for limit, choose in (("min-width", max), ("max-width", min)):
                if limit in declarations:
                    image_width = choose(image_width, dimension(limit, image_width))
            image_height = dimension("height", image_width * image.height() / image.width())
            index = len(rasters)
            rasters.append(image)
            return f'<img src="native-raster:{index}" width="{image_width:g}" height="{image_height:g}">'
        # CSS unitless line heights multiply font-size. QTextDocument multiplies
        # its larger font-metric height, so pass the resolved pixel value.
        style = re.sub(
            r"(?<![\w-])line-height\s*:\s*([0-9.]+)\s*(?=;|$)",
            lambda match: f"line-height:{float(match[1]) * size:g}px",
            style,
        )
        native_style = dict(resolved)
        if "color" not in native_style and native_style.get("fill") not in {None, "none"}:
            native_style["color"] = native_style["fill"]
        native_style.pop("fill", None)
        defaults = ""
        if name == "mark":
            name, defaults = "span", "background-color:#ffff00;color:#000000;"
        elif name == "a":
            # The production preview is an inert SVG image: retain the visible
            # link decoration without introducing native navigation.
            name = "span"
            if element.get("href"):
                defaults = "color:#0000ee;text-decoration:underline;"
        elif name in {"kbd", "samp", "tt"}:
            name = "code"
        elif name in {"var", "cite"}:
            name = "i"
        elif name == "abbr":
            name = "span"
        style = ";".join(f"{key}:{value}" for key, value in native_style.items()) + ";" + defaults + style
        attributes = "".join(
            f' {key}="{html.escape(value, quote=True)}"'
            for key, value in element.attrib.items()
            if key in {
                "align", "bgcolor", "border", "cellpadding", "cellspacing", "colspan",
                "rowspan", "width", "height", "start", "type", "valign", "color", "face", "size",
            }
        )
        inner = html.escape(element.text or "")
        for child in element:
            inner += inert(child, size) + html.escape(child.tail or "")
        return f'<{name}{attributes} style="{html.escape(style, quote=True)}">{inner}</{name}>'

    width, height = _length(foreign.get("width"), font_size), _length(foreign.get("height"), font_size)
    group = ET.Element(f"{{{SVG_NAMESPACE}}}g")
    x, y = _length(foreign.get("x"), font_size), _length(foreign.get("y"), font_size)
    transform = foreign.get("transform", "")
    group.set("transform", f"{transform} translate({x:g},{y:g})".strip())
    if width <= 0 or height <= 0:
        if "".join(foreign.itertext()).strip():
            raise ValueError("Diagram HTML label has no visible bounds.")
        return group
    document = QTextDocument()
    document.setDocumentMargin(0)
    font = QFont(font_family)
    font.setPixelSize(round(font_size))
    document.setDefaultFont(font)
    document.setDefaultStyleSheet("p { margin:0; }")
    document.setHtml("".join(inert(child, font_size) for child in foreign))
    for index, image in enumerate(rasters):
        document.addResource(QTextDocument.ResourceType.ImageResource, QUrl(f"native-raster:{index}"), image)
    object_kind = int(QTextFormat.ObjectTypes.UserObject) + 77
    vector_property = int(QTextFormat.Property.UserProperty) + 77

    class VectorLabel(QPyTextObject):
        def intrinsicSize(self, _document, _position, fmt):  # noqa: N802
            _svg, vector_width, vector_height = embedded[int(fmt.property(vector_property))]
            return QSizeF(vector_width, vector_height)

        def drawObject(self, painter, rect, _document, _position, fmt):  # noqa: N802
            # QSvgRenderer -> QSvgGenerator round trips can turn a no-stroke
            # path into a black stroke. Record layout and retain original paths.
            vector_positions.append((int(fmt.property(vector_property)), QRectF(rect), painter.worldTransform()))

    handler = VectorLabel(document)
    document.documentLayout().registerHandler(object_kind, handler)
    block = document.begin()
    while block.isValid():
        iterator = block.begin()
        while not iterator.atEnd():
            fragment = iterator.fragment()
            if fragment.isValid() and fragment.charFormat().isImageFormat():
                name = fragment.charFormat().toImageFormat().name()
                if name.startswith("native-raster:"):
                    iterator += 1
                    continue
                if not name.startswith("native-vector:"):
                    raise ValueError("External HTML label images are not supported.")
                cursor = QTextCursor(document)
                cursor.setPosition(fragment.position())
                cursor.setPosition(fragment.position() + fragment.length(), QTextCursor.MoveMode.KeepAnchor)
                fmt = QTextCharFormat(fragment.charFormat())
                fmt.setObjectType(object_kind)
                fmt.setProperty(vector_property, int(name.split(":")[1]))
                cursor.setCharFormat(fmt)
            iterator += 1
        block = block.next()
    document.setTextWidth(width)
    output = QByteArray()
    buffer = QBuffer(output)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    generator = QSvgGenerator()
    generator.setOutputDevice(buffer)
    generator.setSize(QSize(max(1, math.ceil(width)), max(1, math.ceil(height))))
    generator.setViewBox(QRectF(0, 0, width, height))
    painter = QPainter(generator)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(0, (height - document.size().height()) / 2)
    document.drawContents(painter)
    painter.end()
    generated = ET.fromstring(bytes(output))
    # Mermaid's '.node path' rules must not recolor the paths generated for
    # vector formulae. Freeze Qt's inherited paint values as inline styles.
    def freeze_paint(element, inherited):
        paint = dict(inherited)
        paint.update({key: value for key, value in element.attrib.items() if key in {"fill", "stroke", "stroke-width", "font-family", "font-size", "font-weight", "font-style"}})
        element.set("style", ";".join(f"{key}:{value}" for key, value in paint.items()) + ";text-anchor:start")
        for child in element:
            freeze_paint(child, paint)

    freeze_paint(generated, {})
    group.extend(list(generated))
    for index, rect, matrix in vector_positions:
        vector, _vector_width, _vector_height = embedded[index]
        box = [float(value) for value in re.split(r"[\s,]+", vector.get("viewBox", ""))]
        if len(box) != 4 or not all(math.isfinite(value) for value in box) or min(box[2:]) <= 0:
            raise ValueError("Embedded formula has an invalid viewBox.")
        scale_x, scale_y = rect.width() / box[2], rect.height() / box[3]
        placement = ET.SubElement(group, f"{{{SVG_NAMESPACE}}}g", {
            "transform": (
                f"matrix({matrix.m11():g},{matrix.m12():g},{matrix.m21():g},{matrix.m22():g},{matrix.dx():g},{matrix.dy():g}) "
                f"translate({rect.x() - box[0] * scale_x:g},{rect.y() - box[1] * scale_y:g}) scale({scale_x:g},{scale_y:g})"
            )
        })
        placement.extend(deepcopy(list(vector)))
    return group


def _qt_svg(source: str, font_family: str = "Microsoft YaHei", *, embedded_images=None) -> tuple[str, float, float]:
    """Adapt the tested Merman text SVG output to Qt's SVG subset.

    Qt discards Merman's stylesheet when it includes modern attribute/pseudo
    selectors, and ignores absolute positioning of nested text rows. Keep its
    simple CSS and make each positioned row its own text element. This is a
    prototype adapter, not evidence of full Mermaid styling/layout parity.
    """
    root = ET.fromstring(source)
    images = embedded_images or _embedded_image_loader()
    if _local_name(root) != "svg":
        raise ValueError("The native diagram renderer did not return an SVG.")
    # Journey diagrams already contain a faithful SVG text fallback in switch.
    # Prefer it over attempting to display the alternative HTML branch.
    for parent in list(root.iter()):
        for child in list(parent):
            if _local_name(child) == "switch":
                fallbacks = [entry for entry in child if _local_name(entry) in {"text", "g"}]
                if not fallbacks:
                    raise ValueError("Qt SVG adaptation cannot display switch without an SVG fallback.")
                group = ET.Element(f"{{{SVG_NAMESPACE}}}g", child.attrib)
                group.extend(fallbacks[:1])
                parent.insert(list(parent).index(child), group)
                parent.remove(child)
    unsupported = {"script", "textPath", "switch"}
    for element in root.iter():
        name = _local_name(element)
        if name in unsupported:
            raise ValueError(
                f"Qt prototype cannot display SVG {name}; the diagram source remains editable."
            )
        if name == "image":
            href = element.get("href", element.get("{http://www.w3.org/1999/xlink}href", ""))
            canonical, _image = images(href)
            element.attrib.pop("href", None)
            element.set("{http://www.w3.org/1999/xlink}href", canonical)
        for attribute in ("style", "fill", "stroke", "color"):
            if attribute in element.attrib:
                original = element.get(attribute, "")
                alpha = re.fullmatch(r"(?:rgba|hsla)\([^)]*,\s*([0-9.]+)\s*\)", original.strip(), re.I)
                if alpha and attribute in {"fill", "stroke"}:
                    element.set(attribute + "-opacity", alpha[1])
                element.set(attribute, _qt_colors(original))
    box = [float(value) for value in re.split(r"[\s,]+", root.get("viewBox", "").strip())]
    if len(box) != 4 or not all(math.isfinite(value) for value in box):
        raise ValueError("The diagram SVG has an invalid viewBox.")
    width, height = box[2:]
    if width <= 0 or height <= 0 or width > 32768 or height > 32768:
        raise ValueError("The diagram SVG dimensions exceed the prototype preview limit.")
    default_font = 14.0
    label_rules = []
    for element in root.iter():
        if _local_name(element) != "style":
            continue
        css, animations = _split_css_animations(_qt_colors(element.text or ""))
        rules: list[str] = []
        for selectors, declarations in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
            accepted = [
                selector.strip()
                for selector in selectors.split(",")
                if _SIMPLE_SELECTOR.fullmatch(selector.strip())
            ]
            if accepted:
                rules.append(",".join(accepted) + "{" + declarations + "}")
                label_rules.extend((selector, declarations) for selector in accepted)
            if "#" + root.get("id", "") in accepted:
                size = re.search(r"(?:^|;)\s*font-size\s*:\s*([^;]+)", declarations)
                if size:
                    default_font = _length(size[1], default_font, default_font)
        # Mermaid's animated dash overrides its later solid-edge rule via
        # !important. Qt ignores that marker, so preserve its cascade explicitly.
        rules.extend([rule for rule in rules if re.search(r"\.edge-animation-(?:slow|fast)\s*\{", rule)])
        element.text = "".join(rules + animations)
        element.set("type", "text/css")

    label_styles = _label_styles(root, label_rules)
    for parent in list(root.iter()):
        for child in list(parent):
            if _local_name(child) == "foreignObject":
                group = _html_label(child, font_family, default_font, label_styles, images)
                parent.insert(list(parent).index(child), group)
                parent.remove(child)

    # Qt's SVG subset can silently omit nested icon viewports. Resolve their
    # finite viewBoxes into ordinary groups, preserving scale and alignment.
    for parent in reversed(list(root.iter())):
        for child in list(parent):
            if _local_name(child) != "svg":
                continue
            viewport = [float(value) for value in re.split(r"[\s,]+", child.get("viewBox", ""))]
            if len(viewport) != 4 or not all(math.isfinite(value) for value in viewport) or min(viewport[2:]) <= 0:
                raise ValueError("Nested diagram SVG has an invalid viewBox.")
            nested_width = _length(child.get("width"), default_font, viewport[2])
            nested_height = _length(child.get("height"), default_font, viewport[3])
            if not all(0 < value <= 32768 for value in (nested_width, nested_height)):
                raise ValueError("Nested diagram SVG has invalid bounds.")
            scale_x, scale_y = nested_width / viewport[2], nested_height / viewport[3]
            alignment = child.get("preserveAspectRatio", "xMidYMid meet")
            offset_x = offset_y = 0.0
            if alignment != "none":
                scale_x = scale_y = max(scale_x, scale_y) if alignment.endswith("slice") else min(scale_x, scale_y)
                offset_x = (nested_width - viewport[2] * scale_x) * (0 if "xMin" in alignment else 1 if "xMax" in alignment else 0.5)
                offset_y = (nested_height - viewport[3] * scale_y) * (0 if "YMin" in alignment else 1 if "YMax" in alignment else 0.5)
            x = _length(child.get("x"), default_font) + offset_x - viewport[0] * scale_x
            y = _length(child.get("y"), default_font) + offset_y - viewport[1] * scale_y
            attributes = {key: value for key, value in child.attrib.items() if key not in {"x", "y", "width", "height", "viewBox", "preserveAspectRatio"}}
            attributes["transform"] = f'{child.get("transform", "")} translate({x:g},{y:g}) scale({scale_x:g},{scale_y:g})'.strip()
            group = ET.Element(f"{{{SVG_NAMESPACE}}}g", attributes)
            group.extend(list(child))
            parent.insert(list(parent).index(child), group)
            parent.remove(child)

    def adapt_text(parent: ET.Element, font_size: float) -> None:
        font_size = _inline_font_size(parent, font_size)
        for child in list(parent):
            child_font = _inline_font_size(child, font_size)
            if _local_name(child) != "text":
                adapt_text(child, font_size)
                continue
            rows = list(child)
            positioned = rows and all(
                _local_name(row) == "tspan" for row in rows
            ) and any(row.get("y") is not None or row.get("dy") is not None for row in rows)
            if not positioned:
                # Resolve text-level relative units as Qt also ignores dy="1em".
                if child.get("dy") is not None:
                    y = _length(child.get("y"), child_font) + _length(child.get("dy"), child_font)
                    child.set("y", str(y))
                    child.attrib.pop("dy", None)
                continue
            if child.text and child.text.strip():
                raise ValueError("Mixed positioned SVG text is not supported by the Qt prototype.")
            group = ET.Element(f"{{{SVG_NAMESPACE}}}g")
            if child.get("transform"):
                group.set("transform", child.get("transform", ""))
            y = _length(child.get("y"), child_font)
            for row in rows:
                row_font = _inline_font_size(row, child_font)
                y = _length(row.get("y"), row_font, y) + _length(row.get("dy"), row_font)
                new_text = ET.SubElement(group, f"{{{SVG_NAMESPACE}}}text", child.attrib)
                new_text.attrib.pop("transform", None)
                new_text.attrib.pop("dy", None)
                new_text.attrib.pop("id", None)
                new_text.set("x", str(_length(row.get("x"), row_font, _length(child.get("x"), child_font))))
                new_text.set("y", str(y))
                row_copy = deepcopy(row)
                for attribute in ("x", "y", "dx", "dy"):
                    row_copy.attrib.pop(attribute, None)
                new_text.append(row_copy)
            index = list(parent).index(child)
            parent.remove(child)
            parent.insert(index, group)

    adapt_text(root, default_font)
    root.set("width", f"{width}px")
    root.set("height", f"{height}px")
    return ET.tostring(root, encoding="unicode"), width, height


def _fit_math_bounds(source: str, width: float, height: float) -> tuple[str, float, float]:
    """Keep TeX overhangs visible when SVG is an isolated native text object.

    MathML smash/lap/raise intentionally preserve their surrounding text metrics
    while painting outside them. A browser permits that overflow; a Qt image
    viewport clips it. Expand only the outer viewport using actual vector bounds.
    """
    from PySide6.QtCore import QRectF
    from PySide6.QtSvg import QSvgRenderer

    root = ET.fromstring(source)
    box = [float(value) for value in root.get("viewBox", "").split()]
    if len(box) != 4 or not all(math.isfinite(value) for value in box) or min(box[2:]) <= 0:
        raise ValueError("Formula SVG has an invalid viewport.")
    group = ET.Element(f"{{{SVG_NAMESPACE}}}g", {"id": "mdplus-math-bounds"})
    group.extend(list(root))
    root[:] = [group]
    renderer = QSvgRenderer(ET.tostring(root, encoding="utf-8"))
    if not renderer.isValid():
        raise ValueError("Qt cannot paint the generated formula SVG.")
    bounds = renderer.boundsOnElement("mdplus-math-bounds")
    current = QRectF(*box)
    # Ignore sub-unit font-path roundoff rather than changing every formula.
    if bounds.isEmpty() or current.adjusted(-0.5, -0.5, 0.5, 0.5).contains(bounds):
        return source, width, height
    bounds = bounds.united(current)
    expanded_width = width * bounds.width() / current.width()
    expanded_height = height * bounds.height() / current.height()
    if not all(math.isfinite(value) and 0 < value <= 32768 for value in (expanded_width, expanded_height)):
        raise ValueError("Formula painted dimensions exceed the preview limit.")
    root.set("viewBox", f"{bounds.x():g} {bounds.y():g} {bounds.width():g} {bounds.height():g}")
    root.set("width", f"{expanded_width:g}px")
    root.set("height", f"{expanded_height:g}px")
    return ET.tostring(root, encoding="unicode"), expanded_width, expanded_height


class Renderer:
    """A bounded shared cache; call render_many from a worker to prewarm it."""

    def __init__(
        self,
        *,
        node_path: str | None = None,
        timeout_seconds: float = 12.0,
        native_timeout_ms: int = 5000,
        cache_entries: int = MAX_CACHE_ENTRIES,
        cache_bytes: int = MAX_CACHE_BYTES,
        theme: str = "light",
        font_family: str = "Microsoft YaHei",
    ) -> None:
        self._node = node_path or node_executable()
        self._worker_path = PROTOTYPE_ROOT / "math-render.cjs"
        self._timeout = timeout_seconds
        self._native_timeout = native_timeout_ms
        self._max_entries = max(0, cache_entries)
        self._max_bytes = max(0, cache_bytes)
        self._cache = OrderedDict()
        self._cache_bytes = 0
        self._closed = False
        self._engine = None
        self._lock = threading.RLock()
        self._worker_launches = 0
        self._native_renders = 0
        self._cache_hits = 0
        self._theme = "dark" if theme == "dark" else "light"
        self._font_family = str(font_family)

    def _invalidate_appearance(self) -> None:
        if self._engine is not None:
            self._engine.close()
            self._engine = None

    def set_theme(self, theme: str) -> bool:
        """Choose the appearance for subsequent render and export requests."""
        with self._lock:
            if self._closed:
                raise RuntimeError("The render service is closed.")
            normalized = "dark" if theme == "dark" else "light"
            if normalized == self._theme:
                return False
            self._theme = normalized
            self._invalidate_appearance()
            return True

    def set_font_family(self, family: str) -> bool:
        with self._lock:
            if self._closed:
                raise RuntimeError("The render service is closed.")
            family = str(family).strip() or "Microsoft YaHei"
            if family == self._font_family:
                return False
            self._font_family = family
            self._invalidate_appearance()
            return True

    def render(self, kind: str, source: str, display: bool = True) -> RenderedMedia:
        return self.render_many([(kind, source, display)])[0]

    def render_for_theme(
        self, kind: str, source: str, display: bool = True, *, theme: str = "light"
    ) -> RenderedMedia:
        """Render a single item for a specific output theme without mutating live editor theme."""
        normalized = "dark" if theme == "dark" else "light"
        return self.render_previews([(kind, source, bool(display))], (normalized, self._font_family))[0]

    @staticmethod
    def _cache_key(key, appearance):
        theme, family = appearance
        return key, theme, family if key[0] == "mermaid" else ""

    def _lookup(self, key, appearance):
        cache_key = self._cache_key(key, appearance)
        if cache_key in self._cache:
            self._cache.move_to_end(cache_key)
            self._cache_hits += 1
            return self._cache[cache_key][0]
        if key[0] == "math":
            dark = appearance[0] == "dark"
            other = self._cache.get((key, "light" if dark else "dark", ""))
            if other and other[0].ink_template:
                asset = other[0]
                svg = asset.ink_template.replace("currentColor", "#e6e9ed" if dark else "#273440")
                tinted = replace(asset, svg=svg)
                self._remember(cache_key, tinted)
                return tinted
        return None

    def cached_preview(self, key, appearance):
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return self._lookup(key, appearance) if appearance else None
        finally:
            self._lock.release()

    def render_previews(self, keys, appearance):
        # A theme click must never wait on a previous theme's Merman engine
        # or MathJax subprocess. Each background batch owns its native engine.
        theme, family = appearance
        with self._lock:
            values = {key: self._lookup(key, appearance) for key in keys}
        missing = [key for key, value in values.items() if value is None]
        if missing:
            with Renderer(node_path=self._node, timeout_seconds=self._timeout,
                          native_timeout_ms=self._native_timeout, cache_entries=0,
                          theme=theme, font_family=family) as worker:
                fresh = worker.render_many(missing)
                with self._lock:
                    self._worker_launches += worker._worker_launches
                    self._native_renders += worker._native_renders
                    for key, value in zip(missing, fresh):
                        values[key] = value
                        self._remember(self._cache_key(key, appearance), value)
        return [values[key] for key in keys]

    def render_many(self, requests: Iterable[tuple[str, str, bool]]) -> list[RenderedMedia]:
        with self._lock:
            if self._closed:
                raise RuntimeError("The render service is closed.")
            keys = [(kind, source, bool(display)) for kind, source, display in requests]
            results: dict[tuple[str, str, bool], RenderedMedia] = {}
            missing: list[tuple[str, str, bool]] = []
            appearance = self._theme, self._font_family
            for key in dict.fromkeys(keys):
                if (cached := self._lookup(key, appearance)) is not None:
                    results[key] = cached
                    continue
                kind, source, _display = key
                if kind not in {"math", "mermaid"}:
                    results[key] = _error(f"Unknown media type: {kind}", "none")
                elif len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
                    results[key] = _error("Source exceeds the prototype preview limit.", kind)
                elif kind == "math" and len(source) > MAX_FORMULA_CHARACTERS:
                    results[key] = _error("Formula exceeds the prototype preview limit.", MATH_ENGINE)
                else:
                    missing.append(key)
            formulae = [key for key in missing if key[0] == "math"]
            for chunk in self._math_chunks(formulae):
                rendered = self._math_batch(chunk)
                results.update(zip(chunk, rendered))
            for key in missing:
                if key[0] == "mermaid":
                    results[key] = self._diagram(key[1])
            for key, value in results.items():
                self._remember(self._cache_key(key, appearance), value)
            return [results[key] for key in keys]

    @staticmethod
    def _math_chunks(keys: list[tuple[str, str, bool]]) -> Iterable[list[tuple[str, str, bool]]]:
        chunk: list[tuple[str, str, bool]] = []
        byte_count = 2
        for key in keys:
            size = len(json.dumps({"source": key[1], "display": key[2]}, ensure_ascii=False).encode("utf-8")) + 2
            if chunk and (byte_count + size > MAX_BATCH_BYTES or len(chunk) == 128):
                yield chunk
                chunk, byte_count = [], 2
            chunk.append(key)
            byte_count += size
        if chunk:
            yield chunk

    def _math_batch(self, keys: list[tuple[str, str, bool]]) -> list[RenderedMedia]:
        try:
            if not self._node:
                raise RuntimeError("Node was not found; install the pinned prototype dependencies.")
            payload = json.dumps(
                [{"source": key[1], "display": key[2]} for key in keys], ensure_ascii=False
            ).encode("utf-8")
            self._worker_launches += 1
            process = subprocess.run(
                [self._node, str(self._worker_path)],
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self._timeout,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if process.returncode:
                raise RuntimeError(process.stderr.decode("utf-8", errors="replace")[:1800])
            if len(process.stdout) > MAX_BATCH_OUTPUT_BYTES:
                raise ValueError("Math worker output exceeds the prototype limit.")
            output = json.loads(process.stdout)
            if not isinstance(output, list) or len(output) != len(keys):
                raise ValueError("The math worker returned an invalid batch.")
            results = []
            for item in output:
                try:
                    if item.get("error"):
                        results.append(_error(item["error"], MATH_ENGINE))
                        continue
                    svg, width, height = item["svg"], float(item["width"]), float(item["height"])
                    if (
                        not isinstance(svg, str)
                        or not svg.startswith("<svg")
                        or len(svg.encode("utf-8")) > MAX_SVG_BYTES
                        or not all(math.isfinite(value) and 0 < value <= 32768 for value in (width, height))
                    ):
                        raise ValueError("The math worker returned invalid SVG dimensions or bytes.")
                    svg, width, height = _fit_math_bounds(svg, width, height)
                    colored = svg.replace("currentColor", "#e6e9ed" if self._theme == "dark" else "#273440")
                    results.append(RenderedMedia(svg=colored, width=width, height=height, engine=MATH_ENGINE, ink_template=svg))
                except (ValueError, KeyError, TypeError, ET.ParseError) as item_error:
                    results.append(_error(item_error, MATH_ENGINE))
            return results
        except subprocess.TimeoutExpired:
            # subprocess.run kills and reaps the finite worker before raising.
            failure = _error(f"Formula rendering exceeded {self._timeout:g} seconds.", MATH_ENGINE, transient=True)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
            failure = _error(error, MATH_ENGINE, transient=True)
        return [failure for _key in keys]

    def _diagram(self, source: str) -> RenderedMedia:
        try:
            from merman import MermanEngine, MermanOperationControl, MermanOperationRequestV4

            if self._engine is None:
                if version("merman") != MERMAN_VERSION:
                    raise RuntimeError(
                        f"The Qt SVG adapter requires the tested merman=={MERMAN_VERSION}."
                    )
                self._engine = MermanEngine(
                    json.dumps(
                        {
                            "version": 4,
                            "site_config": {
                                "startOnLoad": False,
                                "suppressErrorRendering": True,
                                "htmlLabels": True,
                                "fontFamily": self._font_family,
                                "theme": "dark" if self._theme == "dark" else "default",
                                "flowchart": {"htmlLabels": True},
                            },
                            "resources": {
                                "profile": "interactive",
                                "limits": {
                                    "max_source_bytes": MAX_SOURCE_BYTES,
                                    "max_svg_bytes": MAX_SVG_BYTES,
                                    "max_model_items": 4096,
                                    "max_svg_elements": 50000,
                                },
                            },
                        }
                    ),
                    _native_text_services(),
                )
            self._native_renders += 1

            def execute(operation, text):
                return self._engine.execute(
                    MermanOperationRequestV4(
                        operation_id=operation, source=text, uri=None, options_json=None,
                        control=MermanOperationControl(self._native_timeout),
                    )
                ).data.decode("utf-8")

            images = _embedded_image_loader()
            image_nodes = {}
            render_source = source
            if re.search(r"\bimg\s*:", source):
                model = json.loads(execute("semantic-json", source))
                if isinstance(model, dict) and model.get("type") == "flowchart-v2":
                    image_nodes = {
                        node["id"]: node for node in model.get("nodes", [])
                        if isinstance(node, dict) and isinstance(node.get("img"), str)
                        and node["img"].lower().startswith("data:")
                    }
            if image_nodes:
                # Merman's strict SVG sanitizer omits data hrefs, and its
                # browser-free image layout has no natural pixel dimensions.
                # Read semantic identities, supply dimensions in a temporary
                # render input, then bind decoded pixels to those exact nodes.
                # The document/cache key always retains the original source.
                layout = json.loads(execute("layout-json", source))
                config = layout.get("meta", {}).get("effective_config", {})
                wrapping = float(config.get("flowchart", {}).get("wrappingWidth", 120))
                additions = []
                for identifier, node in image_nodes.items():
                    if not re.fullmatch(r"[^\s,;@\[\](){}<>\"'|]+", identifier):
                        raise ValueError("Embedded diagram image has an unsupported node identity.")
                    _url, image = images(node["img"])
                    ratio = image.width() / image.height()
                    image_width = max(
                        wrapping if node.get("label") else 0,
                        float(node.get("assetWidth") or image.width()),
                    )
                    image_height = float(node.get("assetHeight") or image.height())
                    constraint = node.get("constraint") == "on"
                    if constraint:
                        if node.get("assetHeight") is not None:
                            image_width = image_height * ratio
                        else:
                            image_height = image_width / ratio
                    if not all(math.isfinite(value) and 0 < value <= 32768 for value in (image_width, image_height)):
                        raise ValueError("Embedded diagram image dimensions exceed the preview limit.")
                    # With both dimensions present Merman can preserve the
                    # decoded aspect ratio without opening an image resource.
                    additions.append(
                        f'{identifier}@{{ img: "mdplus-native-embedded", w: {image_width:g}, '
                        f'h: {image_height:g}, constraint: "{"on" if constraint else "off"}" }}'
                    )
                render_source += "\n" + "\n".join(additions)
            raw_svg = execute("svg", render_source)
            if image_nodes:
                root = ET.fromstring(raw_svg)
                for group in root.iter():
                    node = image_nodes.get(group.get("data-id", ""))
                    if node is None or group.get("data-et") != "node":
                        continue
                    canonical, _image = images(node["img"])
                    for child in group.iter():
                        if _local_name(child) == "image":
                            child.set("href", canonical)
                raw_svg = ET.tostring(root, encoding="unicode")
            svg, width, height = _qt_svg(raw_svg, self._font_family, embedded_images=images)
            if len(svg.encode("utf-8")) > MAX_SVG_BYTES:
                raise ValueError("Adapted diagram SVG exceeds the prototype output limit.")
            return RenderedMedia(svg=svg, width=width, height=height, engine=DIAGRAM_ENGINE)
        except Exception as error:
            # Render failures are media-local; callers retain the original source.
            message = getattr(error, "message", str(error))
            is_transient = "timeout" in message.lower() or "timed out" in message.lower()
            return _error(message, DIAGRAM_ENGINE, transient=is_transient)

    def _remember(self, cache_key, value: RenderedMedia) -> None:
        if not self._max_entries or self._closed or value.transient or cache_key in self._cache:
            return
        key = cache_key[0]
        byte_count = len(key[1].encode("utf-8")) + len(value.svg.encode("utf-8"))
        byte_count += len((value.ink_template or "").encode("utf-8"))
        byte_count += len((value.error or "").encode("utf-8")) + len(value.png or b"")
        if byte_count > self._max_bytes:
            return
        while self._cache and (
            len(self._cache) >= self._max_entries or self._cache_bytes + byte_count > self._max_bytes
        ):
            _old_key, (_old_value, old_bytes) = self._cache.popitem(last=False)
            self._cache_bytes -= old_bytes
        self._cache[cache_key] = (value, byte_count)
        self._cache_bytes += byte_count

    def diagnostics(self) -> dict[str, object]:
        with self._lock:
            return {
                "closed": self._closed,
                "math_engine": MATH_ENGINE,
                "diagram_engine": DIAGRAM_ENGINE,
                "math_worker_launches": self._worker_launches,
                "native_diagram_renders": self._native_renders,
                "cache_hits": self._cache_hits,
                "cache_entries": len(self._cache),
                "cache_bytes": self._cache_bytes,
                "cache_limit_bytes": self._max_bytes,
                "node_path": self._node,
                "browser_dependency": False,
                "theme": self._theme,
                "font_family": self._font_family,
                "mermaid_styling_parity": "unverified; Qt SVG adapter retains simple CSS selectors",
                "diagram_text_metrics": "Qt HTML wrapping and canvas text runs; Merman SVG fallback",
                "native_timeout": "cooperative deadline; not hard process preemption",
            }

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._cache.clear()
            self._cache_bytes = 0
            if self._engine is not None:
                self._engine.close()
                self._engine = None

    def __enter__(self) -> Renderer:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


RenderService = Renderer
