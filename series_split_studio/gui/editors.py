from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import (
    QColorDialog, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
    QScrollArea, QSlider, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..advertisements import IMAGE_FORMATS, Advertisement, ChromaKey
from ..errors import StudioError
from ..media import probe
from .chroma_preview import ColorSample
from .jobs import Job
from .preview_frames import read_frame
from .widgets import button, check, clock, combo, decimal, integer


class SubtitleTable(QTableWidget):
    edited = Signal()

    def __init__(self):
        super().__init__(0, 3)
        self.setHorizontalHeaderLabels(["Начало", "Конец", "Текст"])
        self.horizontalHeader().setStretchLastSection(True)
        self.setColumnWidth(0, 92)
        self.setColumnWidth(1, 92)
        self.setMinimumHeight(155)
        self.cues = ()
        self.itemChanged.connect(lambda _: self.edited.emit())

    def load(self, cues):
        self.cues = tuple(cues)
        self.blockSignals(True)
        self.setRowCount(len(cues))
        for row, cue in enumerate(cues):
            for column, value in enumerate((clock(cue.start), clock(cue.end), cue.text)):
                cell = QTableWidgetItem(value)
                if column != 2:
                    cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.setItem(row, column, cell)
        self.blockSignals(False)
        self.resizeRowsToContents()

    def snapshot(self):
        cues = []
        for row, cue in enumerate(self.cues):
            text = self.item(row, 2).text().strip()
            if text:
                cues.append(cue if text == cue.text else replace(cue, text=text, words=()))
        return tuple(cues)


class AdvertisementDialog(QDialog):
    def __init__(self, parent, assets, parts, selected_part, at, original=None, *,
                 preview=None, preview_root=None, ffmpeg=""):
        super().__init__(parent)
        self.setWindowTitle("Рекламная вставка")
        self.resize(860, 630)
        self.result_ad = None
        self.preview = preview
        self.ffmpeg = ffmpeg
        self.preview_job = None
        self.close_after_preview = False
        self.preview_root = preview_root
        self.file = combo(*[(Path(path).name, path) for path in assets])
        self.part = combo(("Все части", "all"), *[(f"Часть {part.number}", part.number) for part in parts])
        self.part.setCurrentIndex(max(0, self.part.findData(selected_part)))
        self.mode = combo(("Пауза сюжета", "pause"), ("Полноэкранная вставка", "fullscreen"), ("Баннер", "banner"))
        self.at = decimal(0, 360000, float(at), " с")
        self.duration = decimal(0.001, 360000, 2, " с")
        self.opacity = integer(0, 100, 100, " %")
        self.volume = integer(0, 100, 100, " %")
        self.fade_in = decimal(0, 360000, 0, " с")
        self.fade_out = decimal(0, 360000, 0, " с")
        self.freeze = check("Остановить геймплей")
        self.keep = check("Сохранить текущий субтитр")
        self.short = combo(("Повторить ролик", "loop"), ("Удержать последний кадр", "hold"))
        self.rect = (integer(0, 1078, 180), integer(0, 1918, 240),
                     integer(2, 1080, 720), integer(2, 1920, 480))
        self.placement = QWidget()
        position = QHBoxLayout(self.placement)
        position.setContentsMargins(0, 0, 0, 0)
        for label, field in zip(("X", "Y", "Ш", "В"), self.rect):
            position.addWidget(QLabel(label))
            position.addWidget(field)
        self.placement.setToolTip("Координаты и размеры для кадра 1080 × 1920.")
        self.mode.currentIndexChanged.connect(self._mode_changed)
        self._mode_changed()

        form = QFormLayout()
        for label, field in (
            ("Материал", self.file), ("Назначение", self.part), ("Режим", self.mode),
            ("Начало по сюжету", self.at), ("Длительность", self.duration),
            ("Положение", self.placement), ("Непрозрачность", self.opacity), ("Громкость", self.volume),
            ("Появление", self.fade_in), ("Исчезновение", self.fade_out), ("Короткий материал", self.short),
            ("", self.freeze), ("", self.keep),
        ):
            form.addRow(label, field)
        self._key_controls(form)
        if original:
            self._apply(original)
            self._mode_changed()
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setObjectName("error")
        self.buttons = buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        buttons.accepted.connect(self._submit)
        buttons.rejected.connect(self.reject)
        panel = QWidget()
        panel.setLayout(form)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(panel)

        self.viewer = ColorSample()
        self.viewer.picked.connect(self._pick_color)
        self.source_position = decimal(0, 360000, 0, " с")
        self.file.currentIndexChanged.connect(self._source_changed)
        self.raw_frame = button("Кадр для пипетки", self._source_frame)
        self.composite = button("Кадр с наложением", self._composite_frame, primary=True)
        self.composite.setEnabled(preview is not None)
        source = QHBoxLayout()
        source.addWidget(self.source_position)
        source.addWidget(self.raw_frame)
        self.preview_status = QLabel()
        self.preview_status.setWordWrap(True)
        preview_layout = QVBoxLayout()
        preview_layout.addLayout(source)
        preview_layout.addWidget(self.viewer, 1)
        preview_layout.addWidget(self.composite)
        preview_layout.addWidget(self.preview_status)
        content = QHBoxLayout()
        content.addWidget(scroll, 5)
        content.addLayout(preview_layout, 4)
        layout = QVBoxLayout(self)
        layout.addLayout(content)
        layout.addWidget(self.error)
        layout.addWidget(buttons)
        self._source_changed()

    def _key_controls(self, form):
        self.key_enabled = check("Удалить фон (хромакей)")
        form.addRow("", self.key_enabled)
        key_fields = QFormLayout()
        self.key_color = button("", self._choose_color)
        key_fields.addRow("Цвет фона", self.key_color)
        self.tolerance = self._percent_slider(key_fields, "Допуск цвета", 1)
        self.softness = self._percent_slider(key_fields, "Мягкость краёв", 0)
        self.despill = check("Подавлять зелёные ореолы")
        key_fields.addRow("", self.despill)
        key_fields.addRow("", button("Сбросить хромакей", self._reset_chroma))
        fields = QWidget()
        fields.setLayout(key_fields)
        form.addRow(fields)
        self.key_enabled.toggled.connect(fields.setEnabled)
        fields.setEnabled(False)
        self._apply_chroma(ChromaKey())

    @staticmethod
    def _percent_slider(form, name, minimum):
        slider = QSlider(Qt.Orientation.Horizontal)
        slider.setRange(minimum, 100)
        value = QLabel()
        value.setMinimumWidth(40)
        slider.valueChanged.connect(lambda amount: value.setText(f"{amount}%"))
        row = QHBoxLayout()
        row.addWidget(slider, 1)
        row.addWidget(value)
        form.addRow(name, row)
        return slider

    def _apply_chroma(self, key):
        self.key_enabled.setChecked(key.enabled)
        self._set_color(key.color)
        self.tolerance.setValue(key.tolerance)
        self.softness.setValue(key.softness)
        self.despill.setChecked(key.despill)

    def _reset_chroma(self):
        self._apply_chroma(ChromaKey(enabled=self.key_enabled.isChecked()))

    def _set_color(self, color):
        self.key_color.setText(color)
        self.key_color.setStyleSheet(f"border-left: 16px solid {color};")

    def _choose_color(self):
        color = QColorDialog.getColor(QColor(self.key_color.text()), self, "Цвет удаляемого фона")
        if color.isValid():
            self._set_color(color.name().upper())

    def _pick_color(self, color):
        self._set_color(color)
        self.key_enabled.setChecked(True)
        self.preview_status.setText(f"Выбран цвет {color}. Нажмите «Кадр с наложением» для проверки.")

    def _source_changed(self):
        asset = self.file.currentData()
        self.source_position.setEnabled(bool(asset) and Path(asset).suffix.lower() not in IMAGE_FORMATS)
        self.source_position.setValue(0)
        self.viewer.show_image(QImage(), sampling=False)
        self.preview_status.clear()

    def _source_frame(self):
        asset = self.file.currentData()
        if not asset:
            return
        path = Path(asset)
        still = path.suffix.lower() in IMAGE_FORMATS
        position = 0 if still else self.source_position.value()

        def extract(_, directory):
            stream = "0:v:0" if still else f"0:{probe(path).video_index}"
            return read_frame(path, directory / "source.png", position, stream)

        self._start_preview(extract, sampling=True)

    def _composite_frame(self):
        try:
            render = self.preview(self._advertisement())
        except (StudioError, TypeError, ValueError) as error:
            self.error.setText(str(error))
            return
        self._start_preview(render, sampling=False)

    def _start_preview(self, action, *, sampling):
        if self.preview_job is not None:
            return
        self.error.clear()
        self.preview_status.setText("Формирую кадр…")
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
        self.raw_frame.setEnabled(False)
        self.composite.setEnabled(False)
        self.file.setEnabled(False)
        self.source_position.setEnabled(False)
        self.viewer.show_image(QImage(), sampling=False)

        def render(job):
            with TemporaryDirectory(prefix="chroma-", dir=self.preview_root) as work:
                path = action(job, Path(work))
                image = QImage(str(path))
                if image.isNull():
                    raise StudioError("Кадр не найден. Укажите время внутри рекламного материала.")
                return image

        job = Job(render, self.ffmpeg, self)
        self.preview_job = job

        def finished():
            self.preview_job = None
            self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(True)
            self.raw_frame.setEnabled(True)
            self.composite.setEnabled(self.preview is not None)
            self.file.setEnabled(True)
            self.source_position.setEnabled(Path(self.file.currentData()).suffix.lower() not in IMAGE_FORMATS)
            self.preview_status.clear()
            if job.error:
                self.error.setText(job.error)
            else:
                self.viewer.show_image(job.result, sampling=sampling)
                if sampling:
                    self.preview_status.setText("Щёлкните по фону на кадре, чтобы взять цвет.")
            job.deleteLater()
            if self.close_after_preview:
                self.reject()

        job.finished.connect(finished)
        job.start()

    def reject(self):
        if self.preview_job is not None:
            self.close_after_preview = True
            self.preview_job.cancelled.set()
            return
        super().reject()

    def _apply(self, ad):
        self.file.setCurrentIndex(max(0, self.file.findData(str(ad.file))))
        self.part.setCurrentIndex(max(0, self.part.findData(ad.part)))
        self.mode.setCurrentIndex(self.mode.findData(ad.mode))
        self.short.setCurrentIndex(self.short.findData(ad.short_media))
        self.at.setValue(float(ad.at))
        self.duration.setValue(float(ad.duration))
        self.opacity.setValue(round(ad.opacity * 100))
        self.volume.setValue(round(ad.volume * 100))
        self.fade_in.setValue(float(ad.fade_in))
        self.fade_out.setValue(float(ad.fade_out))
        self.freeze.setChecked(ad.pause_gameplay)
        self.keep.setChecked(ad.keep_subtitles)
        self._apply_chroma(ad.chroma_key)
        if ad.rect:
            for field, value in zip(self.rect, ad.rect):
                field.setValue(value)

    def _mode_changed(self):
        mode = self.mode.currentData()
        self.placement.setEnabled(mode != "fullscreen")
        self.freeze.setEnabled(mode != "banner")
        self.keep.setEnabled(mode == "pause")

    def _advertisement(self):
        mode = self.mode.currentData()
        return Advertisement(
            Path(self.file.currentData()), self.part.currentData(), Fraction(str(self.at.value())),
            Fraction(str(self.duration.value())), mode=mode,
            rect=None if mode == "fullscreen" else tuple(field.value() for field in self.rect),
            opacity=Fraction(self.opacity.value(), 100), volume=Fraction(self.volume.value(), 100),
            fade_in=Fraction(str(self.fade_in.value())), fade_out=Fraction(str(self.fade_out.value())),
            keep_subtitles=mode == "pause" and self.keep.isChecked(),
            pause_gameplay=mode != "banner" and self.freeze.isChecked(), short_media=self.short.currentData(),
            chroma_key=ChromaKey(self.key_enabled.isChecked(), self.key_color.text(),
                                 self.tolerance.value(), self.softness.value(), self.despill.isChecked()),
        )

    def _submit(self):
        try:
            self.result_ad = self._advertisement()
        except (StudioError, TypeError) as error:
            self.error.setText(str(error))
            return
        self.accept()
