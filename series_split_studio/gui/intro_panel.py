"""Библиотеки заставок и фоновые задания аудиопоиска."""
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import (
    QDialog, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QMessageBox, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ..errors import StudioError
from ..exclusions import CATEGORIES, Exclusion, parse_time, snap_interval
from ..fingerprints import analyse, audio_source, find_matches
from ..intro_library import Library, load_library, make_sample, save_library
from ..recurrences import compare_episodes
from ..tools import Cancelled
from .widgets import Preview, button, check, clock, combo, integer


class ComparisonDialog(QDialog):
    def __init__(self, owner, groups):
        super().__init__(owner)
        self.setWindowTitle("Повторяющиеся фрагменты · проверьте границы")
        self.resize(850, 570)
        self.selected = None
        self.pending = None
        self.stop_timer = QTimer(self)
        self.stop_timer.setSingleShot(True)
        self.rows = [(number, group.category, item) for number, group in enumerate(groups, 1)
                     for item in group.items]
        self.table = owner.make_table(["Группа", "Предположение", "Серия", "Начало", "Конец", "Оценка"])
        self.table.setRowCount(len(self.rows))
        for index, (number, category, item) in enumerate(self.rows):
            for column, value in enumerate((str(number), CATEGORIES[category], item.path.name,
                                            clock(item.start), clock(item.end), f"{item.score:.2f}")):
                self.table.setItem(index, column, QTableWidgetItem(value))
        self.table.selectRow(0)
        self.preview = Preview()
        self.preview.player.mediaStatusChanged.connect(self._loaded)
        self.stop_timer.timeout.connect(self.preview.player.pause)
        self.preview.image.setText("Выберите фрагмент для проверки")
        self.preview.failed.connect(lambda message: owner.show_error(message))
        layout = QVBoxLayout(self)
        layout.addWidget(self.table)
        layout.addWidget(self.preview, 1)
        row = QHBoxLayout()
        for text, action in (("Проверить начало", lambda: self._play(False)),
                             ("Проверить конец", lambda: self._play(True)),
                             ("Сохранить как образец…", self._save), ("Закрыть", self.reject)):
            row.addWidget(button(text, action))
        layout.addLayout(row)
        self.finished.connect(lambda _: self.preview.clear())

    def _play(self, end):
        row = self.table.currentRow()
        if row < 0:
            return
        _, _, item = self.rows[row]
        point = item.end if end else item.start
        self.pending = round(1000 * max(0, point - 2))
        self.stop_timer.stop()
        self.preview.play_clip(item.path, 0, 0)

    def _loaded(self, status):
        if self.pending is not None and status in {QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia}:
            self.preview.player.setPosition(self.pending)
            self.pending = None
            self.stop_timer.start(4500)

    def _save(self):
        row = self.table.currentRow()
        if row >= 0:
            _, category, item = self.rows[row]
            self.selected = category, item
            self.accept()


class IntroAnalysis(QWidget):
    def __init__(self, owner, manual):
        super().__init__()
        self.owner, self.manual = owner, manual
        self.folder = owner.data_folder / "intro-libraries"
        self.cache = owner.data_folder / "intro-cache"
        self.library = owner.controls.add("intro_library", combo(("Выберите библиотеку", "")))
        self.area = owner.controls.add("intro_area", combo(("Вся серия", "all"),
                    ("Начальные 10 мин для OP, последние 10 мин для ED", "typical"), ("Свои границы", "custom")))
        self.begin = owner.controls.add("intro_search_start", QLineEdit("0"))
        self.end = owner.controls.add("intro_search_end", QLineEdit("00:10:00"))
        self.auto = owner.controls.add("intro_auto", check("Автоматически принимать уверенные совпадения"))
        self.confirm = check("Подтверждать найденные интервалы перед удалением", True)
        self.confirm.toggled.connect(lambda checked: self.auto.setChecked(not checked))
        self.auto.toggled.connect(lambda checked: self.confirm.setChecked(not checked))
        self.minimum = owner.controls.add("intro_min", integer(4, 600, 30, " с"))
        self.maximum = owner.controls.add("intro_max", integer(4, 600, 180, " с"))
        self.status = QLabel("Сомнительные и повторные совпадения требуют проверки.")
        self.status.setWordWrap(True)
        self.form = QFormLayout()
        self.form.addRow("Библиотека", self.library)
        self.form.addRow(self._row(("Создать…", self.create), ("Импорт…", self.import_library),
                                   ("Экспорт…", self.export_library), ("Образцы…", self.manage)))
        self.form.addRow(self._row(("Сохранить как образец…", self.save_marked),
                                   ("Добавить из файла…", self.save_external)))
        self.form.addRow("Область поиска", self.area)
        self.form.addRow("Своя область · от", self.begin)
        self.form.addRow("до", self.end)
        self.form.addRow(self.confirm)
        self.form.addRow(self.auto)
        self.form.addRow(self.status)
        self.form.addRow(button("Найти заставки", self.search, primary=True))
        self.comparison = QWidget()
        compare = QFormLayout(self.comparison)
        compare.addRow("От", self.minimum)
        compare.addRow("До", self.maximum)
        compare.addRow(button("Сравнить серии…", self.compare))
        layout = QVBoxLayout(self)
        self.library_widget = QWidget()
        self.library_widget.setLayout(self.form)
        layout.addWidget(self.library_widget)
        layout.addWidget(self.comparison)
        self.area.currentIndexChanged.connect(self._area_changed)
        self._area_changed()
        self.refresh()

    @staticmethod
    def _row(*items):
        widget = QWidget()
        row = QHBoxLayout(widget)
        row.setContentsMargins(0, 0, 0, 0)
        for text, action in items:
            row.addWidget(button(text, action))
        return widget

    def show_method(self, method):
        self.library_widget.setVisible(method != "manual")
        self.comparison.setVisible(method == "compare")

    def _area_changed(self):
        enabled = self.area.currentData() == "custom"
        self.begin.setEnabled(enabled)
        self.end.setEnabled(enabled)

    def refresh(self, selected=None):
        current = selected if selected is not None else self.library.currentData()
        self.library.blockSignals(True)
        self.library.clear()
        self.library.addItem("Выберите библиотеку", "")
        for path in sorted(self.folder.glob("*.json")):
            try:
                library = load_library(path)
            except StudioError:
                continue
            self.library.addItem(f"{library.series} · сезон {library.season}", library.id)
        self.library.setCurrentIndex(max(0, self.library.findData(current)))
        self.library.blockSignals(False)

    def _library(self):
        selected = self.library.currentData()
        if not selected:
            raise StudioError("Создайте или выберите библиотеку.")
        return load_library(self.folder / f"{selected}.json")

    def create(self):
        name, ok = QInputDialog.getText(self, "Библиотека", "Название сериала")
        if not ok:
            return
        season, ok = QInputDialog.getInt(self, "Библиотека", "Номер сезона", 1, 1, 999)
        if ok:
            try:
                library = Library(name, season)
                self._store(library)
            except StudioError as error:
                self.owner.show_error(str(error))

    def _store(self, library):
        save_library(self.folder / f"{library.id}.json", library)
        self.refresh(library.id)
        self.status.setText(f"Библиотека сохранена · образцов: {len(library.samples)}")

    def import_library(self):
        path, _ = QFileDialog.getOpenFileName(self, "Импортировать библиотеку", "", "JSON (*.json)")
        if path:
            try:
                library = load_library(Path(path))
                if (self.folder / f"{library.id}.json").exists():
                    library = load_library(Path(path), new_id=True)
                self._store(library)
            except StudioError as error:
                self.owner.show_error(str(error))

    def export_library(self):
        try:
            library = self._library()
            path, _ = QFileDialog.getSaveFileName(self, "Экспортировать библиотеку", "Заставки.json", "JSON (*.json)")
            if path:
                save_library(Path(path), library)
        except StudioError as error:
            self.owner.show_error(str(error))

    def manage(self):
        try:
            library = self._library()
            if not library.samples:
                raise StudioError("В библиотеке ещё нет образцов.")
            titles = [f"{i + 1}. {item.name} · {'включён' if item.enabled else 'выключен'}"
                      for i, item in enumerate(library.samples)]
            name, ok = QInputDialog.getItem(self, "Образцы", "Выберите образец", titles, editable=False)
            if not ok:
                return
            index = titles.index(name)
            item = library.samples[index]
            toggle = "Выключить" if item.enabled else "Включить"
            action, ok = QInputDialog.getItem(self, "Образец", "Действие",
                                             ["Переименовать", toggle, "Удалить"], editable=False)
            if not ok:
                return
            if action == "Переименовать":
                title, ok = QInputDialog.getText(self, "Образец", "Название", text=item.name)
                if not ok or not title.strip():
                    return
                library.samples[index] = replace(item, name=title.strip())
            elif action == toggle:
                library.samples[index] = replace(item, enabled=not item.enabled)
            elif QMessageBox.question(self, "Библиотека", f"Удалить образец «{item.name}»?") == QMessageBox.StandardButton.Yes:
                del library.samples[index]
            else:
                return
            self._store(library)
        except StudioError as error:
            self.owner.show_error(str(error))

    def _check(self, job):
        if job.cancelled.is_set():
            raise Cancelled()

    def _analyse(self, job, source, index=0, total=1):
        job.encoding(index, total, float(source.duration))

        def progress(done, all_rows):
            self._check(job)
            job.update_progress.emit(round(100 * (index + done / all_rows) / total), "")

        return analyse(source, self.cache, job.notify, progress)

    def save_marked(self):
        try:
            if not self.owner.main_media:
                raise StudioError("Сначала откройте исходную серию.")
            row = self.manual._selected()
            item = self.owner.project.exclusions[row] if row is not None else self.manual._entered()
            item = snap_interval(item, self.owner.source_frames)
            self._add_sample(self.owner.main_media.path, item.start, item.end, item.category, item.name)
        except StudioError as error:
            self.owner.show_error(str(error))

    def save_external(self):
        path, _ = QFileDialog.getOpenFileName(self, "Выберите аудио или видео заставки", "",
                                             "Аудио и видео (*.wav *.mp3 *.m4a *.flac *.ogg *.aac *.mp4 *.mkv *.mov *.webm)")
        if path:
            self._add_sample(Path(path), Fraction(), None, "op", Path(path).stem)

    def _add_sample(self, path, start, end, category, name=""):
        try:
            library = self._library()
        except StudioError as error:
            self.owner.show_error(str(error))
            return
        labels = ["Опенинг (OP)", "Эндинг (ED)"]
        label, ok = QInputDialog.getItem(self, "Образец", "Категория", labels, int(category == "ed"), False)
        if not ok:
            return
        title, ok = QInputDialog.getText(self, "Образец", "Название", text=name or label)
        if not ok:
            return
        notes, ok = QInputDialog.getText(self, "Образец", "Примечание (необязательно)")
        if not ok:
            return
        requested = self.owner._values()["audio"] if self.owner.main_media and path == self.owner.main_media.path else None

        def work(job):
            source = audio_source(path, requested)
            features = self._analyse(job, source)
            return make_sample(title, "op" if label == labels[0] else "ed", start,
                               end if end is not None else source.duration, path, features, notes)

        def finished(sample):
            library.samples.append(sample)
            self._store(library)

        self.owner._start_job("Сохраняю аудиообразец…", work, finished)

    def search(self):
        try:
            library = self._library()
            values = self.owner._values()
            main, frames = self.owner.main_media, self.owner.source_frames
            if not main:
                raise StudioError("Сначала откройте исходную серию.")
            samples = [sample for sample in library.samples if sample.enabled and values[f"remove_{sample.category}"]]
            if not samples:
                raise StudioError("Нет включённых образцов выбранных категорий.")
            region = (frames.starts[0], frames.end)
            if values["intro_area"] == "custom":
                region = (parse_time(values["intro_search_start"]), parse_time(values["intro_search_end"]))
                if not frames.starts[0] <= region[0] < region[1] <= frames.end:
                    raise StudioError("Область поиска должна находиться внутри исходной серии.")
        except StudioError as error:
            self.owner.show_error(str(error))
            return

        def work(job):
            features = self._analyse(job, audio_source(main.path, values["audio"]))
            candidates = []
            repeated = False
            for index, sample in enumerate(samples, 1):
                job.notify(f"Сопоставление · образец {index} из {len(samples)}")
                bounds = region
                if values["intro_area"] == "typical":
                    bounds = ((region[0], min(region[1], region[0] + 600)) if sample.category == "op"
                              else (max(region[0], region[1] - 600), region[1]))
                hits = find_matches(features, sample.matrix(), sample.duration, sample.offset,
                                    ((frames.starts[0], frames.end),))
                repeated |= len(hits) > 1
                for hit in hits:
                    if bounds[0] <= hit.start < hit.end <= bounds[1]:
                        item = Exclusion(hit.start, hit.end, sample.category, sample.name,
                                         confirmed=False, score=hit.score, strong=hit.strong and len(hits) == 1)
                        try:
                            candidates.append(snap_interval(item, frames, inward=True))
                        except StudioError:
                            continue
                job.update_progress.emit(round(100 * index / len(samples)), "")
            return candidates, repeated

        def finished(data):
            candidates, repeated = data
            existing = self.owner.project.exclusions
            if not candidates:
                self.status.setText("Совпадения не найдено. Разметка серии сохранена.")
                return
            unique = [item for item in candidates if sum(other.category == item.category for other in candidates) == 1]
            proposed = [replace(item, confirmed=True) if values["intro_auto"] and item.strong and item in unique
                        else item for item in candidates]
            # Повторный запуск сохраняет уже проверенные совпадения.
            additions = [item for item in proposed if not any((old.start, old.end, old.category) ==
                         (item.start, item.end, item.category) for old in existing)]
            try:
                self.owner.set_exclusions([*existing, *additions])
            except StudioError:
                self.owner.set_exclusions([*existing, *(replace(item, confirmed=False) for item in additions)])
            notice = " · обнаружены повторы, проверьте сюжет" if repeated else ""
            self.status.setText(f"Найдено: {len(candidates)}{notice}")
            if not self.owner.plan_error:
                self.owner._set_status(self.status.text())

        self.owner._start_job("Ищу заставки…", work, finished)

    def compare(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Выберите серии одного сезона", "",
                                               "Видео (*.mp4 *.mkv *.mov *.webm *.avi)")
        paths = list(dict.fromkeys(Path(file).resolve() for file in files))
        if not paths:
            return
        minimum, maximum = Fraction(self.minimum.value()), Fraction(self.maximum.value())
        if len(paths) < 2 or minimum > maximum:
            self.owner.show_error("Выберите хотя бы две серии и корректный диапазон.")
            return
        values = self.owner._values()
        main = self.owner.main_media

        def work(job):
            episodes = {}
            for index, path in enumerate(paths):
                job.notify(f"Серия {index + 1} из {len(paths)} · {path.name}")
                track = values["audio"] if main and path == main.path else None
                episodes[path] = self._analyse(job, audio_source(path, track), index, len(paths))

            def progress(done, total):
                job.notify(f"Сравнение пар серий · {done} из {total}")
                job.update_progress.emit(round(100 * done / total), "")

            return compare_episodes(episodes, minimum, maximum, progress, lambda: self._check(job))

        def finished(groups):
            self.status.setText(f"Групп повторов: {len(groups)}")
            self.owner._set_status(self.status.text())
            if groups:
                dialog = ComparisonDialog(self.owner, groups)
                if dialog.exec() == QDialog.DialogCode.Accepted:
                    category, item = dialog.selected
                    self._add_sample(item.path, item.start, item.end, category)

        self.owner._start_job("Сравниваю серии…", work, finished)
