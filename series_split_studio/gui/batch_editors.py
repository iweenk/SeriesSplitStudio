"""Редактирование шаблонов и проверка исходных границ отдельной серии."""
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QSlider, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..errors import StudioError
from ..exclusions import CATEGORIES, Exclusion, parse_time
from .widgets import Preview, button, check, clock, combo, integer


def select(box, value):
    box.setCurrentIndex(max(0, box.findData(value)))


def path_field(field, label, file_filter=None):
    row = QHBoxLayout()
    row.addWidget(field)

    def choose():
        filename = (QFileDialog.getOpenFileName(field, label, field.text(), file_filter)[0]
                    if file_filter else QFileDialog.getExistingDirectory(field, label, field.text()))
        if filename:
            field.setText(filename)

    row.addWidget(button("Выбрать…", choose))
    return row


class TemplateOptions(QDialog):
    def __init__(self, parent, template):
        super().__init__(parent)
        self.template = template
        self.setWindowTitle("Настройки пакетного шаблона")
        self.name = QLineEdit(template.name)
        self.lower = QLineEdit(template.lower)
        self.pattern = QLineEdit(template.filename)
        self.policy = combo(("Проверять все", "manual"), ("Принимать уверенные", "confident"),
                            ("Оставлять сомнительные в видео", "safe"))
        select(self.policy, template.policy)
        self.short = combo(("Запросить проверку", "review"), ("Пропустить рекламу", "skip"),
                           ("Перенести к концу", "move"))
        select(self.short, template.short_ads)
        self.subtitles = combo(("Распознавать речь", "speech"), ("Встроенная дорожка", "embedded"),
                               ("SRT/ASS каждой серии", "external"), ("Отключить", "off"))
        select(self.subtitles, template.subtitle_source)
        self.encoder = combo(("Автоматически", "auto"), ("NVIDIA NVENC", "h264_nvenc"), ("CPU libx264", "libx264"))
        select(self.encoder, template.controls.get("encoder", "auto"))
        self.device = combo(("Автоматически", "auto"), ("NVIDIA CUDA", "cuda"), ("CPU", "cpu"))
        select(self.device, template.controls.get("device", "auto"))
        self.precision = combo(("Автоматически", "auto"), ("Быстрее · float16", "float16"),
                               ("Меньше VRAM · int8_float16", "int8_float16"))
        select(self.precision, template.controls.get("precision", "auto"))
        self.error = QLabel()
        self.error.setWordWrap(True)
        form = QFormLayout(self)
        for label, field in (("Название", self.name), ("Шаблон имени файла", self.pattern),
                             ("Заставки", self.policy), ("Короткая часть", self.short),
                             ("Субтитры", self.subtitles), ("Распознавание", self.device),
                             ("Точность CUDA", self.precision), ("Кодирование", self.encoder)):
            form.addRow(label, field)
        form.insertRow(1, "Геймплей", path_field(self.lower, "Геймплей", "Видео (*.mp4 *.mkv *.mov *.avi *.webm)"))
        form.addRow(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _save(self):
        try:
            self.result_template = replace(self.template, name=self.name.text(), lower=self.lower.text(),
                                           filename=self.pattern.text(), policy=self.policy.currentData(),
                                           short_ads=self.short.currentData(), subtitle_source=self.subtitles.currentData(),
                                           controls={**self.template.controls, "encoder": self.encoder.currentData(),
                                                     "device": self.device.currentData(),
                                                     "precision": self.precision.currentData()
                                                     if self.device.currentData() != "cpu" else "auto"})
        except StudioError as error:
            self.error.setText(str(error))
        else:
            self.accept()


class EpisodeEditor(QDialog):
    def __init__(self, owner, episode, libraries):
        super().__init__(owner)
        self.item = deepcopy(episode)
        self.setWindowTitle(f"Серия · {Path(episode.path).name}")
        self.resize(850, 680)
        layout = QVBoxLayout(self)
        columns = QHBoxLayout()
        form = QFormLayout()
        self.number = integer(0, 9999, episode.number or 0)
        self.season = integer(0, 999, episode.season or 0)
        self.audio = combo(("По умолчанию", None))
        info = episode.source.get("media", {})
        for track in info.get("audio", []):
            self.audio.addItem(f'{track["index"]} · {track["language"]} {track["title"]}', track["index"])
        self.track = combo(("Первая встроенная", None))
        for track in info.get("subtitles", []):
            self.track.addItem(f'{track["index"]} · {track["language"]} {track["title"]}', track["index"])
        self.subtitles = combo(("По шаблону", ""), ("Распознавать речь", "speech"), ("Встроенная дорожка", "embedded"),
                               ("Внешний SRT/ASS", "external"), ("Отключить", "off"))
        settings = episode.settings
        values = settings.get("controls", {})
        select(self.audio, values.get("audio"))
        select(self.track, settings.get("subtitle_index"))
        select(self.subtitles, settings.get("subtitle_source", ""))
        self.library = combo(("По шаблону", None), ("Без поиска", ""), *libraries)
        select(self.library, values.get("intro_library"))
        self.split = combo(("По шаблону", ""), ("По количеству", "count"), ("По длительности, с", "duration"))
        select(self.split, values.get("split"))
        self.units = integer(1, 9999, values.get("count", 3) if values.get("split") != "duration"
                             else values.get("minutes", 0) * 60 + values.get("seconds", 0))
        self.gameplay = QLineEdit(settings.get("lower", ""))
        self.sidecar = QLineEdit(settings.get("srt", ""))
        self.no_ads = check("Отключить рекламу для серии", settings.get("no_ads", False))
        for label, widget in (("Номер (0 — не выбран)", self.number), ("Сезон (0 — общий)", self.season),
                              ("Аудиодорожка", self.audio), ("Библиотека", self.library),
                              ("Нарезка", self.split), ("Количество / секунды", self.units),
                              ("Субтитры", self.subtitles), ("Встроенная дорожка", self.track)):
            form.addRow(label, widget)
        form.addRow("Геймплей", path_field(self.gameplay, "Геймплей серии", "Видео (*.mp4 *.mkv *.mov *.avi *.webm)"))
        form.addRow("SRT/ASS этой серии", path_field(self.sidecar, "Субтитры серии", "Субтитры (*.srt *.ass)"))
        form.addRow(self.no_ads)
        self.excluded = QPlainTextEdit("\n".join(f"{clock(hit.start)} - {clock(hit.end)} | {hit.category}"
                                                  for hit in episode.exclusions if hit.confirmed and hit.enabled))
        self.initial_intervals = self.excluded.toPlainText()
        self.excluded.setPlaceholderText("ЧЧ:ММ:СС.мс - ЧЧ:ММ:СС.мс | op")
        self.excluded.setMaximumHeight(76)
        form.addRow("Ручные интервалы", self.excluded)
        columns.addLayout(form, 1)
        self.preview = Preview()
        self.preview.image.setText("Выберите совпадение для предварительного просмотра.")
        self.preview.failed.connect(lambda message: self.error.setText(message))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, max(0, round(1000 * Fraction(info.get("duration", 0)))))
        self.slider.sliderMoved.connect(self.preview.seek)
        self.preview.position_changed.connect(self.slider.setValue)
        self.seek_on_load = None
        self.preview.player.mediaStatusChanged.connect(self._seek_loaded)
        view = QVBoxLayout()
        view.addWidget(self.preview, 1)
        view.addWidget(self.slider)
        actions = QHBoxLayout()
        actions.addWidget(button("Начало", lambda: self.play(False)))
        actions.addWidget(button("Конец", lambda: self.play(True)))
        actions.addWidget(button("Пауза", self.preview.player.pause))
        view.addLayout(actions)
        columns.addLayout(view, 1)
        layout.addLayout(columns)
        self.table = owner.make_table(["Тип", "Образец", "Начало", "Конец", "Оценка", "Уверенно", "Решение"])
        self.table.setRowCount(len(episode.candidates))
        self.decisions = []
        for row, hit in enumerate(episode.candidates):
            values = CATEGORIES[hit.category], hit.name, clock(hit.start), clock(hit.end), f"{hit.score:.2f}", "Да" if hit.strong else "Нет"
            for index, value in enumerate(values):
                self.table.setItem(row, index, QTableWidgetItem(value))
            choice = combo(("Проверить", "pending"), ("Исключить", "include"), ("Оставить", "skip"))
            select(choice, "skip" if not hit.enabled else "include" if hit.confirmed else "pending")
            self.decisions.append(choice)
            self.table.setCellWidget(row, 6, choice)
        if episode.candidates:
            self.table.selectRow(0)
        layout.addWidget(self.table)
        self.error = QLabel()
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        layout.addWidget(button("Статус отдельных частей…", self.show_parts))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.finished.connect(lambda _: self.preview.clear())

    def show_parts(self):
        statuses = {"encoding": "Обрабатывается", "verified": "Проверена", "ready": "Готова",
                    "interrupted": "Прервана", "stale": "Устарела", "error": "Ошибка"}
        lines = []
        for item in self.item.plan.get("parts", ()):
            number = str(item["number"])
            record = self.item.parts.get(number, {})
            lines.append(f"{number} · {statuses.get(record.get('state'), 'Ожидает')}")
        box = QMessageBox(QMessageBox.Icon.Information, "Статусы частей", "Сохранённое состояние очереди", parent=self)
        box.setDetailedText("\n".join(lines) or "Нарезка ещё не запланирована.")
        box.exec()

    def _seek_loaded(self, status):
        if self.seek_on_load is not None and status in {QMediaPlayer.MediaStatus.LoadedMedia,
                                                        QMediaPlayer.MediaStatus.BufferedMedia}:
            self.preview.seek(self.seek_on_load)
            self.seek_on_load = None

    def play(self, end):
        row = self.table.currentRow()
        hit = self.item.candidates[row] if row >= 0 else None
        boundary = (hit.end if end else hit.start) if hit else Fraction()
        self.seek_on_load = round(1000 * max(0, boundary - 1))
        self.preview.play_clip(Path(self.item.path), 0, self.slider.maximum() or 86400000)

    def save(self):
        try:
            limits = []
            text = self.excluded.toPlainText()
            if text == self.initial_intervals:
                limits = self.item.exclusions
            else:
                for line in text.splitlines():
                    if not line.strip():
                        continue
                    interval, _, code = line.partition("|")
                    start, end = interval.strip().split(" - ")
                    limits.append(Exclusion(parse_time(start), parse_time(end), code.strip() or "other"))
        except (ValueError, StudioError) as error:
            self.error.setText(f"Проверьте границы и категорию (op, ed, recap, preview, other). {error}")
            return
        values = {"audio": self.audio.currentData()}
        if self.library.currentData() is not None:
            values["intro_library"] = self.library.currentData()
        if self.split.currentData():
            values["split"] = self.split.currentData()
            if values["split"] == "count":
                values["count"] = self.units.value()
            else:
                values["minutes"], values["seconds"] = divmod(self.units.value(), 60)
        settings = {"controls": values, "lower": self.gameplay.text(), "no_ads": self.no_ads.isChecked(),
                    "srt": self.sidecar.text(), "subtitle_index": self.track.currentData()}
        if self.subtitles.currentData():
            settings["subtitle_source"] = self.subtitles.currentData()
        hits = [replace(hit, enabled=box.currentData() != "skip", confirmed=box.currentData() == "include")
                for hit, box in zip(self.item.candidates, self.decisions)]
        edited = (self.item.number != (self.number.value() or None)
                  or self.item.season != (self.season.value() or None) or self.item.settings != settings
                  or self.item.exclusions != limits or self.item.candidates != hits)
        self.result_episode = replace(self.item, number=self.number.value() or None, season=self.season.value() or None,
                                      settings=settings, exclusions=limits, candidates=hits,
                                      status="stale" if edited and self.item.parts else "queued")
        self.accept()
