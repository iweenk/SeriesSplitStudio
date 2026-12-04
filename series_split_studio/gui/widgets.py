from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QRectF, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QPushButton, QSpinBox, QStackedWidget, QVBoxLayout, QWidget,
)

from ..subtitles import format_time


def clock(seconds):
    return format_time(Fraction(str(seconds)), 3, ".")


def button(text, action=None, *, primary=False):
    widget = QPushButton(text)
    if action is not None:
        widget.clicked.connect(action)
    if primary:
        widget.setProperty("primary", True)
    return widget


def combo(*items):
    widget = QComboBox()
    for title, value in items:
        widget.addItem(title, value)
    return widget


def integer(minimum, maximum, value, suffix=""):
    widget = QSpinBox()
    widget.setRange(minimum, maximum)
    widget.setValue(value)
    widget.setSuffix(suffix)
    widget.setAccelerated(True)
    return widget


def decimal(minimum, maximum, value, suffix=""):
    widget = QDoubleSpinBox()
    widget.setRange(minimum, maximum)
    widget.setDecimals(3)
    widget.setValue(value)
    widget.setSuffix(suffix)
    widget.setSingleStep(0.1)
    return widget


def check(text, checked=False):
    widget = QCheckBox(text)
    widget.setChecked(checked)
    return widget


class Controls:
    def __init__(self):
        self.items = {}

    def add(self, name, widget):
        self.items[name] = widget
        return widget

    def snapshot(self):
        values = {}
        for name, widget in self.items.items():
            if isinstance(widget, QComboBox):
                values[name] = (widget.currentText() if widget.isEditable()
                                and widget.currentText() != widget.itemText(widget.currentIndex()) else widget.currentData())
            elif isinstance(widget, QCheckBox):
                values[name] = widget.isChecked()
            elif isinstance(widget, QLineEdit):
                values[name] = widget.text()
            else:
                values[name] = widget.value()
        return values

    def apply(self, values):
        for name, value in values.items():
            widget = self.items.get(name)
            if widget is None:
                continue
            blocked = widget.blockSignals(True)
            try:
                if isinstance(widget, QComboBox):
                    index = widget.findData(value)
                    if index >= 0:
                        widget.setCurrentIndex(index)
                    elif widget.isEditable() and isinstance(value, str):
                        widget.setEditText(value)
                elif isinstance(widget, QCheckBox) and type(value) is bool:
                    widget.setChecked(value)
                elif isinstance(widget, QLineEdit) and isinstance(value, str):
                    widget.setText(value)
                elif isinstance(widget, (QSpinBox, QDoubleSpinBox)) and type(value) in {int, float}:
                    widget.setValue(value)
            finally:
                widget.blockSignals(blocked)

    def on_change(self, callback, *, exclude=()):
        for name, widget in self.items.items():
            if name in exclude:
                continue
            if isinstance(widget, QComboBox):
                widget.currentIndexChanged.connect(callback)
            elif isinstance(widget, QCheckBox):
                widget.toggled.connect(callback)
            elif isinstance(widget, QLineEdit):
                widget.editingFinished.connect(callback)
            else:
                widget.valueChanged.connect(callback)


class MediaBox(QGroupBox):
    added = Signal(object)
    removed = Signal(str)

    def __init__(self, title, formats, multiple=False):
        super().__init__(title)
        self.setAcceptDrops(True)
        self.multiple = multiple
        self.formats = formats
        self.paths = []
        self.description = QLabel("Файл не выбран")
        self.description.setWordWrap(True)
        self.description.setObjectName("muted")
        self.files = QListWidget()
        self.files.setMaximumHeight(84)
        self.files.currentRowChanged.connect(self._details)
        self.choose = button("Добавить файлы…" if multiple else "Выбрать видео…", self._choose)
        self.remove = button("Удалить", self._remove)
        row = QHBoxLayout()
        row.addWidget(self.choose)
        row.addWidget(self.remove)
        layout = QVBoxLayout(self)
        layout.addLayout(row)
        if multiple:
            layout.addWidget(self.files)
        layout.addWidget(self.description)
        self.set_files({})

    def _choose(self):
        masks = " ".join(f"*{suffix}" for suffix in sorted(self.formats))
        if self.multiple:
            files, _ = QFileDialog.getOpenFileNames(self, self.title(), "", f"Медиа ({masks})")
        else:
            file, _ = QFileDialog.getOpenFileName(self, self.title(), "", f"Видео ({masks})")
            files = [file] if file else []
        if files:
            self.added.emit(files)

    def _remove(self):
        row = self.files.currentRow() if self.multiple else 0
        if 0 <= row < len(self.paths):
            self.removed.emit(self.paths[row])

    def set_files(self, descriptions):
        self.descriptions = descriptions
        self.paths = list(descriptions)
        self.files.clear()
        self.files.addItems([Path(path).name for path in self.paths])
        if self.paths:
            self.files.setCurrentRow(0)
        self._details(0)

    def _details(self, row):
        path = self.paths[row] if 0 <= row < len(self.paths) else ""
        self.description.setText(self.descriptions.get(path, "Файл не выбран"))
        self.description.setToolTip(path)
        self.remove.setEnabled(bool(path))

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if urls and all(url.isLocalFile() and Path(url.toLocalFile()).suffix.lower() in self.formats
                        for url in urls) and (self.multiple or len(urls) == 1):
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.added.emit([url.toLocalFile() for url in event.mimeData().urls()])
        event.acceptProposedAction()


class Preview(QWidget):
    position_changed = Signal(int)
    failed = Signal(str)

    def __init__(self):
        super().__init__()
        self.audio = QAudioOutput(self)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio)
        self.video = QVideoWidget()
        self.video.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        self.player.setVideoOutput(self.video)
        self.player.positionChanged.connect(self._position)
        self.player.errorOccurred.connect(lambda _, text: self.failed.emit(text))
        self.image = QLabel("Выберите часть и нажмите «Кадр»")
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setWordWrap(True)
        self.image.setMinimumSize(160, 180)
        self.stack = QStackedWidget()
        self.stack.setObjectName("monitor")
        self.stack.addWidget(self.image)
        self.stack.addWidget(self.video)
        self.pixmap = QPixmap()
        self.offset = 0
        self.clip_end = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.stack)

    def show_frame(self, path):
        self.clear()
        self.pixmap = QPixmap(str(path))
        self._fit()

    def _fit(self):
        if not self.pixmap.isNull():
            self.image.setPixmap(self.pixmap.scaled(self.image.size(), Qt.AspectRatioMode.KeepAspectRatio,
                                                   Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def play_clip(self, path, start, end):
        self.clear()
        self.offset, self.clip_end = start, end
        self.stack.setCurrentWidget(self.video)
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.play()

    def seek(self, position):
        if self.offset <= position < self.clip_end:
            self.player.setPosition(position - self.offset)
            return True
        self.player.pause()
        return False

    def _position(self, position):
        if self.stack.currentWidget() is self.video and self.clip_end:
            self.position_changed.emit(self.offset + position)

    def clear(self):
        self.clip_end = 0
        self.player.stop()
        self.player.setSource(QUrl())
        self.stack.setCurrentWidget(self.image)
        self.pixmap = QPixmap()
        self.image.setText("Выберите часть и нажмите «Кадр»")


class Timeline(QWidget):
    sought = Signal(int)
    selected_ad = Signal(object)
    LABELS = ("Сюжет", "Геймплей", "Субтитры", "Реклама")

    def __init__(self):
        super().__init__()
        self.plan = None
        self.cues = ()
        self.position = 0
        self.setMinimumHeight(98)
        self.setToolTip("Выбор времени — щелчок по дорожке. Вставки редактируются числовыми полями.")

    @property
    def duration(self):
        return float(Fraction(self.plan.frames, self.plan.fps)) if self.plan else 0.0

    def _scale(self):
        return max(1, self.width() - 112) / max(self.duration, 0.001)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#1b2029"))
        row = self.height() / 4
        scale = self._scale()
        for index, name in enumerate(self.LABELS):
            y = index * row
            painter.setPen(QColor("#c4cedc"))
            painter.drawText(QRectF(8, y, 92, row), Qt.AlignmentFlag.AlignVCenter, name)
            painter.fillRect(QRectF(100, y + 3, self.width() - 112, row - 6), QColor("#2c3442"))

        def bar(start, end, index, color):
            painter.fillRect(QRectF(100 + start * scale, index * row + 4,
                                    max(1, (end - start) * scale), row - 8), QColor(color))

        if self.plan:
            bar(0, self.duration, 0, "#367fd8")
            bar(0, self.duration, 1, "#21867d")
            for cue in self.cues:
                bar(float(cue.start), float(cue.end), 2, "#8573ca")
            for item in self.plan.placements:
                start, end = item.start / self.plan.fps, item.end / self.plan.fps
                bar(start, end, 3, "#e29c58")
                if item.ad.mode != "banner":
                    bar(start, end, 0, "#243f62")
                    if item.ad.pause_gameplay:
                        bar(start, end, 1, "#284743")
            x = round(100 + self.position / 1000 * scale)
            painter.setPen(QColor("#eaf3ff"))
            painter.drawLine(x, 0, x, self.height())

    def mousePressEvent(self, event):
        if not self.plan or event.position().x() < 100:
            return
        position = min(self.duration, (event.position().x() - 100) / self._scale())
        self.sought.emit(round(1000 * position))
        if event.position().y() >= self.height() * 0.75:
            for item in self.plan.placements:
                if item.start <= position * self.plan.fps < item.end:
                    self.selected_ad.emit(item.ad)
                    break
