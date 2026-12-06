from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFormLayout, QHBoxLayout, QLabel, QLineEdit, QScrollArea, QWidget, QVBoxLayout,
)

from ..advertisements import IMAGE_FORMATS, VIDEO_FORMATS
from ..speech import MODELS
from .editors import SubtitleTable
from .widgets import MediaBox, button, check, combo, integer

SOURCES = frozenset({".mp4", ".mkv", ".mov", ".avi", ".webm"})


def fields(owner, form, rows):
    for name, label, widget in rows:
        form.addRow(label, owner.controls.add(name, widget))


def form_panel():
    panel = QWidget()
    layout = QVBoxLayout(panel)
    layout.setAlignment(Qt.AlignmentFlag.AlignTop)
    form = QFormLayout()
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
    layout.addLayout(form)
    return panel, layout, form


def scroll(panel):
    widget = QScrollArea()
    widget.setWidgetResizable(True)
    widget.setWidget(panel)
    return widget


def media_panel(owner):
    panel = QWidget()
    layout = QVBoxLayout(panel)
    layout.setAlignment(Qt.AlignmentFlag.AlignTop)
    owner.main_box = MediaBox("Основное видео", SOURCES)
    owner.lower_box = MediaBox("Дополнительное видео", SOURCES)
    owner.assets_box = MediaBox("Рекламные материалы", IMAGE_FORMATS | VIDEO_FORMATS, multiple=True)
    for name, widget in (("main", owner.main_box), ("lower", owner.lower_box), ("assets", owner.assets_box)):
        widget.added.connect(lambda paths, key=name: owner.add_files(key, paths))
        widget.removed.connect(lambda path, key=name: owner.remove_file(key, path))
        layout.addWidget(widget)
    row = QFormLayout()
    owner.audio = owner.controls.add("audio", combo(("Первая аудиодорожка", None)))
    row.addRow("Озвучка сюжета", owner.audio)
    layout.insertLayout(1, row)
    return scroll(panel)


def montage_panel(owner):
    panel, layout, form = form_panel()
    fields(owner, form, (
        ("split", "Нарезка", combo(("Равные части", "count"), ("По длительности", "duration"))),
        ("count", "Количество частей", integer(1, 9999, 3)),
        ("minutes", "Минуты", integer(0, 3600, 3)),
        ("seconds", "Секунды", integer(0, 59, 0)),
        ("spread", "", check("Равномерно распределить остаток")),
        ("top_percent", "Высота сюжета", integer(25, 75, 50, " %")),
        ("top_x", "Сдвиг сюжета", integer(-100, 100, 0, " %")),
        ("top_zoom", "Масштаб сюжета", integer(100, 300, 100, " %")),
        ("bottom_x", "Сдвиг геймплея", integer(-100, 100, 0, " %")),
        ("bottom_zoom", "Масштаб геймплея", integer(100, 300, 100, " %")),
    ))
    form.addRow("", button("Сбросить кадрирование", owner.reset_crop))
    fields(owner, form, (
        ("loop", "", check("Зацикливать дополнительное видео", True)),
        ("offset_mode", "Старт геймплея", combo(("С начала каждой части", "restart"),
                                             ("Продолжать между частями", "continue"),
                                             ("Случайная позиция", "random"))),
        ("mute", "", check("Отключить звук геймплея", True)),
        ("volume", "Громкость геймплея", integer(0, 100, 70, " %")),
    ))
    return scroll(panel)


def subtitles_panel(owner):
    panel, layout, form = form_panel()
    language = combo(("Автоопределение", "auto"), ("Русский (ru)", "ru"), ("Английский (en)", "en"),
                     ("Испанский (es)", "es"), ("Французский (fr)", "fr"), ("Немецкий (de)", "de"))
    language.setEditable(True)
    language.setInsertPolicy(language.InsertPolicy.NoInsert)
    fields(owner, form, (
        ("subtitles", "", check("Встраивать субтитры", True)),
        ("language", "Язык", language),
        ("model", "Модель", combo(*[(name, name) for name in ("small", "turbo", "medium", "large-v3")
                                   if name in MODELS])),
        ("device", "Устройство", combo(("Автоматически", "auto"), ("CPU", "cpu"), ("CUDA", "cuda"))),
        ("vad", "", check("Фильтровать паузы (VAD)", True)),
        ("offline", "", check("Только локальная модель")),
    ))
    owner.subtitle_source = combo(("Нет встроенной дорожки", None))
    form.addRow("Дорожка в видео", owner.subtitle_source)
    model = QHBoxLayout()
    model.addWidget(owner.controls.add("model_dir", QLineEdit()))
    model.addWidget(button("Папка…", owner.choose_model))
    form.addRow("Локальная модель", model)
    row = QHBoxLayout()
    owner.transcribe_button = button("Создать субтитры", owner.ask_transcription, primary=True)
    row.addWidget(owner.transcribe_button)
    row.addWidget(button("Импорт SRT/ASS…", owner.choose_subtitles))
    layout.addLayout(row)
    row = QHBoxLayout()
    row.addWidget(button("Загрузить дорожку", owner.load_embedded))
    row.addWidget(button("Сохранить SRT…", owner.choose_save_srt))
    row.addWidget(button("Очистить", owner.clear_subtitles))
    layout.addLayout(row)
    owner.subtitle_notice = QLabel()
    owner.subtitle_notice.setWordWrap(True)
    owner.subtitle_notice.hide()
    layout.addWidget(owner.subtitle_notice)
    owner.subtitle_table = SubtitleTable()
    layout.addWidget(owner.subtitle_table)
    style = QFormLayout()
    fields(owner, style, (
        ("font", "Шрифт", QLineEdit("Arial")),
        ("size", "Размер", integer(16, 120, 58)),
        ("color", "Цвет текста", QLineEdit("#FFFFFF")),
        ("bold", "", check("Жирный текст", True)),
        ("outline_color", "Цвет обводки", QLineEdit("#000000")),
        ("outline", "Толщина обводки", integer(0, 16, 4)),
        ("shadow", "Тень", integer(0, 16, 0)),
        ("background", "Цвет подложки", QLineEdit("#000000")),
        ("background_opacity", "Непрозрачность подложки", integer(0, 100, 0, " %")),
        ("margin", "Выше нижнего края сюжета", integer(16, 640, 64, " px")),
        ("alignment", "Выравнивание", combo(("По центру", "center"), ("Слева", "left"), ("Справа", "right"))),
    ))
    layout.addLayout(style)
    return scroll(panel)


def ads_panel(owner):
    panel, layout, form = form_panel()
    owner.ad_table = owner.make_table(["Часть", "Сюжетное время", "Длительность", "Материал"])
    owner.ad_table.setMinimumHeight(170)
    owner.ad_table.cellDoubleClicked.connect(owner.edit_ad)
    layout.addWidget(owner.ad_table)
    owner.ad_add_button = button("Добавить в выбранной точке", owner.new_ad, primary=True)
    row = QHBoxLayout()
    row.addWidget(owner.ad_add_button)
    row.addWidget(button("Перейти", owner.jump_ad))
    layout.addLayout(row)
    row = QHBoxLayout()
    for title, action in (("Изменить…", owner.edit_ad), ("Дублировать…", owner.duplicate_ad),
                          ("Удалить", owner.remove_ad)):
        row.addWidget(button(title, action))
    layout.addLayout(row)
    fields(owner, form, (("limit", "Лимит выпуска, с (0 — без лимита)", integer(0, 360000, 0)),))
    return scroll(panel)


def export_panel(owner):
    panel, layout, form = form_panel()
    folder = QHBoxLayout()
    folder.addWidget(owner.controls.add("output", QLineEdit(str(Path.home() / "Videos" / "SeriesSplitStudio"))))
    folder.addWidget(button("Выбрать…", owner.choose_output))
    form.addRow("Папка назначения", folder)
    fields(owner, form, (
        ("name", "Базовое имя", QLineEdit("Series")),
        ("height", "Разрешение", combo(("1080 × 1920", 1920), ("720 × 1280", 1280))),
        ("fps", "Частота кадров", combo(*[(str(rate), rate) for rate in (30, 24, 25, 60)])),
        ("quality", "Качество", combo(("Стандартное", "standard"), ("Высокое", "high"), ("Экономичное", "low"))),
        ("encoder", "Кодировщик", combo(("H.264 · CPU (libx264)", "libx264"))),
        ("sidecars", "", check("Сохранять отдельные SRT")),
    ))
    form.addRow("", button("Проверить NVIDIA NVENC", owner.check_encoder))
    ffmpeg = QHBoxLayout()
    ffmpeg.addWidget(owner.controls.add("ffmpeg", QLineEdit()))
    ffmpeg.addWidget(button("Папка…", owner.choose_ffmpeg))
    form.addRow("FFmpeg · папка bin", ffmpeg)
    note = QLabel("Пустое поле FFmpeg использует системный PATH. Журнал доступен из верхней панели.")
    note.setWordWrap(True)
    note.setObjectName("muted")
    layout.addWidget(note)
    return scroll(panel)
