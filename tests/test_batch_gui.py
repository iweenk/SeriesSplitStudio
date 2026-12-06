import json
import shutil
from pathlib import Path

from PySide6.QtCore import Qt

from series_split_studio.batch.queue import load_queue
from series_split_studio.batch.templates import Template
from series_split_studio.gui.batch_editors import EpisodeEditor
from test_gui import files, studio


def test_queue_applies_template_edits_number_saves_and_reopens(studio, qtbot, tmp_path, files):
    studio.tabs.setCurrentIndex(studio.batch_tab)
    batch = studio.batch
    assert batch.isVisible()
    assert not studio.monitor.isVisible()
    path = tmp_path / "Эпизод S02E03.mp4"
    shutil.copyfile(files[0], path)
    template = Template("Быстрый шаблон", str(files[1]), {"height": 640, "count": 1, "encoder": "libx264"},
                        subtitle_source="off")
    batch.store.save(template)
    batch.refresh_templates(template.id)
    assert batch.pin_template()
    batch.output.setText(str(tmp_path / "Ролики"))
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        batch.add([str(path)], review=False)
    assert batch.table.item(0, 2).text() == "S02E03"
    dialog = EpisodeEditor(studio, batch.queue.episodes[0], [])
    qtbot.addWidget(dialog)
    dialog.number.setValue(8)
    dialog.save()
    batch.queue.episodes[0] = dialog.result_episode
    batch.save()
    seed = json.loads(batch.path.read_text(encoding="utf-8"))
    seed["queue"].pop("saved")
    batch.path.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
    batch.open_path(batch.path)
    saved = load_queue(batch.path)
    assert saved.episodes[0].number == 8
    assert saved.episodes[0].source["media"]["width"] == 160
    with qtbot.waitSignal(studio.job_completed, timeout=20000, check_params_cb=lambda _, ok: ok):
        qtbot.mouseClick(batch.run_button, Qt.MouseButton.LeftButton)
    assert batch.queue.episodes[0].status == "done"
    result = Path(batch.queue.episodes[0].parts["1"]["files"][0]["target"])
    assert result.name == "Сериал_S02E08_Part_001.mp4" and result.is_file()
    studio.tabs.setCurrentIndex(0)
    assert studio.monitor.isVisible()
