from dataclasses import replace
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..advertisements import Advertisement
from ..errors import StudioError
from .widgets import check, clock, combo, decimal, integer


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
    def __init__(self, parent, assets, parts, selected_part, at, original=None):
        super().__init__(parent)
        self.setWindowTitle("Рекламная вставка")
        self.setMinimumWidth(420)
        self.result_ad = None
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
        if original:
            self._apply(original)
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
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setObjectName("error")
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("Сохранить")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Отмена")
        buttons.accepted.connect(self._submit)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.error)
        layout.addWidget(buttons)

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
        if ad.rect:
            for field, value in zip(self.rect, ad.rect):
                field.setValue(value)

    def _mode_changed(self):
        mode = self.mode.currentData()
        self.placement.setEnabled(mode != "fullscreen")
        self.freeze.setEnabled(mode != "banner")
        self.keep.setEnabled(mode == "pause")

    def _submit(self):
        mode = self.mode.currentData()
        try:
            self.result_ad = Advertisement(
                Path(self.file.currentData()), self.part.currentData(), Fraction(str(self.at.value())),
                Fraction(str(self.duration.value())), mode=mode,
                rect=None if mode == "fullscreen" else tuple(field.value() for field in self.rect),
                opacity=Fraction(self.opacity.value(), 100), volume=Fraction(self.volume.value(), 100),
                fade_in=Fraction(str(self.fade_in.value())), fade_out=Fraction(str(self.fade_out.value())),
                keep_subtitles=mode == "pause" and self.keep.isChecked(),
                pause_gameplay=mode != "banner" and self.freeze.isChecked(), short_media=self.short.currentData(),
            )
        except (StudioError, TypeError) as error:
            self.error.setText(str(error))
            return
        self.accept()
