import json
from fractions import Fraction as F

from PySide6.QtCore import Qt

from series_split_studio.exclusions import Exclusion
from series_split_studio.gui.project import Project, load_project, save_project
from series_split_studio.intro_library import Library, make_sample
from series_split_studio.media import probe
from test_gui import files, load_pair, studio
from test_intro_detection import features, music, track, wav
from test_video import ffmpeg


def test_exclusion_dialog_source_and_clean_preview_and_project(studio, qtbot, tmp_path, files):
    load_pair(studio, qtbot, files)
    studio.controls.items["count"].setValue(1)
    studio.intros.start.setText("00:00:00.500")
    studio.intros.end.setText("1.500")
    studio.intros.category.setCurrentIndex(studio.intros.category.findData("op"))
    studio.intros.add()
    assert studio.parts[0].duration == 2
    assert "исключено 00:00:01.000" in studio.intros.summary.text()
    studio.intros.table.item(0, 7).setCheckState(Qt.CheckState.Unchecked)
    assert studio.parts[0].duration == 3
    studio.intros.table.item(0, 7).setCheckState(Qt.CheckState.Checked)
    assert studio.parts[0].duration == 2
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.jump_source(F("1.5"))
    assert studio.view_mode.currentData() == "source"
    assert studio.current_source_time() == F("1.5")
    studio.view_mode.setCurrentIndex(studio.view_mode.findData("clean"))
    studio.seek(550)
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.preview_at(still=True)
    assert not studio.preview.pixmap.isNull()
    assert F("1.5") <= studio.current_source_time() <= F("1.6")
    project = tmp_path / "Проект с исключением.json"
    studio.save_to(project)
    assert load_project(project).exclusions == [Exclusion(F(".5"), F("1.5"), "op")]
    studio.new_project()
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.open_project(project)
    assert studio.parts[0].duration == 2

    studio.controls.items["output"].setText(str(tmp_path))
    studio.controls.items["name"].setText("После исключения")
    studio.controls.items["height"].setCurrentIndex(1)
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.export_all_button.click()
    assert probe(tmp_path / "После исключения_Part_001.mp4").duration == 2


def test_gui_detects_candidate_without_excluding_until_confirmation(studio, qtbot, tmp_path):
    intro = music(10, 8)
    audio = tmp_path / "Озвучка.wav"
    video = tmp_path / "Серия.wav.mp4"
    wav(audio, track(music(21, 5), intro, music(22, 3)))
    ffmpeg("-f", "lavfi", "-i", "color=black:s=64x64:r=10:d=16",
           "-i", str(audio), "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(video))
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.add_files("main", [video])
    studio.controls.items["count"].setValue(1)
    library = Library("Сериал", 1, [make_sample("OP 01", "op", F(0), F(8), audio, features(intro))])
    panel = studio.intros.analysis
    panel._store(library)
    with qtbot.waitSignal(studio.job_completed, timeout=15000, check_params_cb=lambda _, ok: ok):
        panel.search()
    item, = studio.project.exclusions
    assert item.start == 5 and not item.confirmed
    assert studio.parts[0].duration == 16
    studio.intros.table.selectRow(0)
    studio.intros.confirm(True)
    assert studio.parts[0].duration == 8
    studio.intros.confirm(False)
    assert studio.parts[0].duration == 16
    studio.set_exclusions([])
    panel.auto.setChecked(True)
    assert not panel.confirm.isChecked()
    with qtbot.waitSignal(studio.job_completed, timeout=15000, check_params_cb=lambda _, ok: ok):
        panel.search()
    assert studio.project.exclusions[0].confirmed
    assert studio.parts[0].duration == 8


def test_reads_v050_project_without_exclusion_settings(tmp_path):
    path = tmp_path / "Старый проект.json"
    save_project(path, Project())
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = 1
    data.pop("exclusions")
    data.pop("speech_spans")
    path.write_text(json.dumps(data), encoding="utf-8")
    assert load_project(path).exclusions == []
