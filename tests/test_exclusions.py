from fractions import Fraction as F

import pytest

from series_split_studio.advertisements import Advertisement, AdvertisementProject, ChromaKey, plan_advertisements
from series_split_studio.errors import StudioError
from series_split_studio.exclusions import Exclusion, clean_timeline, parse_time, snap_interval
from series_split_studio.export import ExportOptions, export_part, export_srt
from series_split_studio.media import FrameTimes, frame_times, probe
from series_split_studio.subtitles import Cue, Word, import_file
from test_advertisements import _rms, _sound, _track, assets
from test_chromakey import chroma_video
from test_video import _frame, _tone


def test_example_keeps_post_credit_scene_and_sets_ad_clock():
    frames = FrameTimes(tuple(map(F, range(1500))), F(1500))
    clean = clean_timeline(frames, [Exclusion(F(120), F(210), "op"), Exclusion(F(1350), F(1440), "ed")])
    assert (clean.removed, clean.frames.end) == (180, 1320)
    parts = clean.parts(seconds=F(120))
    assert len(parts) == 11
    assert parts[-1].source_spans == ((1290, 1350), (1440, 1500))
    assert all(part.duration == 120 for part in parts)


def test_overlaps_candidates_toggles_and_frame_rounding():
    frames = FrameTimes(tuple(F(i, 2) for i in range(20)), F(10))
    a = Exclusion(F(".55"), F("3.08"), "op")
    b = Exclusion(F(2), F(4), "other")
    c = Exclusion(F(4), F(5), "ed", confirmed=False)
    d = Exclusion(F(6), F(7), enabled=False)
    clean = clean_timeline(frames, [a, b, c, d])
    assert snap_interval(a, frames) == Exclusion(F(".5"), F(3), "op")
    assert clean.removed == F("3.5")
    assert clean.source_to_clean(F(3)) is None
    assert clean.source_to_clean(F(4)) == F(".5")
    assert clean.parts(count=2)[0].source_spans[0] == (0, F(".5"))
    assert clean_timeline(frames, [a], remove_op=False).frames == frames
    assert parse_time("01:02:03.125") == F("3723.125")
    with pytest.raises(StudioError, match="вся серия"):
        clean_timeline(frames, [Exclusion(F(0), F(10))])
    with pytest.raises(StudioError, match="выходит"):
        clean_timeline(frames, [Exclusion(F(9), F(11))])


def test_subtitles_drop_words_inside_cut_and_flag_unaligned():
    frames = FrameTimes(tuple(map(F, range(10))), F(10))
    clean = clean_timeline(frames, [Exclusion(F(2), F(4)), Exclusion(F(6), F(7))])
    words = (Word(F(1), F(2), "До"), Word(F(2), F(3), " ОП"), Word(F(4), F(5), " После"))
    cues, warnings = clean.subtitles((Cue(F(1), F(5), "До ОП После", words),
                                      Cue(F(5), F(8), "Текст без меток"), Cue(F(8), F(9), "Конец")))
    assert [(cue.start, cue.end, cue.text) for cue in cues] == [(1, 2, "До"), (2, 3, "После"), (5, 6, "Конец")]
    assert warnings == 1


def test_export_joins_scenes_audio_captions_gameplay_and_chroma(assets, chroma_video, tmp_path):
    main, lower, *_ = assets
    media = probe(main)
    clean = clean_timeline(frame_times(media), [Exclusion(F(".5"), F("1.5"), "op")])
    part, = clean.parts(count=1)
    assert part.source_spans == ((0, F(".5")), (F("1.5"), 3))
    ad = Advertisement(chroma_video, "all", F(".6"), F(".5"), mode="fullscreen",
                       chroma_key=ChromaKey(enabled=True))
    plan = plan_advertisements([part], 30, AdvertisementProject((ad,)))[1]
    cues, _ = clean.subtitles((Cue(F("1.6"), F(2), "Сюжет"),))
    mapped = plan.map_subtitles(cues)
    output = tmp_path / "Чистая серия.mp4"
    export_part(media, probe(lower), part, output, ExportOptions(720, 1280), ad_plan=plan, cues=mapped)
    export_srt(mapped, output.with_suffix(".srt"))
    assert probe(output).duration == F("2.5")
    original, rendered = _track(main, 10, 100), _track(output, 10, 100)
    expected = original[:15] + original[45:48] + [original[47]] * 15 + original[48:]
    assert len(rendered) == len(expected) == 75
    assert max(abs(a - b) for a, b in zip(rendered, expected)) < 6
    frame = _frame(output, "0.8")
    index = (300 * 720 + 360) * 3
    assert frame[index] > 225 and max(frame[index + 1:index + 3]) < 30
    game = _track(output, 10, 900)
    assert abs(game[10] - game[55]) < 6  # Геймплей повторяется каждые 45 кадров.
    samples = _sound(output)
    assert _tone(samples[9600:14400], 440) > 500
    assert _rms(samples[33600:45600]) < 20
    assert _tone(samples[57600:62400], 660) > 500
    assert import_file(output.with_suffix(".srt")) == (Cue(F("1.1"), F("1.5"), "Сюжет"),)


def test_speech_cache_rejects_old_partial_transcript_and_preserves_source_timestamps(assets, tmp_path, monkeypatch):
    import json
    import wave
    from series_split_studio import speech

    media = probe(assets[0])
    calls = []

    def recognize(path, options, cache, notify):
        with wave.open(str(path), "rb") as audio:
            calls.append(audio.getnframes())
        return speech.Transcript("ru", (Cue(F("1.7"), F("2.1"), "Речь"),))

    monkeypatch.setattr(speech, "_recognize", recognize)
    options = speech.SpeechOptions()
    cache = tmp_path / "Speech"
    cache.mkdir()
    key = speech._cache_key(media, media.audio[0].index, options)
    (cache / f"{key}.json").write_text(json.dumps({"schema": speech.CACHE_SCHEMA, "language": "ru",
                                                   "cues": [], "cleaned": True}), encoding="utf-8")
    result = speech.transcribe(media, None, cache, options)
    assert calls[0] >= 48000
    assert result.cues == (Cue(F("1.7"), F("2.1"), "Речь"),)
    clean = clean_timeline(frame_times(media), [Exclusion(F(".5"), F("1.5"))])
    assert clean.subtitles(result.cues)[0] == (Cue(F(".7"), F("1.1"), "Речь"),)
    assert speech.transcribe(media, None, cache, options) == result
    assert len(calls) == 1
