"""Run the actual native rendering corpus and write inspectable PNG/SVG evidence."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from xml.etree import ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

from mdplus_native.rendering import Renderer


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    arguments.output.mkdir(parents=True, exist_ok=True)
    application = QApplication.instance() or QApplication([])
    system_font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/msyh.ttc"
    if system_font.exists():
        QFontDatabase.addApplicationFont(str(system_font))
    corpus = json.loads((Path(__file__).parent / "fixtures/rendering-corpus.json").read_text(encoding="utf-8"))
    evidence = {"baseline": corpus["baseline"], "results": []}
    with Renderer() as renderer:
        for group, kind in (("diagrams", "mermaid"), ("formulae", "math")):
            for case in corpus[group]:
                result = renderer.render(kind, case["source"], case.get("display", True))
                entry = {"id": case["id"], "kind": kind, "error": result.error, "width": result.width, "height": result.height}
                if not result.error:
                    svg = QSvgRenderer(result.svg.encode("utf-8"))
                    entry["qt_valid"] = svg.isValid()
                    size = svg.defaultSize()
                    if max(size.width(), size.height()) > 1600:
                        size.scale(1600, 1600, Qt.AspectRatioMode.KeepAspectRatio)
                    image = QImage(size, QImage.Format.Format_ARGB32)
                    image.fill(Qt.GlobalColor.white)
                    painter = QPainter(image)
                    svg.render(painter)
                    painter.end()
                    entry["visible_pixels"] = sum(
                        image.pixelColor(x, y).lightness() < 240
                        for y in range(0, image.height(), 3)
                        for x in range(0, image.width(), 3)
                    )
                    entry["text"] = "".join(
                        element.text or "" for element in ET.fromstring(result.svg).iter()
                        if element.tag.endswith("}text") or element.tag.endswith("}tspan")
                    )
                    (arguments.output / f"{kind}-{case['id']}.svg").write_text(result.svg, encoding="utf-8")
                    image.save(str(arguments.output / f"{kind}-{case['id']}.png"), "PNG")
                evidence["results"].append(entry)
                print(f"{kind}/{case['id']}: {result.error or 'rendered'}", flush=True)
        evidence["diagnostics"] = renderer.diagnostics()
    evidence["passed"] = sum(
        not entry["error"] and entry.get("qt_valid") and entry.get("visible_pixels", 0) > 0
        for entry in evidence["results"]
    )
    evidence["total"] = len(evidence["results"])
    (arguments.output / "results.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{evidence['passed']}/{evidence['total']} rendered and painted; inspect labels/layout separately.")
    del application
    return 0 if evidence["passed"] == evidence["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
