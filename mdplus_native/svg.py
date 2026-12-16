"""Qt SVG playback for Mermaid's dash animation, unsupported by Qt's CSS engine."""

from __future__ import annotations

import math
import re
from time import monotonic
from xml.etree import ElementTree as ET

from PySide6.QtCore import QByteArray, Qt, QTimer
from PySide6.QtGui import QImage, QPainter
from PySide6.QtSvg import QSvgRenderer


_KEYFRAMES = re.compile(r"@(?:-webkit-)?keyframes\s+([-\w]+)\s*(\{(?:[^{}]|\{[^{}]*\})*\})")
_ANIMATION = re.compile(r"(?:^|;)\s*animation\s*:\s*([-\w]+)\s+([0-9.]+)(ms|s)\s+linear\s+infinite")
_OFFSET = re.compile(r"(?:^|;)\s*stroke-dashoffset\s*:\s*([-+0-9.eE]+)")
_CLASSES = ("edge-animation-fast", "edge-animation-slow")


def _dash_template(source):
    """Prepare only Mermaid's named linear dash animations; leave other SVG alone."""
    if not any(name in source for name in _CLASSES):
        return None
    root = ET.fromstring(source)
    styles = [element for element in root.iter() if element.tag.endswith("}style")]
    css = "\n".join(element.text or "" for element in styles)
    keyframes = {match[1]: match[2] for match in _KEYFRAMES.finditer(css)}
    animations = {}
    for selectors, declarations in re.findall(r"([^{}]+)\{([^{}]*)\}", _KEYFRAMES.sub("", css)):
        timing = _ANIMATION.search(declarations)
        offset = _OFFSET.search(declarations)
        if timing is None or offset is None:
            continue
        finish = re.search(r"(?:to|100%)\s*\{([^{}]*)\}", keyframes.get(timing[1], ""))
        final_offset = _OFFSET.search(finish[1]) if finish else None
        if final_offset is None:
            continue
        seconds = float(timing[2]) / (1000 if timing[3] == "ms" else 1)
        start, end = float(offset[1]), float(final_offset[1])
        if not all(math.isfinite(value) for value in (seconds, start, end)) or seconds <= 0:
            continue
        for name in _CLASSES:
            if re.search(r"\." + re.escape(name) + r"(?![-\w])", selectors):
                animations[name] = (seconds, start, end)
    if not animations:
        return None
    targets = []
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "path":
            continue
        names = element.get("class", "").split()
        name = next((value for value in reversed(names) if value in animations), None)
        if name is None:
            continue
        index = len(targets)
        # Animation time never changes geometry or any document/source content.
        token = f"MDPLUS_DASH_OFFSET_{index}_END"
        declarations = [part.strip() for part in element.get("style", "").split(";") if part.strip()]
        declarations.extend(("animation:none", f"stroke-dashoffset:{token}"))
        element.set("style", ";".join(declarations))
        targets.append((token, *animations[name]))
    if not targets:
        return None
    # Each frame supplies one inline offset per path. Remove the emulated CSS
    # declarations so the original offset cannot compete with that value.
    for style in styles:
        preserved = []

        def preserve(match):
            preserved.append(match[0])
            return f"MDPLUS_KEYFRAME_{len(preserved) - 1}_END"

        def strip_emulated(match):
            selectors, declarations = match[1], match[2]
            if not any(re.search(r"\." + re.escape(name) + r"(?![-\w])", selectors) for name in animations):
                return match[0]
            declarations = re.sub(r"(^|;)\s*(?:animation|stroke-dashoffset)\s*:[^;]*", r"\1", declarations)
            return selectors + "{" + declarations + "}"

        text = _KEYFRAMES.sub(preserve, style.text or "")
        text = re.sub(r"([^{}]+)\{([^{}]*)\}", strip_emulated, text)
        for index, keyframe in enumerate(preserved):
            text = text.replace(f"MDPLUS_KEYFRAME_{index}_END", keyframe)
        style.text = text
    return ET.tostring(root, encoding="unicode"), targets


class NativeSvgRenderer(QSvgRenderer):
    """A bounded single-frame SVG renderer; hidden/frozen views have no timer."""

    def __init__(self, source, parent=None):
        text = bytes(source).decode("utf-8") if not isinstance(source, str) else source
        self._dash = _dash_template(text)
        self._playing = False
        self._elapsed = 0.0
        self._started = 0.0
        initial = self._frame(0) if self._dash else text
        # Initialize Qt with the first frame before installing the playback timer.
        super().__init__(QByteArray(initial.encode("utf-8")), parent)
        self._clock = QTimer(self)
        self._clock.setInterval(42)  # 24 FPS; hidden editors/viewers pause playback.
        self._clock.timeout.connect(self._advance)
        if self._dash:
            super().setAnimationEnabled(False)

    def _frame(self, elapsed):
        template, targets = self._dash
        for token, seconds, start, end in targets:
            value = start + (end - start) * ((elapsed % seconds) / seconds)
            template = template.replace(token, f"{value:.5f}")
        return template

    def _advance(self):
        if self._playing:
            elapsed = self._elapsed + monotonic() - self._started
            self.load(QByteArray(self._frame(elapsed).encode("utf-8")))
            super().setAnimationEnabled(False)

    def animated(self):
        return bool(self._dash) or super().animated()

    def isAnimationEnabled(self):  # noqa: N802
        return self._playing if self._dash else super().isAnimationEnabled()

    def setAnimationEnabled(self, enabled):  # noqa: N802
        if not self._dash:
            return super().setAnimationEnabled(enabled)
        enabled = bool(enabled)
        if enabled == self._playing:
            return
        if enabled:
            self._started = monotonic()
            self._playing = True
            self._clock.start()
        else:
            self._elapsed += monotonic() - self._started
            self._playing = False
            self._clock.stop()


def clipboard_diagram_image(source: str, width: float, height: float) -> QImage:
    """Paint a still frame with local fonts before Office interprets SVG strokes."""
    # Keep small diagrams sharp at 2x; cap both long edges and total RGBA storage (16 MiB).
    scale = min(2.0, 4096 / max(width, height), math.sqrt((2048 ** 2) / width / height))
    image = QImage(max(1, int(width * scale)), max(1, int(height * scale)), QImage.Format.Format_ARGB32_Premultiplied)
    if image.isNull():
        raise ValueError("无法创建剪贴板流程图")
    renderer = NativeSvgRenderer(source)
    renderer.setAnimationEnabled(False)
    if not renderer.isValid():
        raise ValueError("无法绘制剪贴板流程图")
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        renderer.render(painter)
    return image
