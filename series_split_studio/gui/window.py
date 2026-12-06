import json
from bisect import bisect_left, bisect_right
import logging
import re
import tempfile
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QSettings, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QImageReader
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QLabel, QMainWindow, QMessageBox,
    QProgressBar, QSlider, QSplitter, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..advertisements import IMAGE_FORMATS, AdvertisementProject, plan_advertisements
from ..errors import StudioError
from ..exclusions import CleanTimeline, clean_timeline, snap_interval
from ..export import export_part, export_srt, nvidia_encoder_available, output_paths
from ..media import frame_times, probe
from ..speech import SpeechOptions, transcribe
from ..subtitles import import_file, import_track
from . import panels
from .batch_panel import BatchPanel
from .editors import AdvertisementDialog
from .exclusion_panel import ExclusionPanel
from .jobs import Job
from .preview_frames import read_frame, render_clean, render_frame
from .project import (
    Project, export_options, gameplay_offsets, load_project, local_subtitles, save_project,
    story_time, subtitle_style,
)
from .widgets import Controls, Preview, Timeline, button, clock, combo, decimal

LOGGER = logging.getLogger("series_split_studio")
LEGACY_SPEECH = "Субтитры созданы в старой сборке из склеенного звука. Нажмите «Создать субтитры», чтобы восстановить возможные пропуски на стыках."


class StudioWindow(QMainWindow):
    job_completed = Signal(str, bool)
    progress_reported = Signal(int, str)

    def __init__(self, settings: QSettings, data_folder: Path):
        super().__init__()
        self.settings = settings
        self.data_folder = data_folder
        self.project = Project()
        self.project_path = None
        self.controls = Controls()
        self.main_media = self.lower_media = self.source_frames = None
        self.lower_duration = self.lower_last_frame = None
        self.asset_descriptions = {}
        self.parts = []
        self.plans = {}
        self.plan_error = ""
        self.results = {}
        self.position_ms = 0
        self.source_position = Fraction(0)
        self.clean = None
        self._clean_key = None
        self.job = None
        self.close_after_job = False
        self.preview_folder = tempfile.TemporaryDirectory(prefix="preview-", dir=data_folder)
        self.preview_files = []
        self.setWindowTitle("Series Split Studio")
        self.setMinimumSize(900, 550)
        self.resize(1240, 900)
        self._build()
        self.defaults = self.controls.snapshot()
        try:
            saved = json.loads(self.settings.value("controls", "{}"))
            saved.pop("limit", None)  # Лимит относится к проекту, включая старые записи QSettings.
            self.controls.apply(saved)
        except (ValueError, TypeError, AttributeError):
            LOGGER.warning("Не удалось прочитать пользовательские настройки")
        if geometry := self.settings.value("geometry"):
            self.restoreGeometry(geometry)
        self.controls.on_change(self._settings_changed, exclude=("audio",))
        self.audio.currentIndexChanged.connect(self._settings_changed)
        self.subtitle_table.edited.connect(self._settings_changed)
        self._update_plan()

    def make_table(self, labels):
        table = QTableWidget(0, len(labels))
        table.setHorizontalHeaderLabels(labels)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.verticalHeader().hide()
        table.horizontalHeader().setStretchLastSection(True)
        table.setAlternatingRowColors(True)
        return table

    @staticmethod
    def _heading(text):
        label = QLabel(text)
        label.setObjectName("section")
        return label

    def _build(self):
        title = QLabel("Series Split Studio")
        title.setObjectName("title")
        header = QHBoxLayout()
        header.addWidget(title)
        header.addStretch()
        for text, action in (("Новый проект", self.new_project), ("Открыть…", self.choose_project),
                             ("Сохранить…", self.choose_save_project), ("Журнал", self.open_log)):
            header.addWidget(button(text, action))
        self.header_widget = QWidget()
        self.header_widget.setLayout(header)

        self.tabs = QTabWidget()
        self.tabs.setMinimumWidth(390)
        for name, factory in (
            ("Материалы", panels.media_panel), ("Монтаж", panels.montage_panel),
            ("Субтитры", panels.subtitles_panel), ("Реклама", panels.ads_panel), ("Экспорт", panels.export_panel),
        ):
            self.tabs.addTab(factory(self), name)

        self.intros = ExclusionPanel(self)
        self.tabs.addTab(panels.scroll(self.intros), "Заставки")
        self.batch = BatchPanel(self)
        self.batch_tab = self.tabs.addTab(panels.scroll(self.batch), "Очередь")

        self.preview = Preview()
        self.preview.position_changed.connect(self._playback_position)
        self.preview.failed.connect(lambda error: self.show_error(f"Воспроизведение: {error}"))
        self.part_choice = combo()
        self.part_choice.setMinimumWidth(125)
        self.part_choice.currentIndexChanged.connect(self._part_changed)
        self.frame_button = button("Кадр", lambda: self.preview_at(still=True))
        self.play_button = button("Воспроизвести", self.play, primary=True)
        self.pause_button = button("Пауза", self.preview.player.pause)
        playback = QHBoxLayout()
        self.view_mode = combo(("Итоговая часть", "part"), ("Исходная серия", "source"),
                               ("Очищенный сюжет", "clean"))
        self.view_mode.currentIndexChanged.connect(self._view_changed)
        playback.addWidget(self.view_mode)
        playback.addWidget(self.part_choice)
        playback.addStretch()
        for child in (self.frame_button, self.play_button, self.pause_button):
            playback.addWidget(child)
        self.position_slider = QSlider(Qt.Orientation.Horizontal)
        self.position_slider.setRange(0, 0)
        self.position_slider.valueChanged.connect(self.seek)
        self.position_box = decimal(0, 0, 0, " с")
        self.position_box.editingFinished.connect(lambda: self.seek(round(self.position_box.value() * 1000)))
        self.time_label = QLabel("00:00:00.000 / 00:00:00.000")
        timing = QHBoxLayout()
        timing.addWidget(self.position_box)
        timing.addWidget(self.position_slider, 1)
        timing.addWidget(self.time_label)

        monitor = QWidget()
        layout = QVBoxLayout(monitor)
        layout.setContentsMargins(2, 0, 0, 0)
        layout.addWidget(self._heading("Предпросмотр"))
        layout.addWidget(self.preview, 1)
        layout.addLayout(playback)
        layout.addLayout(timing)
        self.monitor = monitor

        top = QSplitter(Qt.Orientation.Horizontal)
        top.addWidget(self.tabs)
        top.addWidget(monitor)
        top.setSizes([470, 730])
        top.setStretchFactor(1, 1)

        self.part_table = self.make_table(["Часть", "Начало", "Конец", "Сюжет, с", "Итог, с", "Реклама", "Статус"])
        self.part_table.itemSelectionChanged.connect(self._table_selection)
        for index, width in enumerate((52, 98, 98, 76, 65, 66)):
            self.part_table.setColumnWidth(index, width)
        self.timeline = Timeline()
        self.timeline.sought.connect(self._seek_part)
        self.timeline.selected_ad.connect(self._select_ad)
        bottom = QSplitter(Qt.Orientation.Horizontal)
        for name, widget in (("Части", self.part_table), ("Временная шкала", self.timeline)):
            pane = QWidget()
            layout = QVBoxLayout(pane)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(self._heading(name))
            layout.addWidget(widget)
            bottom.addWidget(pane)
        bottom.setSizes([680, 520])

        workspace = QSplitter(Qt.Orientation.Vertical)
        workspace.addWidget(top)
        workspace.addWidget(bottom)
        workspace.setSizes([620, 160])
        workspace.setStretchFactor(0, 1)

        self.status = QLabel("Добавьте основное и дополнительное видео.")
        self.status.setObjectName("muted")
        self.status.setWordWrap(True)
        self.speed = QLabel("")
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setMinimumWidth(155)
        self.export_all_button = button("Экспортировать все", lambda: self.start_export(True), primary=True)
        self.export_one_button = button("Выбранная часть", lambda: self.start_export(False))
        self.cancel_button = button("Отменить", self.cancel)
        self.cancel_button.setEnabled(False)
        self.folder_button = button("Папка результатов", self.open_results)
        actions = QHBoxLayout()
        actions.addWidget(self.status, 1)
        actions.addWidget(self.speed)
        actions.addWidget(self.progress)
        for item in (self.cancel_button, self.folder_button, self.export_one_button, self.export_all_button):
            actions.addWidget(item)
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(14, 11, 14, 11)
        layout.addWidget(self.header_widget)
        layout.addWidget(workspace, 1)
        layout.addLayout(actions)
        self.setCentralWidget(central)
        self.tabs.currentChanged.connect(lambda index: self._tab_changed(index, bottom))

    def _tab_changed(self, index, bottom):
        single = index != self.batch_tab
        for widget in (self.monitor, bottom, self.folder_button, self.export_all_button, self.export_one_button):
            widget.setVisible(single)
        if not single:
            self.preview.player.pause()
            self.batch.refresh_templates()

    def _values(self):
        return self.controls.snapshot()

    def _set_status(self, message):
        self.status.setText(message)
        self.status.setToolTip(message)

    def show_error(self, message):
        LOGGER.error(message)
        self._set_status(message)

    def _settings_changed(self, *_):
        self.preview.clear()
        self._update_plan()

    def _store_settings(self):
        values = self._values()
        # Индекс аудио относится к конкретному исходнику проекта.
        values.pop("audio", None)
        values.pop("limit", None)
        self.settings.setValue("controls", json.dumps(values, ensure_ascii=False))
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.sync()

    def _start_job(self, name, action, done):
        if self.job is not None:
            return False
        self._set_status(name)
        self.progress.setRange(0, 0)
        self.speed.clear()
        self.job = Job(action, self._values()["ffmpeg"].strip(), self)
        self.job.message.connect(self._job_message)
        self.job.update_progress.connect(self._progress)
        self.job.part_state.connect(self._part_state)
        self.job.finished.connect(lambda: self._job_finished(name, done))
        self._enable()
        self.job.start()
        return True

    def _job_message(self, message):
        self._set_status(message)
        match = re.search(r"позиции (\d+)%", message)
        if match:
            self._progress(int(match[1]), "")

    def _progress(self, value, speed):
        self.progress.setRange(0, 100)
        self.progress.setValue(value)
        self.speed.setText(speed if speed != "N/A" else "")
        self.progress_reported.emit(value, speed)

    def _job_finished(self, name, done):
        job = self.job
        self.job = None
        self.progress.setRange(0, 100)
        self.progress.setValue(0 if job.error else 100)
        self.speed.clear()
        if job.error:
            self.show_error(job.error)
        else:
            self._set_status("Готово")
            try:
                done(job.result)
            except (StudioError, OSError, ValueError) as error:
                job.error = str(error)
                self.show_error(job.error)
        self._refresh_parts()
        self._enable()
        self.job_completed.emit(name, job.error is None)
        job.deleteLater()
        if self.close_after_job:
            self.close()

    def _enable(self):
        free = self.job is None
        can_render = free and bool(self.main_media and self.lower_media and self.plans)
        for widget in (self.header_widget, self.part_table, self.monitor, self.timeline):
            widget.setEnabled(free)
        self.tabs.setEnabled(free or self.batch.busy)
        for index in range(self.tabs.count()):
            self.tabs.setTabEnabled(index, free or (self.batch.busy and index == self.batch_tab))
        self.cancel_button.setEnabled(not free)
        for widget in (self.export_all_button, self.export_one_button):
            widget.setEnabled(can_render)
        view = self.view_mode.currentData()
        can_preview = can_render if view == "part" else free and bool(
            self.source_frames and (view == "source" or self.clean))
        self.frame_button.setEnabled(can_preview)
        self.play_button.setEnabled(can_preview)
        self.transcribe_button.setEnabled(free and bool(self.main_media and self.main_media.audio))
        self.ad_add_button.setEnabled(free and bool(self.project.assets and self.parts))

    def cancel(self):
        if self.job:
            self.job.cancelled.set()
            self._set_status("Отменяю обработку…")
            self.cancel_button.setEnabled(False)

    @staticmethod
    def _description(media):
        rate = f"{float(media.fps):.2f} кадр/с" if media.fps else "FPS неизвестна"
        return (f"{media.path.name}\n{media.width} × {media.height} · {media.path.suffix[1:].upper()} · "
                f"{media.codec} · {rate}\n{clock(media.duration)} · аудио {len(media.audio)} · "
                f"субтитры {len(media.subtitles)}")

    @classmethod
    def _asset_description(cls, path):
        if path.suffix.lower() not in IMAGE_FORMATS:
            return cls._description(probe(path))
        reader = QImageReader(str(path))
        size = reader.size()
        if not size.isValid():
            raise StudioError(f"Не удалось прочитать изображение: {path}")
        return f"{path.name}\n{size.width()} × {size.height()} · {path.suffix[1:].upper()}"

    def add_files(self, key, paths):
        paths = [str(Path(path).resolve()) for path in paths]
        if not paths or self.job is not None:
            return

        def analyse(job):
            if key == "assets":
                return {path: self._asset_description(Path(path)) for path in paths}
            media = probe(Path(paths[0]))
            job.notify(f"Читаю временные метки · {media.path.name}")
            return media, frame_times(media)

        def loaded(data):
            if key == "main":
                self.main_media, self.source_frames = data
                if self.project.main != paths[0]:
                    self.project.exclusions.clear()
                self.project.speech_spans = ()
                self.project.main = paths[0]
                self.source_position = self.source_frames.starts[0]
                self.subtitle_table.load(())
            elif key == "lower":
                self.lower_media, times = data
                self._gameplay_timing(times)
                self.project.lower = paths[0]
            else:
                self.asset_descriptions.update(data)
                self.project.assets = list(self.asset_descriptions)
            self.results.clear()
            self._refresh_media()
            self._settings_changed()

        self._start_job("Читаю исходные материалы…", analyse, loaded)

    def _gameplay_timing(self, times):
        self.lower_duration = times.end - times.starts[0] if times else None
        self.lower_last_frame = times.starts[-1] - times.starts[0] if times else None

    def remove_file(self, key, path):
        if key == "main":
            self.project.main = ""
            self.project.exclusions.clear()
            self.project.speech_spans = ()
            self.main_media = self.source_frames = None
            self.subtitle_table.load(())
        elif key == "lower":
            self.project.lower = ""
            self.lower_media = None
            self._gameplay_timing(None)
        else:
            self.project.assets.remove(path)
            self.asset_descriptions.pop(path, None)
            self.project.ads = [ad for ad in self.project.ads if str(ad.file) != path]
        self.results.clear()
        self._refresh_media()
        self._settings_changed()

    def _refresh_media(self):
        for widget, media in ((self.main_box, self.main_media), (self.lower_box, self.lower_media)):
            widget.set_files({str(media.path): self._description(media)} if media else {})
        self.assets_box.set_files(self.asset_descriptions)
        audio = self.audio.currentData()
        self.audio.blockSignals(True)
        self.audio.clear()
        self.audio.addItem("Первая аудиодорожка" if self.main_media and self.main_media.audio
                           else "Нет аудиодорожек", None)
        self.subtitle_source.clear()
        self.subtitle_source.addItem("Выберите дорожку…", None)
        if self.main_media:
            for track in self.main_media.audio:
                self.audio.addItem(f"{track.index} · {track.language} {track.title} ({track.codec})", track.index)
            for track in self.main_media.subtitles:
                self.subtitle_source.addItem(f"{track.index} · {track.language} {track.title} ({track.codec})", track.index)
        self.audio.setCurrentIndex(max(0, self.audio.findData(audio)))
        self.audio.blockSignals(False)
        self._refresh_ads()

    def reset_crop(self):
        self.controls.apply({key: self.defaults[key] for key in
                             ("top_x", "top_zoom", "bottom_x", "bottom_zoom", "top_percent")})
        self._settings_changed()

    def _update_plan(self):
        values = self._values()
        by_count = values["split"] == "count"
        self.controls.items["count"].setEnabled(by_count)
        for key in ("minutes", "seconds", "spread"):
            self.controls.items[key].setEnabled(not by_count)
        self.controls.items["volume"].setEnabled(not values["mute"])
        was_invalid = bool(self.plan_error)
        self.plan_error = ""
        self.parts = []
        self.plans = {}
        self.clean = None
        if self.source_frames:
            try:
                key = (id(self.source_frames), tuple(self.project.exclusions), values["remove_op"], values["remove_ed"])
                if self._clean_key != key:
                    timeline = clean_timeline(self.source_frames, self.project.exclusions,
                                              remove_op=values["remove_op"], remove_ed=values["remove_ed"])
                    self._cached_clean, self._clean_key = timeline, key
                self.clean = self._cached_clean
                if by_count:
                    self.parts = self.clean.parts(count=values["count"])
                else:
                    seconds = Fraction(60 * values["minutes"] + values["seconds"])
                    self.parts = self.clean.parts(seconds=seconds, spread_remainder=values["spread"])
                self.plans = self._plan_ads(self.project.ads)
            except StudioError as error:
                self.plan_error = str(error)
                self.show_error(self.plan_error)
        coordinate = "сюжет" if self.clean and self.clean.spans else "исходник"
        self.part_table.horizontalHeaderItem(1).setText(f"Начало · {coordinate}")
        self.part_table.horizontalHeaderItem(2).setText(f"Конец · {coordinate}")
        self.intros._method_changed()
        self.intros.analysis._area_changed()
        self.intros.analysis.confirm.setChecked(not values["intro_auto"])
        self.intros.refresh()
        self.subtitle_notice.setText(LEGACY_SPEECH if self.project.speech_spans else "")
        self.subtitle_notice.setVisible(bool(self.project.speech_spans))
        if was_invalid and not self.plan_error:
            self._set_status("План обновлён")
        self._refresh_parts()
        self._enable()

    def _story_subtitles(self):
        cues = self.subtitle_table.snapshot()
        return self.clean.subtitles(cues) if self.clean else (cues, 0)

    def set_exclusions(self, items):
        if self.source_frames is None:
            raise StudioError("Сначала откройте исходную серию.")
        snapped = [snap_interval(item, self.source_frames) for item in items]
        values = self._values()
        clean_timeline(self.source_frames, snapped, remove_op=values["remove_op"], remove_ed=values["remove_ed"])
        self.project.exclusions = snapped
        self._settings_changed()
        skipped = self._story_subtitles()[1]
        if self.project.speech_spans and not self.plan_error:
            self._set_status(LEGACY_SPEECH)
        elif skipped and not self.plan_error:
            self._set_status(f"Пограничных реплик без меток слов будет пропущено: {skipped}.")

    def _view_duration(self):
        mode = self.view_mode.currentData()
        if mode == "part":
            return self.timeline.duration
        frames = self.source_frames if mode == "source" else self.clean.frames if self.clean else None
        return float(frames.end) if frames else 0

    def _view_changed(self):
        self.preview.clear()
        self._show_timeline(reset=True)
        self._enable()

    def current_source_time(self):
        frames = self.source_frames
        if frames is None:
            return Fraction(0)
        position = Fraction(self.position_ms, 1000)
        mode = self.view_mode.currentData()
        if mode == "source":
            return max(frames.starts[0], min(frames.end, position))
        plan = self.plans.get(self.part_choice.currentData())
        if mode == "part" and plan:
            position = plan.part.start + story_time(plan, position)
        if self.clean and self.clean.spans:
            if position >= self.clean.frames.end:
                return self.clean.spans[-1].end
            ranges = self.clean.source_ranges(position, min(position + Fraction(1, 1000), self.clean.frames.end))
            if ranges:
                return ranges[0][0]
        return max(frames.starts[0], min(frames.end, position))

    def jump_source(self, position):
        self.view_mode.setCurrentIndex(self.view_mode.findData("source"))
        self.seek(round(position * 1000))
        self._source_preview(still=True)

    def preview_boundary(self, item):
        from PySide6.QtWidgets import QInputDialog
        boundary, accepted = QInputDialog.getItem(self, "Просмотреть границы", "Стык исходной серии",
                                                  ["Начало исключения", "Конец исключения"], editable=False)
        if accepted:
            position = item.start if boundary == "Начало исключения" else item.end
            self.view_mode.setCurrentIndex(self.view_mode.findData("source"))
            self.seek(round(max(self.source_frames.starts[0], position - 2) * 1000))
            self._source_preview(still=False, length=4)

    def _source_preview(self, *, still, length=8):
        if self.source_frames is None or self.main_media is None:
            return
        timeline = (CleanTimeline(self.source_frames) if self.view_mode.currentData() == "source" else self.clean)
        if timeline is None:
            return
        frames = timeline.frames
        position = Fraction(self.position_ms, 1000)
        index = max(0, bisect_right(frames.starts, position) - 1)
        start = frames.starts[index]
        end_index = index + 1 if still else max(index + 1, bisect_left(frames.starts, start + length))
        end = frames.starts[end_index] if end_index < len(frames.starts) else frames.end
        main = self.main_media
        values = self._values()
        video = Path(self.preview_folder.name) / f"{uuid4().hex}.mp4"
        image = video.with_suffix(".png")

        def render(_):
            render_clean(main, values["audio"], timeline, start, end, values["fps"], video)
            return read_frame(video, image) if still else video

        def ready(path):
            self.preview.clear()
            for old in self.preview_files:
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    LOGGER.debug("Файл предпросмотра пока занят: %s", old)
            self.preview_files = [video, image]
            if still:
                self.preview.show_frame(path)
            else:
                self.preview.play_clip(path, round(1000 * start), round(1000 * end))
            self._set_status("Предпросмотр готов")

        self.preview.player.pause()
        self._start_job("Формирую предпросмотр сюжета…", render, ready)

    def _refresh_parts(self):
        selected = self.part_choice.currentData()
        self.part_choice.blockSignals(True)
        self.part_table.blockSignals(True)
        self.part_choice.clear()
        self.part_table.setRowCount(len(self.parts))
        for row, part in enumerate(self.parts):
            plan = self.plans.get(part.number)
            self.part_choice.addItem(f"Часть {part.number:03d}", part.number)
            values = [f"{part.number:03d}", clock(part.start), clock(part.end), f"{float(part.duration):.3f}",
                      f"{plan.frames / plan.fps:.3f}" if plan else "—", str(len(plan.placements)) if plan else "—",
                      self.results.get(part.number, "Готова к экспорту" if plan else "Проверьте план")]
            for column, value in enumerate(values):
                self.part_table.setItem(row, column, QTableWidgetItem(value))
        row = max(0, self.part_choice.findData(selected))
        self.part_choice.setCurrentIndex(row)
        if self.parts:
            self.part_table.selectRow(row)
        self.part_table.blockSignals(False)
        self.part_choice.blockSignals(False)
        self._show_timeline(reset=selected != self.part_choice.currentData())

    def _part_changed(self):
        self.view_mode.setCurrentIndex(0)
        self.preview.clear()
        self.part_table.blockSignals(True)
        self.part_table.selectRow(self.part_choice.currentIndex())
        self.part_table.blockSignals(False)
        self._show_timeline(reset=True)

    def _table_selection(self):
        row = self.part_table.currentRow()
        if row >= 0:
            self.part_choice.setCurrentIndex(row)

    def _show_timeline(self, reset=False):
        plan = self.plans.get(self.part_choice.currentData())
        self.timeline.plan = plan
        self.timeline.cues = plan.map_subtitles(self._story_subtitles()[0]) if plan and self._values()["subtitles"] else ()
        maximum = round(1000 * self._view_duration())
        blocked = self.position_slider.blockSignals(True)
        self.position_slider.setMaximum(maximum)
        self.position_slider.blockSignals(blocked)
        self.position_box.setMaximum(maximum / 1000)
        self._position(0 if reset else min(maximum, self.position_ms))

    def _position(self, milliseconds):
        self.position_ms = milliseconds
        self.position_box.setValue(milliseconds / 1000)
        blocked = self.position_slider.blockSignals(True)
        self.position_slider.setValue(milliseconds)
        self.position_slider.blockSignals(blocked)
        self.time_label.setText(f"{clock(milliseconds / 1000)} / {clock(self._view_duration())}")
        if self.view_mode.currentData() == "part":
            self.timeline.position = milliseconds
            self.timeline.update()
        if self.source_frames:
            self.source_position = self.current_source_time()
            self.intros.bar.update()

    def _playback_position(self, milliseconds):
        if not self.position_slider.isSliderDown() and not self.position_box.hasFocus():
            self._position(min(self.position_slider.maximum(), milliseconds))

    def _seek_part(self, milliseconds):
        self.view_mode.setCurrentIndex(0)
        self.seek(milliseconds)

    def seek(self, milliseconds):
        self._position(min(self.position_slider.maximum(), max(0, milliseconds)))
        if not self.preview.seek(milliseconds):
            self.preview.clear()

    def play(self):
        if self.preview.clip_end and self.preview.offset <= self.position_ms < self.preview.clip_end:
            self.preview.player.play()
        else:
            self.preview_at(still=False)

    def _render_context(self, plans=None, *, source_subtitles=False):
        plans = self.plans if plans is None else plans
        if not (self.main_media and self.lower_media and plans):
            raise StudioError(self.plan_error or "Добавьте два видео и выберите часть.")
        values = self._values()
        options = export_options(values)
        style = subtitle_style(values) if values["subtitles"] else subtitle_style(self.defaults)
        cues = ()
        if values["subtitles"]:
            cues = self.subtitle_table.snapshot() if source_subtitles else self._story_subtitles()[0]
        offsets = gameplay_offsets(plans, self.lower_duration, values["offset_mode"], self.project.random_seed,
                                   loop=values["loop"], last_frame=self.lower_last_frame)
        return values, options, style, cues, offsets

    def preview_at(self, *, still):
        if self.view_mode.currentData() != "part":
            self._source_preview(still=still)
            return
        try:
            _, options, style, cues, offsets = self._render_context()
            number = self.part_choice.currentData()
            plan = self.plans[number]
            frame = min(plan.frames - 1, max(0, self.position_ms * plan.fps // 1000))
            count = 1 if still else min(plan.fps * 8, plan.frames - frame)
            start, length = Fraction(frame, plan.fps), Fraction(count, plan.fps)
            local_cues = local_subtitles(cues, plan, options.width, style)
            preview_options = replace(options, width=360, height=640, quality="low",
                                      encoder="libx264", gameplay_offset=offsets[number])
            video = Path(self.preview_folder.name) / f"{uuid4().hex}.mp4"
            image = video.with_suffix(".png")
        except (StudioError, ValueError) as error:
            self.show_error(str(error))
            return

        def render(job):
            job.encoding(0, 1, float(length))
            export_part(self.main_media, self.lower_media, plan.part, video, preview_options,
                        cues=local_cues, style=style, ad_plan=plan, window=(start, length))
            if still:
                read_frame(video, image)
            return image if still else video

        def ready(path):
            self.preview.clear()
            for old in self.preview_files:
                try:
                    old.unlink(missing_ok=True)
                except OSError:
                    LOGGER.debug("Файл предпросмотра пока занят: %s", old)
            self.preview_files = [video, image]
            if still:
                self.preview.show_frame(path)
            else:
                self.preview.play_clip(path, round(1000 * start), round(1000 * (start + length)))
            self._set_status("Предпросмотр готов")

        self.preview.player.pause()
        self._start_job("Формирую кадр…" if still else "Формирую до 8 секунд предпросмотра…", render, ready)

    def _part_state(self, number, status):
        self.results[number] = status
        for row, part in enumerate(self.parts):
            if part.number == number:
                self.part_table.item(row, 6).setText(status)
                break

    def start_export(self, all_parts):
        try:
            values, options, style, source_cues, offsets = self._render_context(source_subtitles=True)
            parts = self.parts if all_parts else [self.plans[self.part_choice.currentData()].part]
            clean = self.clean
            legacy_speech = bool(self.project.speech_spans) and values["subtitles"]
            if not values["output"].strip():
                raise StudioError("Укажите папку экспорта.")
            folder = Path(values["output"]).expanduser().resolve()
            paths = output_paths(folder, values["name"], parts)
            if values["sidecars"] and values["subtitles"]:
                for path in paths:
                    if path.with_suffix(".srt").exists():
                        raise StudioError(f"Файл уже существует: {path.with_suffix('.srt')}")
        except (StudioError, OSError, ValueError) as error:
            self.show_error(str(error))
            return

        def render(job):
            if legacy_speech:
                LOGGER.warning(LEGACY_SPEECH)
            cues, skipped = clean.subtitles(source_cues, trace=True) if source_cues and clean else (source_cues, 0)
            for index, (part, path) in enumerate(zip(parts, paths)):
                plan = self.plans[part.number]
                job.part_state.emit(part.number, "Кодируется")
                job.notify(f"Экспорт части {part.number} · {index + 1} из {len(parts)}")
                job.encoding(index, len(parts), plan.frames / plan.fps)
                local_cues = local_subtitles(cues, plan, options.width, style, trace=bool(source_cues))
                export_part(self.main_media, self.lower_media, part, path,
                            replace(options, gameplay_offset=offsets[part.number]),
                            cues=local_cues, style=style, ad_plan=plan)
                if values["sidecars"] and values["subtitles"]:
                    export_srt(local_cues, path.with_suffix(".srt"))
                job.part_state.emit(part.number, "Сохранена")
            return skipped
        for part in parts:
            self.results[part.number] = "В очереди"
        self._refresh_parts()

        def ready(skipped):
            suffix = f" · пограничных реплик без меток слов пропущено: {skipped}" if skipped else ""
            if legacy_speech:
                suffix += " · пересоздайте субтитры для проверки стыков"
            self._set_status(f"Готово · сохранено частей: {len(parts)}{suffix}")

        def recover_status(name, success):
            if name != "Экспорт…":
                return
            self.job_completed.disconnect(recover_status)
            for part, path in zip(parts, paths):
                self.results[part.number] = "Сохранена" if path.is_file() else ("Ошибка" if success else "Прервана")
            self._refresh_parts()
        self.job_completed.connect(recover_status)
        self.preview.player.pause()
        self._start_job("Экспорт…", render, ready)

    def _refresh_ads(self):
        self.ad_table.setRowCount(len(self.project.ads))
        for row, ad in enumerate(self.project.ads):
            for column, value in enumerate((str(ad.part) if ad.part != "all" else "Все",
                                            clock(ad.at), f"{float(ad.duration):.3f} с", ad.file.name)):
                self.ad_table.setItem(row, column, QTableWidgetItem(value))

    def _plan_ads(self, ads):
        values = self._values()
        project = AdvertisementProject(tuple(ads), Fraction(values["limit"]) if values["limit"] else None)
        return plan_advertisements(self.parts, values["fps"], project)

    def _proposed_ads(self, ad, row):
        proposed = self.project.ads.copy()
        if row is None:
            proposed.append(ad)
        else:
            proposed[row] = ad
        return proposed

    def _prepare_ad_preview(self, ad, row):
        if not (self.main_media and self.lower_media and self.parts):
            raise StudioError("Для предпросмотра наложения добавьте два видео и подготовьте части.")
        plans = self._plan_ads(self._proposed_ads(ad, row))
        number = self.part_choice.currentData() if ad.part == "all" else ad.part
        plan = plans[number]
        item = next(placement for placement in plan.placements if placement.ad == ad)
        _, options, style, source_cues, offsets = self._render_context(plans)
        cues = local_subtitles(source_cues, plan, options.width, style)
        preview = replace(options, width=360, height=640, quality="low",
                          encoder="libx264", gameplay_offset=offsets[number])
        main, lower = self.main_media, self.lower_media

        def render(_, directory):
            return render_frame(main, lower, plan, preview, style, cues, item.start + item.frames // 2,
                                directory / "preview.mp4")

        return render

    def apply_ad(self, ad, row=None):
        proposed = self._proposed_ads(ad, row)
        self._plan_ads(proposed)
        self.project.ads = proposed
        self._refresh_ads()
        self._set_status("Рекламная вставка сохранена")
        self._settings_changed()

    def _ad_dialog(self, row=None, duplicate=False):
        if not self.parts or not self.project.assets:
            self.show_error("Добавьте рекламный материал и подготовьте части.")
            return
        selected = self.part_choice.currentData()
        plan = self.plans.get(selected)
        at = story_time(plan, Fraction(self.position_ms, 1000)) if plan else Fraction(0)
        original = self.project.ads[row] if row is not None else None
        if original and duplicate:
            original = replace(original, at=at, part=selected)
        dialog = AdvertisementDialog(
            self, self.project.assets, self.parts, selected, at, original,
            preview=lambda ad: self._prepare_ad_preview(ad, None if duplicate else row),
            preview_root=self.preview_folder.name, ffmpeg=self._values()["ffmpeg"].strip(),
        )
        while dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                self.apply_ad(dialog.result_ad, None if duplicate else row)
                return
            except StudioError as error:
                dialog.error.setText(str(error))

    def new_ad(self):
        self._ad_dialog()

    def edit_ad(self, row=None, column=None):
        row = row if type(row) is int else self.ad_table.currentRow()
        if 0 <= row < len(self.project.ads):
            self._ad_dialog(row)

    def duplicate_ad(self):
        row = self.ad_table.currentRow()
        if 0 <= row < len(self.project.ads):
            self._ad_dialog(row, duplicate=True)

    def remove_ad(self):
        row = self.ad_table.currentRow()
        if 0 <= row < len(self.project.ads):
            del self.project.ads[row]
            self._refresh_ads()
            self._settings_changed()

    def _select_ad(self, ad):
        self.tabs.setCurrentIndex(3)
        self.ad_table.selectRow(self.project.ads.index(ad))

    def jump_ad(self):
        row = self.ad_table.currentRow()
        if not 0 <= row < len(self.project.ads):
            return
        ad = self.project.ads[row]
        number = self.part_choice.currentData() if ad.part == "all" else ad.part
        index = self.part_choice.findData(number)
        if index < 0 or number not in self.plans:
            return
        self.part_choice.setCurrentIndex(index)
        self.view_mode.setCurrentIndex(0)
        plan = self.plans[number]
        for item in plan.placements:
            if item.ad == ad:
                self.seek(round(1000 * item.start / plan.fps))
                break

    def choose_subtitles(self):
        path, _ = QFileDialog.getOpenFileName(self, "Импорт субтитров", "", "Субтитры (*.srt *.ass)")
        if path:
            self.load_subtitles(Path(path))

    def load_subtitles(self, path):
        self._start_job("Импортирую субтитры…", lambda _: import_file(path), self._subtitles_ready)

    def load_embedded(self):
        index = self.subtitle_source.currentData()
        if self.main_media and index is not None:
            self._start_job("Извлекаю встроенные субтитры…",
                            lambda _: import_track(self.main_media, index), self._subtitles_ready)
        else:
            self.show_error("Выберите встроенную дорожку субтитров.")

    def _subtitles_ready(self, cues):
        self.project.speech_spans = ()
        self.subtitle_table.load(cues)
        self._set_status(f"Субтитры · реплик: {len(cues)}")
        self._settings_changed()
        skipped = self._story_subtitles()[1]
        if skipped and not self.plan_error:
            self._set_status(f"Субтитры · реплик: {len(cues)} · без меток слов на границах: {skipped}. Проверьте стыки.")

    def clear_subtitles(self):
        self._subtitles_ready(())

    def choose_save_srt(self):
        path, _ = QFileDialog.getSaveFileName(self, "Сохранить субтитры", "Диалог.srt", "SRT (*.srt)")
        if path:
            cues = self.subtitle_table.snapshot()
            self._start_job("Сохраняю SRT…", lambda _: export_srt(cues, Path(path)), lambda _: None)

    def choose_model(self):
        path = QFileDialog.getExistingDirectory(self, "Папка локальной модели CTranslate2")
        if path:
            self.controls.items["model_dir"].setText(path)
            self.controls.items["offline"].setChecked(True)

    def ask_transcription(self):
        values = self._values()
        if values["model_dir"] or values["offline"]:
            self.start_transcription()
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Модель Faster-Whisper")
        dialog.setText(f"Модель {values['model']}")
        dialog.setInformativeText("Программа проверит кэш. При первой загрузке потребуется доступ к Hugging Face. "
                                  "При ошибке можно повторить попытку или выбрать локальную модель.")
        online = dialog.addButton("Начать", QMessageBox.ButtonRole.AcceptRole)
        local = dialog.addButton("Папка модели…", QMessageBox.ButtonRole.ActionRole)
        dialog.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
        dialog.exec()
        if dialog.clickedButton() is online:
            self.start_transcription()
        elif dialog.clickedButton() is local:
            self.choose_model()
            if self._values()["model_dir"]:
                self.start_transcription()

    def start_transcription(self):
        if not self.main_media:
            return
        values = self._values()
        language = (values["language"] or "auto").strip().lower()
        options = SpeechOptions(model=values["model"], language=None if language == "auto" else language,
                                vad=values["vad"], device=values["device"], offline=values["offline"],
                                model_dir=Path(values["model_dir"]) if values["model_dir"] else None)
        cache = self.data_folder / "speech"

        self._start_job("Подготавливаю распознавание…",
                        lambda job: transcribe(self.main_media, values["audio"], cache, options, job.notify),
                        lambda result: self._subtitles_ready(result.cues))

    def choose_output(self):
        folder = QFileDialog.getExistingDirectory(self, "Папка результатов", self._values()["output"])
        if folder:
            self.controls.items["output"].setText(folder)

    def choose_ffmpeg(self):
        folder = QFileDialog.getExistingDirectory(self, "Папка с ffmpeg и ffprobe")
        if folder:
            self.controls.items["ffmpeg"].setText(folder)

    def check_encoder(self):
        def done(available):
            widget = self.controls.items["encoder"]
            index = widget.findData("h264_nvenc")
            if available and index < 0:
                widget.addItem("H.264 · NVIDIA NVENC", "h264_nvenc")
            elif not available and index >= 0:
                widget.removeItem(index)
            self._set_status("NVENC доступен" if available else "NVENC недоступен. Доступно кодирование на CPU.")
        self._start_job("Проверяю кодирование NVIDIA…", lambda _: nvidia_encoder_available(), done)

    def open_results(self):
        location = Path(self._values()["output"]).expanduser()
        if location.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(location)))
        else:
            self.show_error("Папка ещё не создана. Выберите существующую папку или выполните экспорт.")

    def open_log(self):
        path = self.data_folder / "studio.log"
        path.touch(exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def new_project(self):
        self.project = Project()
        self.project_path = None
        self.main_media = self.lower_media = self.source_frames = None
        self.controls.apply({"limit": 0})
        self._gameplay_timing(None)
        self.asset_descriptions = {}
        self.results.clear()
        self.subtitle_table.load(())
        self._refresh_media()
        self._set_status("Добавьте основное и дополнительное видео.")
        self._settings_changed()

    def choose_save_project(self):
        path, _ = QFileDialog.getSaveFileName(self, "Сохранить проект", str(self.project_path or "Проект.sss.json"),
                                              "Проект Series Split Studio (*.json)")
        if path:
            try:
                self.save_to(Path(path))
            except StudioError as error:
                self.show_error(str(error))

    def save_to(self, path):
        self.project.controls = self._values()
        self.project.cues = self.subtitle_table.snapshot()
        save_project(path, self.project)
        self.project_path = path
        self._set_status(f"Проект сохранён · {path.name}")

    def choose_project(self):
        path, _ = QFileDialog.getOpenFileName(self, "Открыть проект", "", "Проект Series Split Studio (*.json)")
        if path:
            self.open_project(Path(path))

    def open_project(self, path):
        # Системный каталог FFmpeg берётся с текущей машины.
        def analyse(job):
            project = load_project(path)
            main = probe(Path(project.main)) if project.main else None
            lower = probe(Path(project.lower)) if project.lower else None
            times = frame_times(main) if main else None
            lower_times = frame_times(lower) if lower else None
            assets = {asset: self._asset_description(Path(asset)) for asset in project.assets}
            return project, main, lower, times, lower_times, assets

        def loaded(data):
            self.project, self.main_media, self.lower_media, self.source_frames, times, self.asset_descriptions = data
            self._gameplay_timing(times)
            self.project_path = path
            self.results.clear()
            self.subtitle_table.load(self.project.cues)
            self._refresh_media()
            intro_defaults = {key: value for key, value in self.defaults.items()
                              if key.startswith(("intro_", "remove_"))}
            controls = {"limit": 0, **intro_defaults, **self.project.controls}
            controls.pop("ffmpeg", None)
            self.controls.apply(controls)
            self._set_status(f"Проект открыт · {path.name}")
            self._settings_changed()
            if self.project.speech_spans and not self.plan_error:
                self._set_status(LEGACY_SPEECH)

        self._start_job("Открываю проект…", analyse, loaded)

    def closeEvent(self, event):
        if self.job:
            self.close_after_job = True
            if self.batch.busy:
                self.batch.pause()
            else:
                self.cancel()
            event.ignore()
            return
        self._store_settings()
        self.preview.clear()
        self.preview_folder.cleanup()
        super().closeEvent(event)
