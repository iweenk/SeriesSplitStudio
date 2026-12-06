import os
import sys
from fractions import Fraction
from pathlib import Path

import pytest

if sys.platform.startswith("linux") and not os.getenv("DISPLAY") and not os.getenv("WAYLAND_DISPLAY"):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QDialog, QFileDialog

from series_split_studio.advertisements import Advertisement
from series_split_studio.gui.editors import AdvertisementDialog
from series_split_studio.gui.theme import STYLE
from series_split_studio.gui.window import StudioWindow
from series_split_studio.media import probe
from series_split_studio.subtitles import Cue, import_file
from test_video import ffmpeg


@pytest.fixture
def studio(qapp, qtbot, tmp_path):
    qapp.setStyle("Fusion")
    qapp.setStyleSheet(STYLE)
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    window = StudioWindow(settings, tmp_path)
    qtbot.addWidget(window)
    window.show()
    return window


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    directory = tmp_path_factory.mktemp("Клипы с пробелами")
    main = directory / "Сюжет.mp4"
    lower = directory / "Геймплей.mp4"
    ad = directory / "Реклама.png"
    srt = directory / "Субтитры.srt"
    ffmpeg("-f", "lavfi", "-i", "color=red:s=160x90:r=30:d=3,drawbox=x=90:y=0:w=70:h=90:c=blue:t=fill",
           "-f", "lavfi", "-i", "sine=f=440:r=48000:d=3", "-c:v", "libx264",
           "-threads", "1", "-c:a", "aac", str(main))
    ffmpeg("-f", "lavfi", "-i", "color=green:s=90x160:r=30:d=0.8,drawbox=c=yellow:t=fill:enable='gte(t,0.4)'",
           "-f", "lavfi", "-i", "sine=f=880:r=48000:d=0.8", "-c:v", "libx264",
           "-threads", "1", "-c:a", "aac", str(lower))
    ffmpeg("-f", "lavfi", "-i", "color=white:s=120x100", "-frames:v", "1", "-threads", "1", str(ad))
    srt.write_text("1\n00:00:00,300 --> 00:00:01,100\nПривет мир\n", encoding="utf-8")
    return main, lower, ad, srt


def load_pair(studio, qtbot, files):
    for key, path in zip(("main", "lower"), files):
        with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
            studio.add_files(key, [path])


def test_main_window_metadata_and_split_controls(studio, qtbot, files, monkeypatch):
    assert studio.windowTitle() == "Series Split Studio"
    assert studio.tabs.count() == 7
    assert studio.tabs.tabText(studio.batch_tab) == "Очередь"
    studio.resize(1000, 620)
    assert studio.height() <= 620
    assert not studio.export_all_button.isEnabled()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(files[0]), ""))
    with qtbot.waitSignal(studio.job_completed, timeout=10000):
        qtbot.mouseClick(studio.main_box.choose, Qt.MouseButton.LeftButton)
    assert "160 × 90" in studio.main_box.description.text()
    assert "Сюжет.mp4" in studio.main_box.description.text()
    assert studio.audio.count() == 2
    assert studio.part_table.rowCount() == 3
    split = studio.controls.items["split"]
    split.setCurrentIndex(split.findData("duration"))
    studio.controls.items["seconds"].setValue(2)
    studio.controls.items["minutes"].setValue(0)
    assert studio.part_table.rowCount() == 2
    assert studio.part_table.item(0, 3).text() == "2.000"
    studio.controls.items["seconds"].setValue(0)
    assert studio.part_table.rowCount() == 0
    assert "должна быть" in studio.status.text()


def test_advertisement_dialog_and_timeline_edit(studio, qtbot, files, monkeypatch):
    load_pair(studio, qtbot, files)
    with qtbot.waitSignal(studio.job_completed, timeout=10000):
        studio.add_files("assets", [files[2]])
    studio.tabs.setCurrentIndex(3)
    studio.seek(100)

    def accepted(dialog):
        dialog.at.setValue(0.25)
        dialog.duration.setValue(0.5)
        dialog._submit()
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(AdvertisementDialog, "exec", accepted)
    qtbot.mouseClick(studio.ad_add_button, Qt.MouseButton.LeftButton)
    assert studio.project.ads[0].at == Fraction(1, 4)
    assert studio.part_table.item(0, 4).text() == "1.500"
    assert len(studio.timeline.plan.pauses) == 1
    studio.ad_table.selectRow(0)
    studio.jump_ad()
    assert abs(studio.position_ms - 250) <= 17
    studio.remove_ad()
    assert studio.ad_table.rowCount() == 0
    assert studio.part_table.item(0, 4).text() == "1.000"


def test_project_round_trip_and_preferences(studio, qtbot, tmp_path, files):
    load_pair(studio, qtbot, files)
    with qtbot.waitSignal(studio.job_completed, timeout=10000):
        studio.load_subtitles(files[3])
    studio.subtitle_table.item(0, 2).setText("Изменённый текст")
    studio.controls.items["top_percent"].setValue(62)
    studio.controls.items["top_zoom"].setValue(135)
    path = tmp_path / "Первый проект.json"
    studio.save_to(path)
    studio.new_project()
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.open_project(path)
    assert studio.subtitle_table.item(0, 2).text() == "Изменённый текст"
    assert studio.controls.items["top_percent"].value() == 62
    assert studio.controls.items["top_zoom"].value() == 135
    assert studio.main_media.path == files[0]
    studio.close()
    another = StudioWindow(studio.settings, tmp_path)
    qtbot.addWidget(another)
    assert another.controls.items["top_percent"].value() == 62
    another.close()


def test_real_gui_export_and_preview_with_ad_and_subtitles(studio, qtbot, tmp_path, files):
    load_pair(studio, qtbot, files)
    with qtbot.waitSignal(studio.job_completed, timeout=10000):
        studio.add_files("assets", [files[2]])
    with qtbot.waitSignal(studio.job_completed, timeout=10000):
        studio.load_subtitles(files[3])
    studio.controls.items["count"].setValue(1)
    studio.controls.items["height"].setCurrentIndex(1)
    studio.controls.items["sidecars"].setChecked(True)
    studio.controls.items["top_percent"].setValue(60)
    studio.controls.items["top_x"].setValue(100)
    studio.controls.items["output"].setText(str(tmp_path))
    studio.controls.items["name"].setText("Готовый ролик")
    studio.apply_ad(Advertisement(files[2], 1, Fraction("0.5"), Fraction("0.6"), rect=(240, 240, 360, 360)))
    studio.seek(800)
    with qtbot.waitSignal(studio.job_completed, timeout=45000, check_params_cb=lambda _, ok: ok):
        qtbot.mouseClick(studio.frame_button, Qt.MouseButton.LeftButton)
    assert not studio.preview.pixmap.isNull()
    assert studio.preview.pixmap.size().height() == 640
    messages = []
    studio.progress_reported.connect(lambda value, speed: messages.append((value, speed)))
    with qtbot.waitSignal(studio.job_completed, timeout=90000, check_params_cb=lambda _, ok: ok):
        qtbot.mouseClick(studio.export_one_button, Qt.MouseButton.LeftButton)
    result = tmp_path / "Готовый ролик_Part_001.mp4"
    info = probe(result)
    assert (info.width, info.height, info.duration) == (720, 1280, Fraction("3.6"))
    assert any(value > 0 and speed for value, speed in messages)
    assert import_file(result.with_suffix(".srt")) == (
        Cue(Fraction("0.3"), Fraction("0.5"), "Привет мир"),
        Cue(Fraction("1.1"), Fraction("1.7"), "Привет мир"),
    )
    raw = ffmpeg("-ss", "0.8", "-i", str(result), "-vf", "crop=2:2:220:220,format=rgb24",
                 "-frames:v", "1", "-threads", "1", "-f", "rawvideo", "-")
    assert min(raw) > 230  # Белая рекламная вставка в заданном прямоугольнике.

    def letters(at):
        patch = ffmpeg("-ss", at, "-i", str(result), "-vf", "crop=720:100:0:668,format=gray",
                       "-frames:v", "1", "-threads", "1", "-f", "rawvideo", "-")
        return sum(value > 225 for value in patch)

    assert letters("0.8") == 0
    assert letters("1.4") > 100


def test_export_cancellation_and_error_keeps_ui_ready(studio, qtbot, tmp_path, files):
    load_pair(studio, qtbot, files)
    studio.controls.items["count"].setValue(1)
    studio.controls.items["output"].setText(str(tmp_path))
    with qtbot.waitSignal(studio.job_completed, timeout=15000, check_params_cb=lambda _, ok: not ok):
        qtbot.mouseClick(studio.export_all_button, Qt.MouseButton.LeftButton)
        qtbot.mouseClick(studio.cancel_button, Qt.MouseButton.LeftButton)
    assert "отменена" in studio.status.text().lower()
    assert not list(tmp_path.glob("*.mp4"))
    assert studio.export_all_button.isEnabled()
    with qtbot.waitSignal(studio.job_completed, timeout=15000, check_params_cb=lambda _, ok: not ok):
        studio.add_files("main", [tmp_path / "Несуществующий.mp4"])
    assert "Несуществующий.mp4" in studio.status.text()
    assert studio.main_media.path == files[0]


def test_playable_proxy_can_seek_and_pause(studio, qtbot, files):
    load_pair(studio, qtbot, files)
    studio.controls.items["count"].setValue(1)
    studio.preview.audio.setMuted(True)
    studio.seek(500)
    with qtbot.waitSignal(studio.job_completed, timeout=45000, check_params_cb=lambda _, ok: ok):
        qtbot.mouseClick(studio.play_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: studio.preview.player.duration() > 0, timeout=10000)
    assert studio.preview.offset == 500
    qtbot.mouseClick(studio.pause_button, Qt.MouseButton.LeftButton)
    assert not studio.preview.player.isPlaying()
    studio.seek(900)
    qtbot.waitUntil(lambda: abs(studio.preview.player.position() - 400) < 70, timeout=5000)


def test_alignment_zoom_and_gameplay_audio_reach_export(studio, qtbot, tmp_path, files):
    load_pair(studio, qtbot, files)
    studio.controls.apply({"count": 1, "height": 1280, "name": "Кадрирование", "output": str(tmp_path),
                           "top_percent": 60, "top_x": 100, "top_zoom": 120,
                           "mute": False, "volume": 80, "loop": False})
    studio._settings_changed()
    with qtbot.waitSignal(studio.job_completed, timeout=45000, check_params_cb=lambda _, ok: ok):
        studio.export_all_button.click()
    target = tmp_path / "Кадрирование_Part_001.mp4"

    def rgb(x, y, timestamp):
        kwargs = ffmpeg("-ss", timestamp, "-i", str(target), "-vf", f"crop=2:2:{x}:{y},format=rgb24",
                        "-frames:v", "1", "-threads", "1", "-f", "rawvideo", "-")
        return tuple(kwargs[:3])

    assert rgb(700, 700, "0.2")[2] > 220  # Синий край сюжета после сдвига и изменения шва до 60%.
    assert max(rgb(700, 900, "0.2")) < 180  # Ниже шва в начале виден зелёный геймплей.
    assert min(rgb(700, 900, "1.5")[:2]) > 220  # После EOF без цикла удержан последний жёлтый кадр.
    import array
    from test_video import _tone

    pcm = array.array("h", ffmpeg("-i", str(target), "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-"))
    assert _tone(pcm[4800:7200], 880) > 250
    assert _tone(pcm[57600:60000], 880) < 80
    assert _tone(pcm[57600:60000], 440) > 500


def test_cancels_running_ffmpeg_child(qtbot):
    from series_split_studio.gui.jobs import Job
    from series_split_studio.tools import run_tool

    def action(job):
        job.encoding(0, 1, 60)
        run_tool("ffmpeg", ["-v", "error", "-re", "-f", "lavfi", "-i", "color=s=128x128",
                            "-t", "60", "-f", "null", "-"], report_progress=True)

    job = Job(action, "")
    job.update_progress.connect(lambda *_: job.cancelled.set())
    with qtbot.waitSignal(job.finished, timeout=8000):
        job.start()
    assert job.error == "Обработка отменена."

def test_cancellation_stops_wrapper_with_inherited_pipes(qtbot, tmp_path):
    from series_split_studio.gui.jobs import Job
    from series_split_studio.tools import run_tool

    marker = tmp_path / "process-started"
    script = (
        "import subprocess, sys, time; from pathlib import Path; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)']); "
        "Path(sys.argv[1]).touch(); time.sleep(20)"
    )
    job = Job(lambda _: run_tool(sys.executable, ["-c", script, str(marker)]), "")
    job.start()
    qtbot.waitUntil(marker.exists, timeout=8000)
    with qtbot.waitSignal(job.finished, timeout=8000):
        job.cancelled.set()
    assert job.error == "Обработка отменена."


def test_legacy_global_duration_limit_does_not_block_export(qapp, qtbot, tmp_path, files):
    import json

    settings = QSettings(str(tmp_path / "old.ini"), QSettings.Format.IniFormat)
    settings.setValue("controls", json.dumps({"limit": 1, "count": 1}))
    window = StudioWindow(settings, tmp_path)
    qtbot.addWidget(window)
    window.show()
    load_pair(window, qtbot, files)
    limit = window.controls.items["limit"]
    assert limit.value() == 0
    assert window.export_all_button.isEnabled()

    limit.setValue(1)
    assert not window.export_all_button.isEnabled()
    assert limit.isEnabled()
    window.tabs.setCurrentIndex(3)
    limit.lineEdit().selectAll()
    qtbot.keyClicks(limit.lineEdit(), "0")
    qtbot.keyClick(limit.lineEdit(), Qt.Key.Key_Return)
    assert limit.value() == 0
    assert window.export_all_button.isEnabled()

    path = tmp_path / "Ограниченный проект.json"
    limit.setValue(1)
    window.save_to(path)
    window.new_project()
    assert limit.value() == 0
    with qtbot.waitSignal(window.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        window.open_project(path)
    assert limit.value() == 1
    window.close()
    assert "limit" not in json.loads(settings.value("controls"))


def test_chromakey_dialog_pipette_and_composited_preview(studio, qtbot, tmp_path, files):
    from PySide6.QtCore import QPoint

    load_pair(studio, qtbot, files)
    background = tmp_path / "Реклама с фоном.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=c=0x00FF00:s=180x320:r=30:d=0.4,"
           "drawbox=x=70:y=45:w=45:h=55:c=red:t=fill",
           "-c:v", "libx264", "-threads", "1", str(background))
    studio.controls.items["count"].setValue(1)
    dialog = AdvertisementDialog(
        studio, [str(background)], studio.parts, 1, Fraction("0.25"),
        preview=lambda ad: studio._prepare_ad_preview(ad, None), preview_root=tmp_path,
    )
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.mode.setCurrentIndex(dialog.mode.findData("fullscreen"))
    dialog.part.setCurrentIndex(dialog.part.findData("all"))
    dialog.duration.setValue(0.6)
    assert not dialog.key_enabled.isChecked()
    assert dialog.key_color.text() == "#00FF00"

    qtbot.mouseClick(dialog.raw_frame, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: dialog.viewer.sampling and dialog.preview_job is None, timeout=15000)
    rect = dialog.viewer.image_rect()
    qtbot.mouseClick(dialog.viewer, Qt.MouseButton.LeftButton,
                     pos=QPoint(rect.left() + rect.width() // 8, rect.top() + rect.height() // 8))
    assert dialog.key_enabled.isChecked()
    assert int(dialog.key_color.text()[3:5], 16) > 240
    dialog.tolerance.setValue(40)
    dialog.softness.setValue(15)
    assert dialog._advertisement().chroma_key.tolerance == 40
    qtbot.mouseClick(dialog.composite, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not dialog.viewer.image.isNull() and dialog.preview_job is None, timeout=30000)
    pixel = dialog.viewer.image.pixelColor(10, 70)
    assert pixel.red() > 225 and pixel.green() < 30
    assert studio.project.ads == []  # Предпросмотр не сохраняет черновик вставки.
    dialog._reset_chroma()
    assert dialog.key_color.text() == "#00FF00"
    assert dialog.tolerance.value() == 25 and dialog.softness.value() == 10
    assert dialog.key_enabled.isChecked()
    dialog._submit()
    studio.apply_ad(dialog.result_ad)
    assert studio.plans[1].placements[0].ad.chroma_key.enabled
    assert studio.plans[1].placements[0].ad.part == "all"
