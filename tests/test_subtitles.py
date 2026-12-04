from fractions import Fraction

import pytest

from series_split_studio.errors import StudioError
from series_split_studio.subtitle_style import SubtitleStyle, render_ass
from series_split_studio.subtitles import Cue, TimelineSpan, Word, import_file, parse_srt, remap_cues, srt_text


def test_srt_unicode_bom_markup_and_roundtrip(tmp_path):
    source = tmp_path / "Текст с пробелами.srt"
    source.write_text(
        "1\n00:00:00,125 --> 00:00:01,040\n<i>Привет</i> &amp; 世界\nВторая строка\n",
        encoding="utf-16",
    )
    expected = (Cue(Fraction("0.125"), Fraction("1.04"), "Привет & 世界\nВторая строка"),)
    assert import_file(source) == expected
    assert parse_srt(srt_text(expected)) == expected


def test_ass_import_keeps_timing_and_text(tmp_path):
    source = tmp_path / "Русские субтитры.ass"
    cues = (Cue(Fraction("2.30"), Fraction("3.40"), "Жёлтый мир\nТочная метка"),)
    source.write_text(render_ass(cues, 1080, 960, SubtitleStyle(), 30), encoding="utf-8")
    assert import_file(source) == cues


def test_invalid_srt():
    with pytest.raises(StudioError, match="Конец субтитра"):
        parse_srt("1\n00:00:02,000 --> 00:00:01,000\nНеверная граница")


def test_remap_crossing_cue_and_word_boundaries():
    words = (Word(Fraction("0.7"), Fraction("1.3"), "Привет"),
             Word(Fraction("1.3"), Fraction("1.4"), " мир"))
    cue = Cue(Fraction("0.5"), Fraction("1.5"), "Привет мир", words)
    next_cue = Cue(1, Fraction("1.75"), "Ровно на границе")
    left = remap_cues((cue, next_cue), TimelineSpan(0, 1))
    right = remap_cues((cue, next_cue), TimelineSpan(1, 2))
    assert left == (Cue(Fraction("0.5"), 1, cue.text, (Word(Fraction("0.7"), 1, "Привет"),)),)
    assert right == (Cue(0, Fraction("0.5"), cue.text, (
        Word(0, Fraction("0.3"), "Привет"), Word(Fraction("0.3"), Fraction("0.4"), " мир"),
    )), Cue(0, Fraction("0.75"), next_cue.text))
    assert cue.words == words


def test_remap_with_gap_and_fractional_positions():
    cue = Cue(Fraction("20.125"), Fraction("24.875"), "Непрерывная реплика")
    mapped = remap_cues((cue,), TimelineSpan(20, 22), TimelineSpan(22, 26, 5))
    assert [(item.start, item.end) for item in mapped] == [
        (Fraction("0.125"), 2), (5, Fraction("7.875")),
    ]


def test_ass_style_wraps_pages_and_does_not_inject_tags():
    text = r"{\pos(1,2)} " + "очень длинная строка " * 12
    style = SubtitleStyle(font="Arial", color="#FE12AA", outline_color="#123456",
                          background="#FEDCBA", background_opacity=0.5, line_length=22)
    result = render_ass((Cue(0, 10, text),), 720, 640, style, 30)
    assert "&H00AA12FE" in result and "&H00563412" in result and "&H80BADCFE" in result
    events = [line for line in result.splitlines() if line.startswith("Dialogue:")]
    assert len(events) > 2
    assert all(line.count(r"\N") <= 1 for line in events)
    assert r"{\pos(1,2)}" not in result
    with pytest.raises(StudioError, match="цвет"):
        SubtitleStyle(color="yellow")


def test_ass_rounding_keeps_frame_boundary_at_fractional_fps_timestamp():
    cues = (Cue(Fraction(2, 30), Fraction(3, 30), "Один кадр"),)
    assert "00:00:00.06,00:00:00.10" in render_ass(cues, 720, 640, SubtitleStyle(), 30)
