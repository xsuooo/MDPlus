"""Small native dialogs with explicit decisions and localized controls."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStyle,
    QVBoxLayout,
)

from .host import size_dialog


class SaveDecision:
    SAVE = "save"
    DISCARD = "discard"
    CANCEL = "cancel"


class SaveChangesDialog(QDialog):
    def __init__(self, document_title: str, detail: str, parent=None):
        super().__init__(parent)
        self.setObjectName("saveChangesDialog")
        self.setWindowTitle("保存此文稿的修改？")
        self.setModal(True)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        if parent is not None and parent.styleSheet():
            self.setStyleSheet(parent.styleSheet())
        size_dialog(self, 430, 182)
        self._decision = SaveDecision.CANCEL

        content = QHBoxLayout()
        content.setContentsMargins(22, 18, 22, 8)
        content.setSpacing(14)
        icon = QLabel()
        icon.setObjectName("saveIcon")
        icon.setPixmap(self.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning).pixmap(QSize(30, 30)))
        icon.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        content.addWidget(icon, 0, Qt.AlignmentFlag.AlignTop)

        message_column = QVBoxLayout()
        message_column.setContentsMargins(0, 0, 0, 0)
        message_column.setSpacing(6)
        title = QLabel(f"「{document_title}」有尚未保存的修改。")
        title.setObjectName("saveTitle")
        title.setWordWrap(True)
        message_column.addWidget(title)
        explanation = QLabel(detail or "保存会写入当前文稿；不保存将丢弃本次修改。")
        explanation.setObjectName("saveMessage")
        explanation.setWordWrap(True)
        message_column.addWidget(explanation)
        content.addLayout(message_column, 1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 12)
        layout.setSpacing(8)
        layout.addLayout(content, 1)

        actions = QHBoxLayout()
        actions.setContentsMargins(22, 0, 22, 0)
        actions.setSpacing(8)
        actions.addStretch(1)
        self.save_button = QPushButton("保存")
        self.save_button.setObjectName("savePrimary")
        self.save_button.setAccessibleName("保存文稿")
        self.discard_button = QPushButton("不保存")
        self.discard_button.setObjectName("saveDiscard")
        self.discard_button.setAccessibleName("放弃修改")
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setObjectName("saveCancel")
        self.cancel_button.setAccessibleName("取消关闭")
        for button in (self.save_button, self.discard_button, self.cancel_button):
            button.setMinimumWidth(78)
            actions.addWidget(button)
        layout.addLayout(actions)

        self.save_button.clicked.connect(lambda: self._finish(SaveDecision.SAVE))
        self.discard_button.clicked.connect(lambda: self._finish(SaveDecision.DISCARD))
        self.cancel_button.clicked.connect(lambda: self._finish(SaveDecision.CANCEL))
        self.cancel_button.setDefault(True)
        self.cancel_button.setFocus()

    def _finish(self, decision: str):
        self._decision = decision
        self.accept()

    def reject(self):
        self._decision = SaveDecision.CANCEL
        super().reject()

    @property
    def decision(self) -> str:
        return self._decision

    @classmethod
    def ask(cls, document_title: str, detail: str, parent=None) -> str:
        dialog = cls(document_title, detail, parent)
        dialog.exec()
        decision = dialog.decision
        dialog.deleteLater()
        return decision
