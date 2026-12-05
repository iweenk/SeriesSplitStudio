"""Ручная разметка исключений на шкале исходной серии."""
import json
from dataclasses import asdict, replace
from fractions import Fraction
from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QTableWidgetItem, QVBoxLayout, QWidget

from ..errors import StudioError
from ..exclusions import CATEGORIES, Exclusion, parse_time, snap_interval
from .intro_panel import IntroAnalysis
from .project import load_exclusion
from .widgets import button, check, clock, combo


class SourceBar(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.setMinimumHeight(28)
        self.setToolTip("Щёлкните по исходной шкале. Цвет показывает активные исключения и кандидатов.")

    def paintEvent(self, _):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor("#23475a"))
        frames = self.owner.source_frames
        if not frames:
            return
        origin = frames.starts[0]
        scale = self.width() / float(frames.end - origin)
        for item in self.owner.project.exclusions:
            active = (item.enabled and item.confirmed
                      and (item.category != "op" or self.owner.intros.remove_op.isChecked())
                      and (item.category != "ed" or self.owner.intros.remove_ed.isChecked()))
            color = {"op": "#b56d46", "ed": "#925fc3"}.get(item.category, "#b44861") if active else "#777c88"
            x = float(item.start - origin) * scale
            painter.fillRect(QRectF(x, 2, max(1, float(item.end - item.start) * scale), self.height() - 4),
                             QColor(color))
        position = self.owner.source_position
        x = round(float(position - origin) * scale)
        painter.setPen(QColor("#f5f7fa"))
        painter.drawLine(x, 0, x, self.height())

    def mousePressEvent(self, event):
        frames = self.owner.source_frames
        if frames:
            ratio = Fraction(str(max(0, min(1, event.position().x() / self.width()))))
            self.owner.jump_source(frames.starts[0] + (frames.end - frames.starts[0]) * ratio)


class ExclusionPanel(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.remove_op = owner.controls.add("remove_op", check("Удалять опенинг", True))
        self.remove_ed = owner.controls.add("remove_ed", check("Удалять эндинг", True))
        self.method = owner.controls.add("intro_method", combo(("Ручная разметка", "manual"),
                                                               ("По образцам", "sample"),
                                                               ("Сравнение серий", "compare")))
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.bar = SourceBar(owner)
        self.table = owner.make_table(["Категория", "Образец", "Начало", "Конец", "Длит.", "Оценка", "Статус", "Вкл."])
        self.table.itemChanged.connect(self._toggle)
        self.table.setMinimumHeight(155)
        self.table.cellDoubleClicked.connect(lambda *_: self._populate())
        self.start = QLineEdit("0")
        self.end = QLineEdit("0")
        self.category = combo(*[(name, key) for key, name in CATEGORIES.items()])
        self.name = QLineEdit()
        form = QFormLayout()
        form.addRow("Метод", self.method)
        form.addRow("Начало", self._with(self.start, button("Отметить начало", lambda: self.mark(self.start))))
        form.addRow("Конец", self._with(self.end, button("Отметить конец", lambda: self.mark(self.end))))
        form.addRow("Категория", self.category)
        form.addRow("Название", self.name)
        flags = QHBoxLayout()
        flags.addWidget(self.remove_op)
        flags.addWidget(self.remove_ed)
        self.layout = QVBoxLayout(self)
        self.layout.addLayout(flags)
        self.layout.addWidget(self.summary)
        self.layout.addWidget(self.bar)
        self.layout.addWidget(self.table)
        self.layout.addLayout(form)
        self._buttons(("Добавить исключаемый фрагмент", self.add), ("Изменить", self.edit), ("Удалить", self.delete))
        self._buttons(("Перейти к началу", lambda: self.jump(False)), ("Перейти к концу", lambda: self.jump(True)),
                      ("Просмотреть границы", self.preview_bounds))
        self._buttons(("Подтвердить", lambda: self.confirm(True)), ("Отменить исключение", lambda: self.confirm(False)),
                      ("Сбросить все…", self.reset))
        self._buttons(("Сохранить шаблон…", self.save_template), ("Применить шаблон…", self.apply_template))
        self.analysis = IntroAnalysis(owner, self)
        self.layout.addWidget(self.analysis)
        self.method.currentIndexChanged.connect(self._method_changed)
        self._method_changed()

    def _method_changed(self):
        self.analysis.show_method(self.method.currentData())

    @staticmethod
    def _with(*widgets):
        row = QHBoxLayout()
        for widget in widgets:
            row.addWidget(widget)
        return row

    def _buttons(self, *buttons):
        self.layout.addLayout(self._with(*(button(name, action) for name, action in buttons)))

    def refresh(self):
        items = self.owner.project.exclusions
        row = self.table.currentRow()
        self.table.blockSignals(True)
        self.table.setRowCount(len(items))
        for index, item in enumerate(items):
            score = f"{item.score:.2f}" if item.score is not None else "—"
            status = "Подтверждён" if item.confirmed else ("Уверенный" if item.strong else "Проверить")
            values = (CATEGORIES[item.category], item.name, clock(item.start), clock(item.end),
                      clock(item.end - item.start), score, status)
            for column, value in enumerate(values):
                self.table.setItem(index, column, QTableWidgetItem(value))
            enabled = QTableWidgetItem()
            enabled.setFlags(enabled.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            enabled.setCheckState(Qt.CheckState.Checked if item.enabled else Qt.CheckState.Unchecked)
            self.table.setItem(index, 7, enabled)
        if 0 <= row < len(items):
            self.table.selectRow(row)
        self.table.blockSignals(False)
        frames = self.owner.source_frames
        timeline = self.owner.clean
        length = frames.end - frames.starts[0] if frames else 0
        self.summary.setText(
            f"Исходник {clock(length)} · исключено {clock(timeline.removed if timeline else 0)} · "
            f"сюжет {clock(length - timeline.removed if timeline else length)}\n"
            f"Кандидаты {sum(not item.confirmed for item in items)} · подтверждены "
            f"{sum(item.confirmed for item in items)} · частей {len(self.owner.parts)}"
        )
        self.bar.update()

    def _selected(self):
        row = self.table.currentRow()
        return row if 0 <= row < len(self.owner.project.exclusions) else None

    def _toggle(self, cell):
        if cell.column() == 7:
            items = self.owner.project.exclusions.copy()
            items[cell.row()] = replace(items[cell.row()], enabled=cell.checkState() == Qt.CheckState.Checked)
            self._apply(items)

    def mark(self, field):
        field.setText(clock(self.owner.current_source_time()))

    def _entered(self):
        return Exclusion(parse_time(self.start.text()), parse_time(self.end.text()),
                         self.category.currentData(), self.name.text().strip())

    def _populate(self):
        row = self._selected()
        if row is not None:
            item = self.owner.project.exclusions[row]
            self.start.setText(clock(item.start))
            self.end.setText(clock(item.end))
            self.category.setCurrentIndex(self.category.findData(item.category))
            self.name.setText(item.name)

    def _apply(self, items):
        try:
            self.owner.set_exclusions(items)
        except StudioError as error:
            self.owner.show_error(str(error))
            self.refresh()

    def add(self):
        try:
            self._apply([*self.owner.project.exclusions, self._entered()])
        except StudioError as error:
            self.owner.show_error(str(error))

    def edit(self):
        row = self._selected()
        if row is None:
            return
        items = self.owner.project.exclusions.copy()
        try:
            old = items[row]
            items[row] = replace(self._entered(), confirmed=old.confirmed, enabled=old.enabled, score=old.score, strong=old.strong)
            self._apply(items)
        except StudioError as error:
            self.owner.show_error(str(error))

    def delete(self):
        row = self._selected()
        if row is not None:
            items = self.owner.project.exclusions.copy()
            del items[row]
            self._apply(items)

    def confirm(self, confirmed):
        row = self._selected()
        if row is not None:
            items = self.owner.project.exclusions.copy()
            items[row] = replace(items[row], confirmed=confirmed)
            self._apply(items)

    def jump(self, end):
        row = self._selected()
        if row is not None:
            selected = self.owner.project.exclusions[row]
            self.owner.jump_source(selected.end if end else selected.start)

    def preview_bounds(self):
        row = self._selected()
        if row is not None:
            item = self.owner.project.exclusions[row]
            self.owner.preview_boundary(item)

    def reset(self):
        if QMessageBox.question(self, "Исключения", "Сбросить все исключаемые интервалы?") == QMessageBox.StandardButton.Yes:
            self._apply([])

    def save_template(self):
        filename, _ = QFileDialog.getSaveFileName(self, "Сохранить шаблон тайм-кодов", "", "JSON (*.json)")
        if not filename:
            return
        try:
            items = [asdict(item) for item in self.owner.project.exclusions if item.confirmed]
            Path(filename).write_text(json.dumps({"version": 1, "intervals": items}, default=str, ensure_ascii=False),
                                      encoding="utf-8")
        except OSError as error:
            self.owner.show_error(str(error))

    def apply_template(self):
        filename, _ = QFileDialog.getOpenFileName(self, "Применить шаблон тайм-кодов", "", "JSON (*.json)")
        if not filename:
            return
        try:
            data = json.loads(Path(filename).read_text(encoding="utf-8-sig"))
            if data["version"] != 1:
                raise StudioError("Неизвестный формат шаблона.")
            items = [replace(load_exclusion(item), confirmed=False) for item in data["intervals"]]
            self._apply([*self.owner.project.exclusions, *items])
        except (OSError, ValueError, TypeError, KeyError, StudioError) as error:
            self.owner.show_error(str(error))
