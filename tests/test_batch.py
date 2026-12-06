import json
import shutil
import wave
from dataclasses import replace
from fractions import Fraction as F
from pathlib import Path

import numpy as np
import pytest

from series_split_studio import speech
from series_split_studio.advertisements import Advertisement, ChromaKey
from series_split_studio.batch import engine
from series_split_studio.batch.engine import BatchRunner, Control
from series_split_studio.batch.outputs import create_pending, finish_pending, seal
from series_split_studio.batch.planning import Review, destinations, schedule
from series_split_studio.batch.queue import BatchQueue, Episode, episode_numbers, load_queue, save_queue, scan_inputs
from series_split_studio.batch.storage import file_digest, queue_lock
from series_split_studio.batch.templates import Template, Templates, load_template, save_template
from series_split_studio.errors import StudioError
from series_split_studio.exclusions import Exclusion
from series_split_studio.intro_library import Library, make_sample, save_library
from series_split_studio.intro_search import confirm_confident
from series_split_studio.media import probe
from series_split_studio.split import Part
from series_split_studio.subtitles import Cue, import_file
from series_split_studio.tools import Cancelled
from test_advertisements import _bright_area, _rms, _sound
from test_gui import files
from test_intro_detection import RATE, features, music, track, wav
from test_video import _frame, _pixel, _tone, ffmpeg


@pytest.mark.parametrize(("filename", "expected"), [
    ("show S01E08.mkv", (1, 8)), ("Season 1 Episode 3.mkv", (1, 3)),
    ("1 сезон 4 серия.mkv", (1, 4)), ("05.mp4", (None, 5)), ("Episode 06.mkv", (None, 6)),
    ("Название сериала — 07.avi", (None, 7)), ("1080p 2026.mov", (None, None)),
    ("S01E01 S01E02.webm", (None, None)),
])
def test_episode_numbering(filename, expected):
    assert episode_numbers(Path(filename)) == expected


def test_scan_and_order(tmp_path):
    root = tmp_path / "Сезон"
    root.mkdir()
    sub, out = root / "sub", root / "Результаты"
    sub.mkdir()
    out.mkdir()
    for path in (root / "2.mkv", root / "10.mp4", root / "gameplay.mp4", root / "Реклама.mov",
                 root / "x_Part_001.mp4", root / "01.partial.mp4", sub / "05.webm", out / "6.mp4"):
        path.touch()
    paths = scan_inputs([root, root / "2.mkv"], recursive=True, output=out)
    queue = BatchQueue()
    queue.add(paths)
    queue.add(paths)
    queue.sort()
    assert [item.number for item in queue.episodes] == [2, 5, 10]
    queue.episodes[-1].number = 2
    assert queue.duplicates() == {(1, 2)}
    assert len(scan_inputs([root], output=out)) == 2


def test_template_and_checkpoint_are_distinct(tmp_path):
    from series_split_studio.gui.project import Project

    source = Project(main="episode.mp4", lower=str(tmp_path / "lower.mp4"),
                     controls={"split": "count", "count": 7, "audio": 2, "output": "somewhere"},
                     exclusions=[Exclusion(F(1), F(2))], cues=(Cue(F(0), F(1), "только серия"),))
    template = Template.from_project("Сезон", source)
    template = replace(template, ads=(Advertisement(tmp_path / "Реклама.png", "all", F(1),
                                                   chroma_key=ChromaKey(enabled=True)),))
    store = Templates(tmp_path / "templates")
    store.save(template)
    assert store.list() == [template]
    file = tmp_path / "Импорт.json"
    save_template(file, template)
    assert load_template(file) == template
    assert not ({"main", "cues", "exclusions", "audio", "output"} & json.loads(file.read_text())["template"].keys())
    queue = BatchQueue(output=str(tmp_path), episodes=[Episode(str(tmp_path / "01.mp4"), 1, status="export")])
    queue.snapshot(template)
    template.controls["count"] = 2
    save_queue(file, queue)
    recovered = load_queue(file)
    assert recovered.template.controls["count"] == 7
    assert recovered.episodes[0].status == "interrupted"
    with queue_lock(file):
        with pytest.raises(StudioError, match="уже используется"):
            with queue_lock(file):
                pass


def test_advertisement_and_output_policies(tmp_path):
    ad = Advertisement(tmp_path / "Реклама.png", "all", F(2), F(1))
    part = Part(1, F(0), F(1))
    with pytest.raises(Review):
        schedule([part], 30, [ad], None, "review")
    assert not schedule([part], 30, [ad], None, "skip")[0][1].pauses
    assert schedule([part], 30, [ad], None, "move")[0][1].pauses[0].story_frame == 30
    queue = BatchQueue(title="CON", output=str(tmp_path), structure="season")
    template = Template("Тест")
    paths = destinations(queue, Episode("series.mkv", 3), template, (1, 2))
    assert paths[1].relative_to(tmp_path).as_posix() == "_CON/Season_01/_CON_S01E03_Part_001.mp4"
    queue.structure, queue.folder = "custom", "../{series}"
    with pytest.raises(StudioError, match="относительным"):
        destinations(queue, Episode("series.mkv", 3), template, (1,))
    assert not confirm_confident([Exclusion(F(1), F(3), "op", confirmed=False, score=.78)])[0].confirmed
    hit = Exclusion(F(1), F(3), "op", confirmed=False, score=.95, strong=True)
    assert confirm_confident([hit])[0].confirmed
    assert not any(item.confirmed for item in confirm_confident([hit, replace(hit, start=F(5), end=F(7))]))


def test_resume_between_mp4_and_srt_publications(tmp_path, files):
    source = files[0]
    media = probe(source)
    target = tmp_path / "Результат.mp4"
    episode = Episode(str(source), 1)
    queue = BatchQueue(output=str(tmp_path), episodes=[episode])
    expected = {"fps": 30, "frames": 90, "width": media.width, "height": media.height, "audio": True}
    record = create_pending(queue.id, episode.id, target, target, "key", expected, set(), True)
    video, srt = [Path(item["temp"]) for item in record["files"]]
    shutil.copyfile(source, video)
    srt.write_text("test", encoding="utf-8")
    seal(record)
    episode.parts["1"] = record
    state = tmp_path / "Queue.json"
    save_queue(state, queue)
    video.rename(target)
    recovered = load_queue(state)
    pending = recovered.episodes[0].parts["1"]
    finish_pending(pending, tmp_path, recovered.id, episode.id)
    assert pending["state"] == "ready"
    assert target.with_suffix(".srt").read_text(encoding="utf-8") == "test"
    assert file_digest(target) == file_digest(source)


def _small_queue(tmp_path, files):
    movie = tmp_path / "Series S01E01.mp4"
    shutil.copyfile(files[0], movie)
    queue = BatchQueue(title="Сериал", output=str(tmp_path / "Ролики"))
    queue.add([movie])
    queue.snapshot(Template("CPU", str(files[1]), {"height": 640, "count": 1, "encoder": "libx264",
                                                      "sidecars": True}, subtitle_source="external"))
    queue.episodes[0].settings["srt"] = str(files[3])
    return queue


def test_missing_verified_temporary_video_is_rendered_again(tmp_path, files):
    queue = _small_queue(tmp_path, files)
    item = queue.episodes[0]
    media = probe(Path(item.path))
    path = destinations(queue, item, queue.template, [1])[1]
    record = create_pending(queue.id, item.id, path, path, "old-key", {
        "fps": 30, "frames": 90, "width": media.width, "height": media.height, "audio": True,
    }, set(), False)
    temp = Path(record["files"][0]["temp"])
    shutil.copyfile(item.path, temp)
    seal(record)
    temp.unlink()
    item.parts["1"] = record
    result = BatchRunner(queue, tmp_path / "Queue.json", tmp_path).run()
    assert result["ready"] == 1 and result["completed"] == 1
    assert probe(path).height == 640 and path.with_suffix(".srt").is_file()


def test_source_identity_scopes_speech_cache(tmp_path, files, monkeypatch):
    calls = []

    def recognize(*_):
        calls.append(True)
        return speech.Transcript("ru", ())

    monkeypatch.setattr(speech, "_recognize", recognize)
    media = probe(files[0])
    options = speech.SpeechOptions()
    for key in ("original", "original", "replacement-with-same-size", "replacement-with-same-size"):
        speech.transcribe(media, None, tmp_path, options, lambda _: None, source_identity=key)
    assert len(calls) == 2


def test_foreign_output_damage_invalidates_source_and_other_episodes_continue(tmp_path, files):
    queue = _small_queue(tmp_path, files)
    gone = tmp_path / "Series S01E02.mp4"
    invalid = tmp_path / "Series S01E03.mp4"
    invalid.write_bytes(b"not video")
    queue.episodes[:0] = [Episode(str(gone), 2), Episode(str(invalid), 3)]
    state = tmp_path / "Queue.json"
    target = destinations(queue, queue.episodes[2], queue.template, [1])[1]
    target.parent.mkdir(parents=True)
    target.write_bytes(b"foreign")
    runner = BatchRunner(queue, state, tmp_path)
    assert runner.run()["errors"] == 3
    assert target.read_bytes() == b"foreign"
    queue.collision = "version"
    report = runner.run()
    assert (report["completed"], report["errors"]) == (1, 2)
    item = queue.episodes[2]
    version = Path(item.parts["1"]["files"][0]["target"])
    assert version.stem.endswith("_v02")
    assert report["reused"] == 0
    assert runner.run()["reused"] == 1
    version.write_bytes(b"damaged")
    assert runner.run()["reused"] == 0
    new = Path(item.parts["1"]["files"][0]["target"])
    assert new.stem.endswith("_v03")
    source = Path(item.path)
    source.write_bytes(source.read_bytes() + b"\0")
    assert runner.run()["reused"] == 0
    assert target.read_bytes() == b"foreign"


def test_replacement_is_limited_to_owned_outputs(tmp_path, files):
    queue = _small_queue(tmp_path, files)
    state = tmp_path / "Queue.json"
    runner = BatchRunner(queue, state, tmp_path)
    assert runner.run()["completed"] == 1
    item = queue.episodes[0]
    video = Path(item.parts["1"]["files"][0]["target"])
    video.write_bytes(b"damaged")
    queue.collision = "replace"
    assert runner.run()["completed"] == 1
    assert probe(video).width == 360
    assert runner.run()["reused"] == 1


def test_cancelled_render_is_resumed_and_disk_errors_are_specific(tmp_path, files, monkeypatch):
    queue = _small_queue(tmp_path, files)
    state = tmp_path / "Queue.json"
    original = engine.export_part

    def stop(*_, **__):
        raise Cancelled()

    monkeypatch.setattr(engine, "export_part", stop)
    assert BatchRunner(queue, state, tmp_path).run()["ready"] == 0
    recovered = load_queue(state)
    assert recovered.episodes[0].status == "interrupted"
    assert recovered.episodes[0].parts["1"]["state"] == "interrupted"
    assert not list(Path(queue.output).rglob("*.mp4"))
    monkeypatch.setattr(engine, "export_part", original)
    assert BatchRunner(recovered, state, tmp_path).run()["completed"] == 1
    monkeypatch.setattr(shutil, "disk_usage", lambda _: type("Usage", (), {"free": 1})())
    with pytest.raises(StudioError, match="Недостаточно места"):
        BatchRunner(recovered, state, tmp_path).run()


def test_cpu_fallback_is_reported(tmp_path, files, monkeypatch):
    monkeypatch.setattr(engine, "nvidia_encoder_available", lambda: False)
    queue = _small_queue(tmp_path, files)
    notes = []
    runner = BatchRunner(queue, tmp_path / "Queue.json", tmp_path, notify=notes.append)
    assert runner._encoder("auto") == "libx264"
    assert any("CPU libx264" in notice for notice in notes)
    with pytest.raises(StudioError, match="NVENC"):
        runner._encoder("h264_nvenc")


def test_speech_model_session_reuses_and_releases_gpu():
    session = speech.SpeechSession()
    created = []

    def make(path, **settings):
        value = object()
        created.append((path, settings))
        return value

    with speech.speech_session(session):
        one = session.load(make, "turbo", device="cuda", compute_type="float16")
        assert session.load(make, "turbo", device="cuda", compute_type="float16") is one
        session.release_cuda()
        assert session.load(make, "turbo", device="cuda", compute_type="int8_float16") is not one
    assert len(created) == 2 and session.model is None


def _tone_signal(hz, seconds):
    return .13 * np.sin(2 * np.pi * hz * np.arange(seconds * RATE) / RATE)


def _season(tmp_path):
    op, alternative, ed = music(15, 5), music(28, 5), music(61, 5)
    intro_start = {1: 1, 2: 3, 3: 2}
    recipe = {1: (1, op, 4, False), 2: (3, op, 2, True), 3: (2, alternative, 6, False)}
    library = Library("Сериал", 1, [
        make_sample("Первый OP", "op", F(0), F(5), tmp_path / "a.wav", features(op)),
        make_sample("Второй OP", "op", F(0), F(5), tmp_path / "b.wav", features(alternative)),
        make_sample("ED", "ed", F(0), F(5), tmp_path / "c.wav", features(ed)),
    ])
    save_library(tmp_path / "intro-libraries" / f"{library.id}.json", library)
    files = []
    expected = {}
    for number, (at, opening, after, with_ed) in recipe.items():
        tail = (_tone_signal(560, after), ed, _tone_signal(720, 2)) if with_ed else (_tone_signal(560, after),)
        audio = track(_tone_signal(400, at), opening, *tail)
        duration = len(audio) // RATE
        expected[duration] = number, at + 5
        raw = tmp_path / f"Тон {number}.wav"
        wav(raw, audio)
        main = tmp_path / f"Сериал S01E{number:02d}.mkv"
        color = (f"color=gray:s=160x90:r=30:d={duration},"
                 f"drawbox=c=magenta:t=fill:enable='gte(t,{at})*lt(t,{at + 5})'")
        if with_ed:
            ed_at = at + 5 + after
            color += (f",drawbox=c=magenta:t=fill:enable='gte(t,{ed_at})*lt(t,{ed_at + 5})',"
                      f"drawbox=c=yellow:t=fill:enable='gte(t,{ed_at + 5})'")
        ffmpeg("-f", "lavfi", "-i", color, "-i", str(raw), "-c:v", "ffv1", "-threads", "1",
               "-c:a", "pcm_s16le", str(main))
        files.append(main)
    lower = tmp_path / "Геймплей.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=blue:s=90x160:r=30:d=1",
           "-c:v", "libx264", "-threads", "1", str(lower))
    ad = tmp_path / "Реклама.png"
    ffmpeg("-f", "lavfi", "-i", "color=c=0x00FF00:s=180x320,drawbox=x=72:y=64:w=36:h=40:c=red:t=fill",
           "-frames:v", "1", "-threads", "1", str(ad))
    queue = BatchQueue(title="Сезон", output=str(tmp_path / "Ролики"))
    queue.add(files)
    queue.snapshot(Template("Общий", str(lower), {"height": 640, "count": 2, "encoder": "libx264",
                                                "intro_library": library.id, "sidecars": True},
                            ads=(Advertisement(ad, "all", F(".4"), F(".3"), rect=(0, 0, 1080, 1920),
                                               chroma_key=ChromaKey(enabled=True)),), policy="safe"))
    return queue, expected, intro_start


@pytest.mark.season_export
def test_three_episode_season_resume_actual_pixels_audio_and_srt(tmp_path, monkeypatch):
    queue, expected, intro_start = _season(tmp_path)
    calls = []

    def recognize(wav_path, options, cache, notify):
        with wave.open(str(wav_path), "rb") as file:
            duration = round(file.getnframes() / file.getframerate())
        number, after_opening = expected[duration]
        calls.append(number)
        return speech.Transcript("ru", (Cue(F(after_opening) + F(".2"), F(after_opening) + F(".7"), f"Реплика {number}"),
                                        Cue(F(intro_start[number]) + F(".2"), F(intro_start[number]) + F(".6"),
                                            "Внутри заставки")))

    monkeypatch.setattr(speech, "_recognize", recognize)
    state = tmp_path / "Сезон.json"
    control = Control()

    def pause(item):
        if item.parts.get("1", {}).get("state") == "ready":
            control.pause.set()

    analyse = BatchRunner(queue, state, tmp_path)
    analyse.run(analyse_only=True)
    assert not calls and not Path(queue.output).exists()
    analysis_keys = [item.analysis_key for item in queue.episodes]
    stopped = BatchRunner(queue, state, tmp_path, control=control, update=pause).run()
    assert stopped["ready"] == 1 and calls == [1]
    rebuilt = load_queue(state)
    one = Path(rebuilt.episodes[0].parts["1"]["files"][0]["target"])
    stamp, digest = one.stat().st_mtime_ns, file_digest(one)
    report = BatchRunner(rebuilt, state, tmp_path).run()
    assert (report["completed"], report["ready"], report["reused"], report["op"], report["ed"]) == (3, 6, 1, 3, 1)
    assert file_digest(one) == digest and one.stat().st_mtime_ns == stamp
    assert calls == [1, 2, 3]
    assert [item.analysis_key for item in rebuilt.episodes] == analysis_keys
    assert [hit.start for item in rebuilt.episodes for hit in item.candidates if hit.category == "op"] == [1, 3, 2]
    assert all(hit.confirmed for item in rebuilt.episodes for hit in item.candidates)
    assert F(rebuilt.episodes[1].plan["duration"]) == 7
    for item in rebuilt.episodes:
        order = sorted(item.parts.values(), key=lambda record: record["base"])
        for record in order:
            path = Path(record["files"][0]["target"])
            video = probe(path)
            assert (video.width, video.height, video.fps) == (360, 640, 30)
            assert abs(video.duration - F(record["expected"]["frames"], 30)) <= F(1, 30)
            rgb = _frame(path, "0.50")
            assert _pixel(rgb, 180, 155, 360)[0] > 225
            assert _pixel(rgb, 30, 440, 360)[2] > 200
            assert _rms(_sound(path)[24000:29000]) < 30
        first = Path(order[0]["files"][0]["target"])
        cue, = import_file(first.with_suffix(".srt"))
        assert cue.start == F(intro_start[item.number]) + F(".5")
        assert cue.text == f"Реплика {item.number}"
        assert _bright_area(first, str(float(cue.start + F(".1"))), 360, 640) > 20
        samples = _sound(first)
        middle = int(48000 * (cue.start + F(".1")))
        assert _tone(samples[middle:middle + 3000], 560) > 500
    last = Path(rebuilt.episodes[1].parts["2"]["files"][0]["target"])
    final = _pixel(_frame(last, "3.5"), 25, 50, 360)
    assert min(final[:2]) > 200 and final[2] < 30  # Сцена после эндинга сохранена.
    assert BatchRunner(rebuilt, state, tmp_path).run()["reused"] == 6
    assert calls == [1, 2, 3]
