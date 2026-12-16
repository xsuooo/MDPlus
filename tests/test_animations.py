"""Real Qt CSS playback, paused hidden views and portable animated export."""

import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QImage, QPainter, QTextCursor
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from mdplus_native.document import SpecialNode
from mdplus_native.editor import RichEditor
from mdplus_native.exporting import freeze_export, render_html


ANIMATED_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" id="diagram" width="240" height="50" viewBox="0 0 240 50">'
    '<style>@keyframes dash{to{stroke-dashoffset:0;}}'
    '#diagram .edge-animation-fast{stroke-dasharray:9,5;stroke-dashoffset:60;animation:dash 1s linear infinite;}</style>'
    '<path class="edge-animation-fast" d="M10 25L230 25" fill="none" stroke="#1642d5" stroke-width="6"/></svg>'
)


class AnimatedRenderer:
    def render(self, *_args, **_kwargs):
        return {"svg": ANIMATED_SVG, "width": 240, "height": 50, "error": None}


class PaintCountingEditor(RichEditor):
    paints = 0

    def paintEvent(self, event):  # noqa: N802
        self.paints += 1
        super().paintEvent(event)


class AnimationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.editor = PaintCountingEditor(renderer=AnimatedRenderer())
        self.editor.resize(600, 350)
        self.editor.set_markdown("```mermaid\nflowchart LR\n A-->B\n```\n")
        self.editor.show()
        self.application.processEvents()
        self.node = SpecialNode("mermaid", self.editor.special_nodes()[0]["source"], True)

    def tearDown(self):
        if self.editor._media_viewer is not None:
            self.editor._media_viewer.close()
        self.editor.close()
        self.editor.deleteLater()
        self.application.processEvents()

    @staticmethod
    def pixels(renderer):
        image = QImage(240, 50, QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.white)
        painter = QPainter(image)
        renderer.render(painter)
        painter.end()
        return image

    def test_native_frames_change_pixels_and_repaint_the_visible_editor(self):
        media = self.editor.object_renderer.media(self.node)
        self.assertTrue(media.renderer.animated())
        self.assertTrue(media.renderer.isAnimationEnabled())
        signal = QSignalSpy(media.renderer.repaintNeeded)
        before = self.pixels(media.renderer)
        paints = self.editor.paints
        QTest.qWait(180)
        self.assertGreater(signal.count(), 1)
        self.assertGreater(self.editor.paints, paints)
        self.assertNotEqual(before, self.pixels(media.renderer))

    def test_hidden_and_removed_diagrams_pause_and_undo_resumes(self):
        media = self.editor.object_renderer.media(self.node)
        self.editor.hide()
        self.assertFalse(media.renderer.isAnimationEnabled())
        self.editor.show()
        self.application.processEvents()
        self.assertTrue(media.renderer.isAnimationEnabled())
        cursor = self.editor.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.insertText("ordinary text")
        self.application.processEvents()
        self.assertFalse(media.renderer.isAnimationEnabled())
        self.editor.undo()
        self.application.processEvents()
        self.assertTrue(media.renderer.isAnimationEnabled())

    def test_viewer_keeps_vectors_and_pauses_when_hidden(self):
        self.assertTrue(self.editor.preview_special(self.editor.special_nodes()[0]["position"]))
        self.application.processEvents()
        viewer = self.editor._media_viewer
        self.assertIsNotNone(viewer.label.renderer)
        self.assertTrue(viewer.label.renderer.animated())
        self.assertTrue(viewer.label.renderer.isAnimationEnabled())
        viewer.hide()
        self.assertFalse(viewer.label.renderer.isAnimationEnabled())
        viewer.show()
        self.application.processEvents()
        self.assertTrue(viewer.label.renderer.isAnimationEnabled())

    def test_pdf_snapshot_has_no_animation_timer_or_changing_frame(self):
        with freeze_export(self.editor) as snapshot:
            media = snapshot.handler.media(self.node)
            self.assertTrue(media.renderer.animated())
            self.assertFalse(media.renderer.isAnimationEnabled())
            signal = QSignalSpy(media.renderer.repaintNeeded)
            before = self.pixels(media.renderer)
            QTest.qWait(120)
            self.assertEqual(signal.count(), 0)
            self.assertEqual(before, self.pixels(media.renderer))

    def test_clearing_cached_diagrams_stops_and_releases_their_renderers(self):
        media = self.editor.object_renderer.media(self.node)
        renderer = media.renderer
        signal = QSignalSpy(renderer.repaintNeeded)
        self.editor.set_markdown("replacement text")
        self.assertFalse(renderer.isAnimationEnabled())
        QTest.qWait(100)
        self.assertEqual(signal.count(), 0)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertFalse(isValid(renderer))

    def test_exporting_an_uncommitted_diagram_draft_does_not_start_a_hidden_timer(self):
        draft = SpecialNode("mermaid", "flowchart LR\n C-->D\n", True)
        self.editor._special_draft = (self.editor.special_nodes()[0]["position"], draft)
        try:
            with freeze_export(self.editor) as snapshot:
                self.assertFalse(snapshot.handler.media(draft).renderer.isAnimationEnabled())
            self.application.processEvents()
            cached = self.editor.object_renderer.media(draft)
            signal = QSignalSpy(cached.renderer.repaintNeeded)
            self.assertFalse(cached.renderer.isAnimationEnabled())
            QTest.qWait(100)
            self.assertEqual(signal.count(), 0)
            self.assertTrue(self.editor.object_renderer.media(self.node).renderer.isAnimationEnabled())
        finally:
            self.editor._special_draft = None

    def test_real_merman_animated_edge_changes_pixels_without_changing_source(self):
        from mdplus_native.rendering import Renderer

        source = "```mermaid\nflowchart LR\n A e1@--> B\n e1@{ animate: true }\n```\n"
        with Renderer() as service:
            self.editor.object_renderer.renderer = service
            self.editor.set_markdown(source)
            self.application.processEvents()
            node = SpecialNode("mermaid", self.editor.special_nodes()[0]["source"], True)
            media = self.editor.object_renderer.media(node)
            self.assertIsNone(media.error)
            self.assertTrue(media.renderer.animated())
            self.assertTrue(media.renderer.isAnimationEnabled())
            before = self.pixels(media.renderer)
            QTest.qWait(180)
            self.assertNotEqual(before, self.pixels(media.renderer))
            self.assertEqual(self.editor.markdown(), source)

    def test_html_keeps_independent_animation_names_for_two_diagrams(self):
        self.editor.set_markdown(
            "```mermaid\nflowchart LR\n A-->B\n```\n\n"
            "```mermaid\nflowchart LR\n C-->D\n```\n"
        )
        with patch("mdplus_native.exporting._embed_fonts", return_value=("", "")):
            content = render_html(self.editor)
        objects = re.findall(
            r'<span id="(mdplus-export-media-\d+)" class="mdplus-media">(<svg.*?</svg>)</span>',
            content, re.S,
        )
        self.assertEqual(len(objects), 2)
        for scope, source in objects:
            root = ET.fromstring(source)
            css = "".join(element.text or "" for element in root.iter() if element.tag.endswith("}style"))
            self.assertIn(f"@keyframes {scope}-animation-dash", css)
            self.assertIn(f"animation:{scope}-animation-dash 1s linear infinite", css)
            self.assertIn("to{stroke-dashoffset:0;}", css)
            self.assertNotIn(f"#{scope} from", css)


if __name__ == "__main__":
    unittest.main()
