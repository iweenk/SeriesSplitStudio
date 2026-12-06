import array
import logging
import wave
from fractions import Fraction as F
from math import ceil
from types import SimpleNamespace

import pytest

from series_split_studio import speech
from series_split_studio.advertisements import Advertisement, AdvertisementProject, plan_advertisements
from series_split_studio.exclusions import Exclusion, clean_timeline
from series_split_studio.export import ExportOptions, export_part, export_srt
from series_split_studio.gui.project import Project, local_subtitles, save_project
from series_split_studio.media import frame_times, probe
from series_split_studio.story_filters import seconds
from series_split_studio.subtitle_style import SubtitleStyle
from series_split_studio.subtitles import Cue, import_file, srt_text
from test_gui import files, load_pair, studio
from test_video import _frame, _tone, ffmpeg

OP = Exclusion(F(8350, 24), F(10450, 24), "op")
ED = Exclusion(F(32087, 24), F(34466, 24), "ed")
REVISED_OP = Exclusion(OP.start, OP.end - F(1, 2), "op")
BEFORE = Cue(F("346.25"), F("347.5"), "До опенинга")
INTRO = Cue(F(389), F(390), "В опенинге")
RESTORED = Cue(F(435), F("435.375"), "Хвост заставки")
FIRST = Cue(F("435.5"), F("437.25"), "Первые слова")
NEXT = Cue(F(442), F(444), "После стыка")
MIDDLE = Cue(F("475.5"), F("476.25"), "Середина части")
LAST = Cue(F(540), F("541.25"), "Конец части")
ENDING = Cue(F(1400), F(1401), "В эндинге")
SOURCE_CUES = (BEFORE, INTRO, RESTORED, FIRST, NEXT, MIDDLE, LAST, ENDING)


def test_recognizing_after_a_cut_keeps_the_first_phrase(studio, qtbot, files, monkeypatch):
    load_pair(studio, qtbot, files)
    studio.set_exclusions([Exclusion(F('.5'), F('1.5'), 'op')])
    phrase = Cue(F('1.5'), F('2.4'), 'Первая реплика после заставки')
    inspected = []

    def recognize(path, options, cache, notify):
        with wave.open(str(path), 'rb') as audio:
            inspected.append(audio.getnframes())
        # На склеенном входе сегмент без меток слов начинается немного до стыка.
        cue = phrase if inspected[-1] >= 48000 else Cue(F('.45'), F('1.4'), phrase.text)
        return speech.Transcript('ru', (cue,))

    monkeypatch.setattr(speech, '_recognize', recognize)
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.start_transcription()
    assert studio.subtitle_table.snapshot() == (phrase,)
    assert studio._story_subtitles()[0] == (Cue(F('.5'), F('1.4'), phrase.text),)

    studio.set_exclusions([])
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.start_transcription()
    assert studio._story_subtitles()[0] == (phrase,)
    assert len(inspected) == 1


def test_legacy_project_warns_and_reuses_full_source_cache(studio, qtbot, files, tmp_path, monkeypatch):
    phrase = Cue(F("1.6"), F("2.4"), "Речь из полной дорожки")
    monkeypatch.setattr(speech, "_recognize", lambda *_: speech.Transcript("ru", (phrase,)))
    load_pair(studio, qtbot, files)
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.start_transcription()

    def unexpected(*_):
        pytest.fail("Для открытия старого проекта доступен полный кэш")

    monkeypatch.setattr(speech, "_recognize", unexpected)
    path = tmp_path / "Старый проект.json"
    save_project(path, Project(main=str(files[0]), lower=str(files[1]),
                               exclusions=[Exclusion(F(".5"), F("1.5"))],
                               speech_spans=((F(0), F(".5")), (F("1.5"), F(3)))))
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.open_project(path)
    assert "склеенного звука" in studio.subtitle_notice.text()
    with qtbot.waitSignal(studio.job_completed, timeout=10000, check_params_cb=lambda _, ok: ok):
        studio.start_transcription()
    assert not studio.subtitle_notice.text()
    assert studio.subtitle_table.snapshot() == (phrase,)
    assert studio._story_subtitles()[0] == (Cue(F(".6"), F("1.4"), phrase.text),)


def test_silero_keeps_speech_after_cut_and_restores_source_timestamps(tmp_path):
    from faster_whisper.audio import decode_audio
    from faster_whisper.transcribe import restore_speech_timestamps
    from faster_whisper.vad import get_speech_timestamps

    if b"flite" not in ffmpeg("-filters"):
        pytest.skip("В этой сборке FFmpeg отсутствует генератор тестовой речи flite")
    path = tmp_path / "Речь до и после заставки.wav"
    ffmpeg("-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=11",
           "-f", "lavfi", "-i", "flite=text=We are speaking before the opening credits.",
           "-f", "lavfi", "-i", "flite=text=The story continues after the opening credits.",
           "-filter_complex_threads", "1", "-filter_complex",
           "[1:a]adelay=500[before];[2:a]adelay=6500[after];"
           "[0:a][before][after]amix=inputs=3:duration=first:normalize=0",
           "-ar", "16000", "-c:a", "pcm_s16le", str(path))
    audio = decode_audio(str(path))
    chunks = get_speech_timestamps(audio)
    previous, post_cut = chunks
    assert previous["end"] < 4 * 16000
    assert 6 * 16000 < post_cut["start"] < 7 * 16000
    # Inference replaced by one word on the real VAD-compressed timeline.
    start = (previous["end"] - previous["start"]) / 16000 + .5
    word = SimpleNamespace(start=start, end=start + .2)
    segment, = restore_speech_timestamps([SimpleNamespace(words=[word])], chunks, 16000)
    assert segment.start == pytest.approx(post_cut["start"] / 16000 + .5, abs=.011)
    assert segment.end > segment.start > 6.5


@pytest.fixture(scope="module")
def long_episode(tmp_path_factory):
    folder = tmp_path_factory.mktemp("Серия с длинным опенингом")
    path = folder / "Серия.mp4"
    lower = folder / "Геймплей.mp4"
    # Синтезируем 24 FPS и слышимую отметку 440 Гц на каждой эталонной реплике.
    tones = "+".join(f"between(t,{seconds(cue.start)},{seconds(cue.end)})" for cue in SOURCE_CUES)
    ffmpeg("-f", "lavfi", "-i", "color=c=0x702020:s=96x54:r=24:d=1436.084,"
           "drawbox=c=0x602060:t=fill:enable='between(n,8350,10449)',"
           "drawbox=c=0x203050:t=fill:enable='gte(n,10450)'",
           "-f", "lavfi", "-i", f"aevalsrc='0.1*sin(2*PI*440*t)*({tones})':s=16000:d=1436.084",
           "-frames:v", "34466", "-c:v", "libx264", "-preset", "ultrafast", "-g", "48", "-threads", "1",
           "-c:a", "aac", str(path))
    ffmpeg("-f", "lavfi", "-i", "color=c=0x204030:s=90x160:r=24:d=1",
           "-c:v", "libx264", "-threads", "1", str(lower))
    media = probe(path)
    return media, probe(lower), frame_times(media)


def has_caption(path, time):
    frame = _frame(path, seconds(time))
    # Проверяем белый текст в исходно тёмной верхней половине, а не только файл SRT.
    assert len(frame) == 360 * 640 * 3
    region = frame[210 * 360 * 3:320 * 360 * 3]
    return sum(min(r, g, b) > 225 for r, g, b in zip(region[::3], region[1::3], region[2::3])) > 15


@pytest.mark.parametrize("ad_pause", [False, True])
def test_short_export_has_first_caption_after_the_splice(files, tmp_path, ad_pause):
    media, lower = (probe(path) for path in files[:2])
    clean = clean_timeline(frame_times(media), [Exclusion(F(".5"), F("1.5"), "op"),
                                                Exclusion(F("2.8"), F(3), "ed")])
    part, = clean.parts(count=1)
    ads = (Advertisement(lower.path, 1, F(".4"), F(".5"), mode="fullscreen"),) if ad_pause else ()
    plan = plan_advertisements([part], 30, AdvertisementProject(ads))[1]
    source = (Cue(F(".6"), F("1.4"), "Опенинг"), Cue(F("1.6"), F(2), "После опенинга"),
              Cue(F("2.85"), F("2.95"), "Эндинг"))
    style = SubtitleStyle()
    local = local_subtitles(clean.subtitles(source)[0], plan, 360, style)
    output = tmp_path / "Субтитры после стыка.mp4"
    export_part(media, lower, part, output, ExportOptions(360, 640), cues=local, style=style, ad_plan=plan)
    export_srt(local, output.with_suffix(".srt"))
    delay = F(".5") if ad_pause else F(0)
    first = F(".6") + delay
    assert import_file(output.with_suffix(".srt")) == (Cue(first, F(1) + delay, "После опенинга"),)
    assert has_caption(output, first)
    assert not has_caption(output, first - F(1, 30))


@pytest.mark.long_subtitle_export
@pytest.mark.parametrize("cuts,ad_pause,part_start,removed,expected", [
    pytest.param((), False, F(359), F(0), (INTRO, RESTORED, FIRST, NEXT, MIDDLE), id="original"),
    pytest.param((OP,), False, F("337.125"), F("87.5"), (BEFORE, FIRST, NEXT, MIDDLE), id="op"),
    pytest.param((OP, ED), False, F("340.75"), F("87.5"), (BEFORE, FIRST, NEXT, MIDDLE, LAST), id="op-ed"),
    pytest.param((OP, ED), True, F("340.75"), F("87.5"), (BEFORE, FIRST, NEXT, MIDDLE, LAST), id="op-ed-ad"),
    pytest.param((REVISED_OP, ED), False, F(4091, 12), F(87), (BEFORE, RESTORED, FIRST, NEXT, MIDDLE, LAST),
                 id="edited-boundary"),
])
def test_part_four_renders_post_splice_subtitles(long_episode, tmp_path, caplog,
                                                 cuts, ad_pause, part_start, removed, expected):
    media, lower, frames = long_episode
    clean = clean_timeline(frames, cuts)
    parts = clean.parts(seconds=F(120), spread_remainder=True)
    part = parts[3]
    assert part.start == part_start
    if cuts == (OP, ED):
        assert len(parts) == 11 and part.duration == F(2726, 24)
        assert part.source_spans[0][1] == OP.start and part.source_spans[1][0] == OP.end
        assert OP.start - part.start == F(43, 6)
    ads = (Advertisement(lower.path, 4, F(3), F(2), mode="fullscreen"),) if ad_pause else ()
    plan = plan_advertisements(parts, 24, AdvertisementProject(ads))[4]
    style = SubtitleStyle()
    output = tmp_path / "Часть №4.mp4"
    with caplog.at_level(logging.INFO, logger="series_split_studio"):
        story, warnings = clean.subtitles(SOURCE_CUES, trace=True)
        local = local_subtitles(story, plan, 360, style, trace=True)
        export_part(media, lower, part, output, ExportOptions(360, 640, fps=24), cues=local, style=style, ad_plan=plan)
        export_srt(local, output.with_suffix(".srt"))
    assert not warnings
    expected_story = tuple(cue.text for cue in SOURCE_CUES
                           if not any(item.start <= cue.start and cue.end <= item.end for item in cuts))
    assert tuple(cue.text for cue in story) == expected_story

    def local_time(cue, time):
        return time - part_start - (removed if cue.start >= REVISED_OP.end else 0) + (2 if ad_pause else 0)

    expected_local = tuple(Cue(local_time(cue, cue.start), local_time(cue, cue.end), cue.text) for cue in expected)
    assert local == expected_local
    assert output.with_suffix(".srt").read_text(encoding="utf-8") == srt_text(expected_local)
    assert [cue.text for cue in import_file(output.with_suffix(".srt"))] == [cue.text for cue in expected]
    assert abs(probe(output).duration - F(plan.frames, 24)) <= F(1, 24)
    for cue in expected_local:
        frame_time = F(ceil(cue.start * 24), 24)
        assert has_caption(output, frame_time), (cue, frame_time)
    first = next(cue for cue in expected_local if cue.text == FIRST.text)
    assert not has_caption(output, F(ceil(first.start * 24) - 1, 24))
    audio = array.array("h", ffmpeg("-ss", seconds(first.start + F(".2")), "-i", str(output), "-t", "0.2",
                                     "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-"))
    assert _tone(audio, 440) > 600
    if ad_pause:
        assert not has_caption(output, F(4))
    for stage in ("исходник до исключений", "сюжет после исключений", "локально до рекламы",
                  "выход после рекламы", "ASS", "SRT"):
        assert stage in caplog.text
    assert FIRST.text not in caplog.text
