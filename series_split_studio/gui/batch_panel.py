"""Русскоязычная очередь сезона с ручной проверкой и восстановлением."""
import json
import time
from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QProgressBar, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..batch.engine import BatchRunner, Control, inspect_episode
from ..batch.queue import BatchQueue, QUEUE_FORMAT, STATES, load_queue, save_queue, scan_inputs
from ..batch.storage import queue_lock, read_json, write_json
from ..batch.templates import Template, Templates, load_template, save_template
from ..errors import StudioError
from ..hardware import benchmark_part, dependencies_report, encode_probe, speech_probe
from ..intro_library import load_library
from ..intro_search import confirm_confident
from ..media import frame_times, probe
from ..tools import Cancelled
from .batch_editors import EpisodeEditor, TemplateOptions, path_field, select
from .project import local_subtitles
from .widgets import button, check, clock, combo, integer

MEDIA_FILTER = "Видео (*.mp4 *.mkv *.mov *.avi *.webm)"
QUEUE_FILTER = "Очередь Series Split Studio (*.json)"
TEMPLATE_FILTER = "Шаблон монтажа (*.json)"


class BatchPanel(QWidget):
    updated = Signal(object)
    notes = Signal(str)

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.store = Templates(owner.data_folder / "montage-templates")
        self.directory = owner.data_folder / "batch-queues"
        self.queue = BatchQueue()
        self.path = self.directory / f"{self.queue.id}.json"
        self.control = Control()
        self.busy = False
        self.templates = []
        self.diagnostic = {}
        self.started = None
        self.part_seconds = 0.0
        self.updated.connect(self._display)
        self.notes.connect(self._operation)
        owner.job_completed.connect(self._finished)
        owner.progress_reported.connect(self._progress)
        self._build()
        self.refresh_templates()
        QTimer.singleShot(0, self.restore_last)

    @staticmethod
    def _row(*widgets):
        row = QHBoxLayout()
        for widget in widgets:
            row.addWidget(widget)
        return row

    def _actions(self, *actions):
        return self._row(*(button(title, action) for title, action in actions))

    def _build(self):
        layout = QVBoxLayout(self)
        self.editor = QWidget()
        editing = QVBoxLayout(self.editor)
        editing.setContentsMargins(0, 0, 0, 0)
        editing.addLayout(self._actions(("Добавить серии", self.choose_files), ("Добавить папку", self.choose_folder),
                                        ("Открыть очередь", self.open_queue), ("Сохранить очередь", self.save_as),
                                        ("Шаблоны монтажа…", self.manage_templates), ("Диагностика GPU…", self.gpu)))
        self.template_list = combo(("Выберите шаблон", ""))
        self.library = combo(("Как в шаблоне", None))
        self.title = QLineEdit(self.queue.title)
        self.season = integer(1, 999, 1)
        self.output = QLineEdit()
        self.snapshot_label = QLabel("Шаблон очереди ещё не зафиксирован.")
        self.snapshot_label.setWordWrap(True)
        self.recursive = check("Искать во вложенных папках")
        self.layout_mode = combo(("Папка на серию", "episode"), ("Сезон в одной папке", "season"),
                                 ("Свои папки", "custom"))
        self.folder = QLineEdit(self.queue.folder)
        self.folder.setToolTip("Переменные {series}, {season}, {episode}, {part}. Пример {season:02d}.")
        self.collision = combo(("Пропустить актуальные", "skip"), ("Заменять устаревшие из очереди", "replace"),
                               ("Сохранять отдельные версии", "version"), ("Запросить проверку", "ask"))
        self.error_policy = combo(("Продолжать остальные", "continue"), ("Остановиться при ошибке", "stop"),
                                   ("Ограниченный повтор", "retry"), ("Отложить ошибочную серию", "defer"))
        self.retries = integer(0, 5, 1)
        self.strategy = combo(("Серия за серией", "sequential"), ("Сначала подготовить субтитры", "preload"))
        self.cache = QLineEdit()
        self.cache.setPlaceholderText("Папка приложения")
        form = QFormLayout()
        form.addRow("Сериал и сезон", self._row(self.title, self.season))
        form.addRow("Шаблон и библиотека", self._row(self.template_list, self.library,
                                                  button("Применить к очереди", self.pin_template)))
        form.addRow("", self.snapshot_label)
        form.addRow("Результаты", path_field(self.output, "Папка экспорта"))
        form.addRow("Структура и папки", self._row(self.layout_mode, self.folder))
        form.addRow("Имеющиеся файлы", self.collision)
        form.addRow("Ошибки, повторы и стратегия", self._row(self.error_policy, self.retries, self.strategy))
        cache_row = path_field(self.cache, "Папка кэша")
        cache_row.addWidget(button("Очистить незавершённые копии", self.clear_interrupted))
        form.addRow("Кэш и временные дорожки", cache_row)
        form.addRow("", self.recursive)
        editing.addLayout(form)
        editing.addLayout(self._actions(("Удалить выбранные", self.remove), ("Очистить очередь", self.clear),
                                        ("Выше", lambda: self.move(-1)), ("Ниже", lambda: self.move(1)),
                                        ("Сортировать по номерам серий", self.sort),
                                        ("Пронумеровать…", self.renumber)))
        editing.addLayout(self._actions(("Настройки серии…", self.edit_episode),
                                        ("Анализировать заставки во всех сериях", lambda: self.start(analyse_only=True)),
                                        ("Подтвердить все уверенные совпадения", self.confirm_all)))
        layout.addWidget(self.editor)

        self.recovery = QWidget()
        row = QHBoxLayout(self.recovery)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(QLabel("Доступна сохранённая очередь."))
        for title, action in (("Продолжить обработку", self.start), ("Открыть очередь", self.recovery_open),
                             ("Начать заново", self.start_new), ("Отложить восстановление", self.recovery.hide)):
            row.addWidget(button(title, action))
        layout.addWidget(self.recovery)
        self.recovery.hide()

        self.table = self.owner.make_table(["№", "Файл", "Серия", "Длительность", "OP", "ED", "Сюжет", "Части",
                                            "Готово", "Статус", "Прогресс", "Примечание"])
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setMinimumHeight(190)
        self.table.cellDoubleClicked.connect(lambda *_: self.edit_episode())
        self.setAcceptDrops(True)
        layout.addWidget(self.table, 1)

        self.status = QLabel("Добавьте серии, затем выберите шаблон.")
        self.status.setWordWrap(True)
        self.total = QProgressBar()
        self.progress = QProgressBar()
        self.total.setFormat("Готовые части · %v/%m")
        layout.addWidget(self.status)
        layout.addLayout(self._row(self.progress, self.total))
        self.run_button = button("Начать обработку", self.start, primary=True)
        self.pause_button = button("Пауза на границе части", self.pause)
        self.resume_button = button("Продолжить", self.start)
        self.stop_button = button("Остановить", self.stop)
        self.skip_button = button("Пропустить текущую серию", self.skip)
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._timer_tick)
        layout.addLayout(self._row(self.run_button, self.pause_button, self.resume_button, self.stop_button,
                                  self.skip_button))
        layout.addLayout(self._actions(("Повторить ошибочные задачи", self.retry),
                                        ("Папка результатов", self.open_results),
                                        ("Журнал очереди", self.open_log), ("Экспорт отчёта JSON", self.report)))
        for widget in (self.title, self.output, self.folder, self.cache):
            widget.editingFinished.connect(self.save)
        for widget in (self.season, self.retries):
            widget.valueChanged.connect(self.save)
        for widget in (self.layout_mode, self.collision, self.error_policy, self.strategy):
            widget.currentIndexChanged.connect(self.save)
        self._controls()

    def _controls(self):
        self.editor.setEnabled(not self.busy)
        self.table.setEnabled(not self.busy)
        self.run_button.setEnabled(not self.busy)
        self.resume_button.setEnabled(not self.busy)
        for button_ in (self.pause_button, self.stop_button, self.skip_button):
            button_.setEnabled(self.busy)

    def _collect(self):
        for key, widget in (("title", self.title), ("output", self.output), ("folder", self.folder), ("cache", self.cache)):
            setattr(self.queue, key, widget.text().strip())
        self.queue.season = self.season.value()
        self.queue.retries = self.retries.value()
        self.queue.structure = self.layout_mode.currentData()
        self.queue.collision = self.collision.currentData()
        self.queue.errors = self.error_policy.currentData()
        self.queue.strategy = self.strategy.currentData()

    def save(self, *_):
        if self.busy:
            return False
        try:
            self._collect()
            with queue_lock(self.path):
                if (self.path.is_file()
                        and read_json(self.path, QUEUE_FORMAT)["queue"].get("saved", "") != self.queue.saved):
                    raise StudioError("Очередь изменена в другом окне. Откройте её снова или сохраните копию.")
                save_queue(self.path, self.queue)
            self.owner.settings.setValue("batch_state", str(self.path))
            self._display(self.queue)
            return True
        except (OSError, StudioError) as error:
            self.status.setText(str(error))
            return False

    def _load_controls(self):
        widgets = (self.title, self.output, self.folder, self.cache, self.season, self.retries,
                   self.layout_mode, self.collision, self.error_policy, self.strategy)
        for widget in widgets:
            widget.blockSignals(True)
        for key, widget in (("title", self.title), ("output", self.output), ("folder", self.folder), ("cache", self.cache)):
            widget.setText(getattr(self.queue, key))
        self.season.setValue(self.queue.season)
        self.retries.setValue(self.queue.retries)
        for widget, value in ((self.layout_mode, self.queue.structure), (self.collision, self.queue.collision),
                              (self.error_policy, self.queue.errors), (self.strategy, self.queue.strategy)):
            select(widget, value)
        for widget in widgets:
            widget.blockSignals(False)
        self.refresh_templates(self.queue.template.id if self.queue.template else None)
        self.recovery.setVisible(any(row.status in {"queued", "analysed", "interrupted", "paused", "stale", "confirm", "error"}
                                     for row in self.queue.episodes))
        self._display(self.queue)

    def open_path(self, path):
        self.queue = load_queue(path)
        self.path = path
        self.owner.settings.setValue("batch_state", str(path))
        self._load_controls()

    def restore_last(self):
        last = self.owner.settings.value("batch_state", "")
        if not last:
            files = sorted(self.directory.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
            last = str(files[0]) if files else ""
        if last and Path(last).is_file():
            try:
                self.open_path(Path(last))
            except StudioError as error:
                self.status.setText(str(error))

    def save_as(self):
        filename, _ = QFileDialog.getSaveFileName(self, "Сохранить очередь", str(self.path), QUEUE_FILTER)
        if filename:
            self.path = Path(filename).absolute()
            self.save()

    def open_queue(self):
        filename, _ = QFileDialog.getOpenFileName(self, "Открыть очередь", str(self.directory), QUEUE_FILTER)
        if filename:
            try:
                self.open_path(Path(filename))
            except StudioError as error:
                self.status.setText(str(error))

    def recovery_open(self):
        self.recovery.hide()
        self.table.setFocus()

    def start_new(self):
        if QMessageBox.question(self, "Начать заново", "Создать копию очереди без отметок о готовых частях? "
                                  "Существующие MP4 сохранятся отдельными версиями.") != QMessageBox.StandardButton.Yes:
            return
        self.queue = deepcopy(self.queue)
        self.queue.id = uuid4().hex
        self.queue.elapsed = 0
        self.queue.collision = "version"
        for item in self.queue.episodes:
            item.parts.clear()
            item.status = "queued"
        self.path = self.directory / f"{self.queue.id}.json"
        self._load_controls()
        self.save()
        self.recovery.hide()

    def _display(self, queue):
        selected = self._rows()
        planned = ready = 0
        self.table.setRowCount(len(queue.episodes))
        repeat = queue.duplicates()
        for index, item in enumerate(queue.episodes):
            media = item.source.get("media", {})
            count = len(item.plan.get("parts", ()))
            current = sum(item.parts.get(str(part["number"]), {}).get("state") == "ready"
                          for part in item.plan.get("parts", ()))
            ready += current
            planned += count

            def matches(category):
                return "\n".join(f"{clock(hit.start)}–{clock(hit.end)} · {hit.score:.2f}"
                                 for hit in item.candidates if hit.category == category) or "—"

            def duration(value):
                return clock(Fraction(value)) if value is not None else "—"

            warning = item.message
            if item.template:
                warning = f"Шаблон «{item.template.name}» v{item.template.revision}. {warning}"
            if (item.season or queue.season, item.number) in repeat:
                warning = "Дублирующийся номер. " + warning
            number = (f"S{item.season or queue.season:02d}E{item.number:02d}" if item.number else "Проверить")
            values = (str(index + 1), Path(item.path).name, number, duration(media.get("duration")),
                      matches("op"), matches("ed"), duration(item.plan.get("duration")), str(count) if count else "—",
                      str(current), STATES[item.status], f"{current}/{count}" if count else "—", warning)
            for column, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setToolTip(item.path if column == 1 else warning if column == 11 else value)
                self.table.setItem(index, column, cell)
            if item.candidates:
                self.table.resizeRowToContents(index)
        if selected and not self.table.selectedItems() and min(selected) < len(queue.episodes):
            self.table.selectRow(min(selected))
        self.total.setRange(0, planned if planned else 1)
        self.total.setValue(ready)
        if queue.template:
            self.snapshot_label.setText(f"Шаблон очереди: {queue.template.name} · версия {queue.template.revision}.")
        else:
            self.snapshot_label.setText("Шаблон очереди ещё не зафиксирован.")

    def _rows(self):
        selection = self.table.selectionModel()
        return {index.row() for index in selection.selectedRows()} if selection else set()

    def choose_files(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "Добавить серии", "", MEDIA_FILTER)
        self.add(paths)

    def choose_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Добавить папку сезона")
        if path:
            self.add([path])

    def dragEnterEvent(self, event):
        if not self.busy and event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        if not self.busy:
            self.add([url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()])
            event.acceptProposedAction()

    def add(self, paths, *, review=True):
        if not paths or self.busy or self.owner.job is not None:
            return
        self._collect()
        template = self.queue.template or self.current_template()
        excluded = [self.owner.project.lower, *self.owner.project.assets]
        if template:
            excluded.extend([template.lower, *(str(ad.file) for ad in template.ads)])
        try:
            paths = scan_inputs(paths, recursive=self.recursive.isChecked(), excluded=excluded,
                                output=Path(self.queue.output) if self.queue.output else None)
        except OSError as error:
            self.status.setText(str(error))
            return
        known = {Path(item.path) for item in self.queue.episodes}
        paths = [path for path in paths if path not in known]
        if not paths:
            self.status.setText("Новых серий не обнаружено.")
            return
        if review:
            message = QMessageBox(QMessageBox.Icon.Question, "Проверьте список серий",
                                  f"Найдено подходящих файлов: {len(paths)}.", parent=self)
            message.setDetailedText("\n".join(str(path) for path in paths))
            message.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
            if message.exec() != QMessageBox.StandardButton.Ok:
                return
        self.queue.add(paths)
        items = [item for item in self.queue.episodes if Path(item.path) in paths]
        self.save()

        def analyse(job):
            with queue_lock(self.path):
                for item in items:
                    job.notify(f"Анализ · {Path(item.path).name}")
                    try:
                        inspect_episode(item)
                    except Cancelled:
                        raise
                    except (OSError, StudioError, ValueError) as error:
                        item.status, item.message = "error", str(error)
                    save_queue(self.path, self.queue)
        self.owner._start_job("Анализирую файлы очереди…", analyse, lambda _: self.save())

    def remove(self):
        rows = self._rows()
        self.queue.episodes = [item for index, item in enumerate(self.queue.episodes) if index not in rows]
        self.save()

    def clear(self):
        if QMessageBox.question(self, "Очистить очередь", "Убрать все серии из очереди? Файлы останутся на диске.") == QMessageBox.StandardButton.Yes:
            self.queue.episodes.clear()
            self.save()

    def move(self, change):
        row = self.table.currentRow()
        index = row + change
        if 0 <= row < len(self.queue.episodes) and 0 <= index < len(self.queue.episodes):
            episodes = self.queue.episodes
            episodes[row], episodes[index] = episodes[index], episodes[row]
            self.save()
            self.table.selectRow(index)

    def sort(self):
        self._collect()
        self.queue.sort()
        self.save()

    def renumber(self):
        if not self.queue.episodes:
            return
        start, ok = QInputDialog.getInt(self, "Нумерация", "Начальный номер", 1, 1, 9999)
        if ok:
            for index, item in enumerate(self.queue.episodes, start):
                if item.number != index and item.parts:
                    item.status = "stale"
                item.number = index
            self.save()

    def libraries(self):
        choices = []
        for path in sorted((self.owner.data_folder / "intro-libraries").glob("*.json")):
            try:
                library = load_library(path)
            except StudioError:
                continue
            choices.append((f"{library.series} · сезон {library.season}", library.id))
        return choices

    def refresh_templates(self, selected=None):
        if selected is None:
            selected = self.template_list.currentData()
        current_library = self.library.currentData()
        self.templates = self.store.list()
        self.template_list.clear()
        self.template_list.addItem("Выберите шаблон", "")
        for template in self.templates:
            self.template_list.addItem(f"{template.name} · v{template.revision}", template.id)
        select(self.template_list, selected)
        self.library.clear()
        self.library.addItem("Как в шаблоне", None)
        self.library.addItem("Без поиска", "")
        for name, key in self.libraries():
            self.library.addItem(name, key)
        select(self.library, current_library)

    def current_template(self):
        selected = self.template_list.currentData()
        return next((template for template in self.templates if template.id == selected), None)

    def pin_template(self):
        template = self.current_template()
        if template is None:
            self.status.setText("Сначала создайте или выберите шаблон монтажа.")
            return False
        values = template.controls.copy()
        if self.library.currentData() is not None:
            values["intro_library"] = self.library.currentData()
        snapshot = replace(template, controls=values)
        self.queue.snapshot(snapshot, keep_completed=True)
        return self.save()

    def _project_template(self, name):
        project = replace(self.owner.project, controls=self.owner._values())
        return Template.from_project(name, project)

    def manage_templates(self):
        options = ["Сохранить текущие настройки как шаблон", "Создать шаблон", "Настроить выбранный",
                   "Загрузить шаблон в одиночный монтаж", "Обновить шаблон из одиночного монтажа",
                   "Переименовать", "Дублировать", "Удалить", "Импортировать", "Экспортировать"]
        choice, ok = QInputDialog.getItem(self, "Постоянные шаблоны", "Действие", options, editable=False)
        if not ok:
            return
        selected = self.current_template()
        try:
            if choice in options[:2]:
                template = self._project_template("Новый шаблон") if choice == options[0] else Template("Новый шаблон")
                editor = TemplateOptions(self, template)
                if editor.exec() == QDialog.DialogCode.Accepted:
                    self.store.save(editor.result_template)
                    self.refresh_templates(editor.result_template.id)
            elif choice == "Импортировать":
                filename, _ = QFileDialog.getOpenFileName(self, "Импортировать шаблон", "", TEMPLATE_FILTER)
                if filename:
                    template = load_template(Path(filename))
                    if any(template.id == item.id for item in self.templates):
                        template = template.copy_as(template.name)
                    self.store.save(template)
                    self.refresh_templates(template.id)
            elif not selected:
                raise StudioError("Выберите существующий шаблон.")
            elif choice == "Экспортировать":
                filename, _ = QFileDialog.getSaveFileName(self, "Экспортировать шаблон", "", TEMPLATE_FILTER)
                if filename:
                    save_template(Path(filename), selected)
            elif choice == "Удалить":
                if QMessageBox.question(self, "Удалить шаблон", f"Удалить «{selected.name}» из библиотеки шаблонов?") == QMessageBox.StandardButton.Yes:
                    self.store.remove(selected)
                    self.refresh_templates()
            elif choice == "Загрузить шаблон в одиночный монтаж":
                self.load_into_editor(selected)
            elif choice == "Обновить шаблон из одиночного монтажа":
                current = self._project_template(selected.name)
                updated = replace(selected, lower=current.lower, controls={**selected.controls, **current.controls},
                                  ads=current.ads, revision=selected.revision + 1)
                self.store.save(updated)
                self.refresh_templates(updated.id)
            elif choice == "Настроить выбранный":
                editor = TemplateOptions(self, selected)
                if editor.exec() == QDialog.DialogCode.Accepted:
                    updated = replace(editor.result_template, revision=selected.revision + 1)
                    self.store.save(updated)
                    self.refresh_templates(updated.id)
            else:
                name, ok = QInputDialog.getText(self, choice, "Название", text=selected.name)
                if ok:
                    updated = selected.copy_as(name) if choice == "Дублировать" else replace(selected, name=name)
                    self.store.save(updated)
                    self.refresh_templates(updated.id)
        except (StudioError, OSError) as error:
            self.status.setText(str(error))

    def load_into_editor(self, template):
        def read(_):
            lower = probe(Path(template.lower)) if template.lower else None
            assets = {str(ad.file): self.owner._asset_description(ad.file) for ad in template.ads}
            return lower, frame_times(lower) if lower else None, assets

        def ready(result):
            lower, timings, assets = result
            window = self.owner
            window.project.lower, window.lower_media = template.lower, lower
            window._gameplay_timing(timings)
            window.project.ads = list(template.ads)
            window.asset_descriptions = assets
            window.project.assets = list(assets)
            window.controls.apply(template.controls)
            window._refresh_media()
            window._settings_changed()
            window.tabs.setCurrentIndex(1)

        self.owner._start_job("Загружаю шаблон…", read, ready)

    def edit_episode(self):
        row = self.table.currentRow()
        if self.busy or not 0 <= row < len(self.queue.episodes):
            return
        editor = EpisodeEditor(self.owner, self.queue.episodes[row], self.libraries())
        if editor.exec() == QDialog.DialogCode.Accepted:
            self.queue.episodes[row] = editor.result_episode
            self.save()

    def confirm_all(self):
        for item in self.queue.episodes:
            old = item.candidates
            item.candidates = confirm_confident(old)
            if old != item.candidates:
                item.status = "stale" if item.parts else "queued"
        self.save()

    def start(self, *, analyse_only=False):
        if self.busy or self.owner.job is not None:
            return
        if self.queue.template is None and not self.pin_template():
            return
        if not self.save():
            return
        self.control = Control()
        self.recovery.hide()
        self.busy = True
        self.started = time.monotonic()
        self.timer.start()
        self._controls()
        self.progress.setRange(0, 0)

        def work(job):
            self.control.stopped = job.cancelled
            job.message.connect(self.notes)

            def metrics(values):
                self.part_seconds = values["seconds"]
                job.encoding(0, 1, values["seconds"])
                self.notes.emit(f"Экспорт части {values['part']}")

            runner = BatchRunner(self.queue, self.path, self.owner.data_folder, control=self.control, notify=job.notify,
                                 update=lambda _: self.updated.emit(deepcopy(self.queue)), metrics=metrics)
            return runner.run(analyse_only=analyse_only)

        self.owner._start_job("Пакетная очередь…", work, self._completed)

    def _completed(self, report):
        self.status.setText(f"Серий завершено {report['completed']}/{report['episodes']} · "
                            f"частей готово {report['ready']} · использовано готовых {report['reused']} · "
                            f"ошибок {report['errors']}.")
        self._display(self.queue)

    def _operation(self, text):
        if self.busy:
            self.status.setText(text)
            if not text.startswith("Экспорт части"):
                self.progress.setRange(0, 0)

    def _progress(self, percent, speed):
        if self.busy:
            self.progress.setRange(0, 100)
            self.progress.setValue(percent)
            eta = ""
            try:
                rate = float(speed.rstrip("x"))
                if rate > 0 and self.part_seconds:
                    remaining = round(self.part_seconds * (100 - percent) / (100 * rate))
                    eta = f" · осталось в части ≈ {clock(Fraction(remaining))}"
            except ValueError:
                pass
            self.progress.setFormat(f"%p% · {speed}{eta}" if speed else "%p%")

    def _timer_tick(self):
        if self.busy and self.started is not None:
            elapsed = time.monotonic() - self.started
            self.total.setFormat(f"Готовые части · %v/%m · {clock(Fraction(round(elapsed)))}")

    def _finished(self, name, success):
        if name != "Пакетная очередь…":
            return
        self.busy = False
        self.timer.stop()
        self.progress.setRange(0, 100)
        self.progress.setValue(100 if success and all(item.status in {"done", "warning", "skipped"}
                                                      for item in self.queue.episodes) else 0)
        if not success:
            self.status.setText(self.owner.status.text())
        self.save()
        self._controls()
        self.owner._enable()

    def pause(self):
        self.control.pause.set()
        self.status.setText("Пауза после завершения текущей операции.")

    def stop(self):
        self.owner.cancel()

    def skip(self):
        self.control.skip.set()
        self.status.setText("Текущая серия будет пропущена на ближайшей безопасной границе.")

    def retry(self):
        for item in self.queue.episodes:
            if item.status == "error":
                item.status = "queued"
        self.start()

    def open_results(self):
        if self.output.text() and Path(self.output.text()).is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(self.output.text()).resolve())))

    def open_log(self):
        path = self.path.with_suffix(".log.jsonl")
        if path.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))
        else:
            self.status.setText("Журнал появится после запуска обработки.")

    def report(self):
        if self.busy:
            return
        filename, _ = QFileDialog.getSaveFileName(self, "Сохранить отчёт", "Отчёт.json", "JSON (*.json)")
        if filename:
            report = self.path.with_suffix(".report.json")
            data = json.loads(report.read_text(encoding="utf-8")) if report.is_file() else BatchRunner(
                self.queue, self.path, self.owner.data_folder).report()
            write_json(Path(filename), data)

    def clear_interrupted(self):
        try:
            if self.save():
                count = BatchRunner(self.queue, self.path, self.owner.data_folder).clear_interrupted()
                self.status.setText(f"Очищено незавершённых копий: {count}.")
        except (StudioError, OSError) as error:
            self.status.setText(str(error))

    def gpu(self):
        choices = ["Проверить зависимости", "Проверить NVIDIA NVENC", "Проверить CUDA",
                   "Сравнить CPU и NVENC", "Сравнить CPU и CUDA", "Сравнить монтаж CPU и NVENC",
                   "Создать диагностический отчёт"]
        action, ok = QInputDialog.getItem(self, "Диагностика GPU", "Действие", choices, editable=False)
        if not ok:
            return
        cache = self.owner.data_folder / "gpu-probes"
        if action == choices[-1]:
            filename, _ = QFileDialog.getSaveFileName(self, "Диагностический отчёт", "GPU.json", "JSON (*.json)")
            if filename:
                self.owner._start_job("Собираю диагностику GPU…", lambda _: dependencies_report(),
                                      lambda result: write_json(Path(filename), {**result, **self.diagnostic}))
            return
        if action in {choices[2], choices[4]}:
            model = QFileDialog.getExistingDirectory(self, "Папка готовой модели CTranslate2")
            if not model:
                return
            source, _ = QFileDialog.getOpenFileName(self, "Запись с речью в первых 8 секундах", "",
                                                    "Аудио и видео (*.wav *.mp3 *.m4a *.mp4 *.mkv *.webm)")
            if not source:
                return
            template = self.queue.template or self.current_template()
            values = template.controls if template else self.owner._values()

            def run(job):
                devices = ("cpu", "cuda") if action == choices[4] else ("cuda",)
                return {device: self._measure(lambda: speech_probe(Path(source), cache, Path(model), device=device,
                        alias=values.get("model", "turbo"), precision=values.get("precision", "auto")
                        if device == "cuda" else "auto", notify=job.notify)) for device in devices}
        elif action == choices[5]:
            try:
                _, options, style, cues, offsets = self.owner._render_context()
                number = self.owner.part_choice.currentData()
                plan = self.owner.plans[number]
                options = replace(options, gameplay_offset=offsets[number])
                local = local_subtitles(cues, plan, options.width, style)
                main, lower = self.owner.main_media, self.owner.lower_media
            except StudioError as error:
                self.status.setText(str(error))
                return

            def run(job):
                return {encoder: self._measure(lambda: benchmark_part(cache, main, lower, plan, options,
                                                                       style, local, encoder))
                        for encoder in ("libx264", "h264_nvenc")}
        elif action == choices[0]:
            def run(_):
                return dependencies_report()
        else:
            def run(_):
                encoders = ("libx264", "h264_nvenc") if action == choices[3] else ("h264_nvenc",)
                return {encoder: self._measure(lambda: encode_probe(cache, encoder)) for encoder in encoders}

        def ready(result):
            self.diagnostic[action] = result
            text = json.dumps(result, ensure_ascii=False, indent=2)
            window = QMessageBox(QMessageBox.Icon.Information, "Диагностика GPU", action, parent=self)
            window.setDetailedText(text)
            window.setInformativeText("Результаты можно сохранить в диагностический отчёт.")
            window.exec()

        self.owner._start_job("Проверяю аппаратное ускорение…", run, ready)

    @staticmethod
    def _measure(operation):
        try:
            return operation()
        except Cancelled:
            raise
        except (StudioError, OSError, RuntimeError) as error:
            return {"error": str(error)}
