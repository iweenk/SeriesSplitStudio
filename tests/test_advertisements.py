import array
import json
import math
import subprocess
import sys
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from series_split_studio.advertisements import (
    Advertisement,
    AdvertisementProject,
    load_advertisements,
    plan_advertisements,
)
from series_split_studio.errors import StudioError
from series_split_studio.export import ExportOptions, export_part
from series_split_studio.media import frame_times, probe
from series_split_studio.split import Part, split_parts
from series_split_studio.subtitles import Cue, import_file
from test_video import _frame, _tone, ffmpeg


def test_project_applies_template_and_delays_only_selected_parts(tmp_path):
    image = tmp_path / "Объявление.png"
    image.touch()
    config = tmp_path / "Реклама.json"
    config.write_text(json.dumps({
        "ads": [
            {"part": "all", "at": "00:01:00", "file": image.name},
            {"part": 2, "at": 120, "file": image.name, "duration": 3},
            {"part": 2, "at": 135, "file": image.name, "duration": 1, "mode": "banner"},
        ],
    }, ensure_ascii=False), encoding="utf-8-sig")
    parts = [Part(1, Fraction(0), Fraction(180)), Part(2, Fraction(180), Fraction(360))]
    plans = plan_advertisements(parts, 30, load_advertisements(config))
    assert plans[1].frames == 182 * 30
    assert plans[1].placements[0].start == 60 * 30
    assert plans[1].placements[0].end == 62 * 30
    assert plans[1].placements[0].ad.file == image
    assert plans[2].frames == 185 * 30
    assert [item.start for item in plans[2].placements] == [60 * 30, 122 * 30, 140 * 30]


@pytest.mark.parametrize(("changes", "message"), [
    ({"at": -1}, "Начало рекламы"),
    ({"duration": 0}, "длительность положительной"),
    ({"at": 4}, "Недопустимый тайм-код"),
    ({"duration": Fraction(1, 100)}, "Недопустимый тайм-код"),
    ({"part": 2}, "нет в плане"),
    ({"at": 3, "mode": "banner"}, "выходит за конец"),
    ({"rect": (900, 0, 400, 200)}, "должен помещаться"),
    ({"opacity": 2}, "числом от 0 до 1"),
    ({"fade_in": 2, "fade_out": 1}, "должны помещаться"),
])
def test_invalid_placements(changes, message):
    with pytest.raises(StudioError, match=message):
        ad = replace(Advertisement(Path("ad.png"), 1, Fraction(1)), **changes)
        plan_advertisements([Part(1, Fraction(0), Fraction(3))], 30, AdvertisementProject((ad,)))


def test_overlaps_and_duration_limit():
    part = Part(1, Fraction(0), Fraction(3))
    banner = Advertisement(Path("ad.png"), 1, Fraction(0), mode="banner")
    pause = Advertisement(Path("ad.png"), 1, Fraction(1))
    with pytest.raises(StudioError, match="Пересекающиеся"):
        plan_advertisements([part], 30, AdvertisementProject((banner, pause)))
    with pytest.raises(StudioError, match="max_duration"):
        plan_advertisements([part], 30, AdvertisementProject((pause,), max_duration=Fraction(4)))


@pytest.fixture(scope="module")
def assets(tmp_path_factory):
    folder = tmp_path_factory.mktemp("Исходники для рекламы")
    main = folder / "Сюжет.mp4"
    game = folder / "Геймплей.mp4"
    image = folder / "Белая реклама.png"
    video = folder / "Рекламное видео.mp4"
    ffmpeg("-f", "lavfi", "-i", "nullsrc=s=160x90:r=30:d=3,geq=lum='30+2*N':cb=128:cr=128",
           "-f", "lavfi", "-i", "aevalsrc='0.1*sin(2*PI*if(lt(t,1),440,660)*t)':s=48000:d=3",
           "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(main))
    ffmpeg("-f", "lavfi", "-i", "nullsrc=s=90x160:r=30:d=1.5,geq=lum='48+3*N':cb=128:cr=128",
           "-c:v", "libx264", "-threads", "1", str(game))
    ffmpeg("-f", "lavfi", "-i", "color=white:s=120x100", "-frames:v", "1", "-threads", "1", str(image))
    ffmpeg("-f", "lavfi", "-i", "color=red:s=64x64:r=30:d=0.5",
           "-f", "lavfi", "-i", "sine=f=880:r=48000:d=0.5",
           "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(video))
    return main, game, image, video


def _track(path, x, y):
    raw = ffmpeg("-i", str(path), "-vf", f"crop=2:2:{x}:{y},format=gray",
                 "-threads", "1", "-f", "rawvideo", "-")
    return list(raw[::4])


def _close(actual, expected, tolerance=4):
    assert len(actual) == len(expected)
    assert max(abs(a - b) for a, b in zip(actual, expected)) <= tolerance


def _sound(path):
    return array.array("h", ffmpeg("-i", str(path), "-vn", "-ac", "1", "-ar", "48000", "-f", "s16le", "-"))


def _rms(samples):
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


def _bright_area(path, timestamp, width=1080, height=1920):
    frame = _frame(path, timestamp)
    return sum(
        min(frame[i:i + 3]) > 220
        for y in range(int(height * 0.41), height // 2)
        for i in range(3 * y * width, 3 * (y + 1) * width, 3)
    )


def test_pause_cli_keeps_every_story_frame_and_resynchronizes(assets, tmp_path):
    main, game, image, _ = assets
    config = tmp_path / "План рекламы.json"
    config.write_text(json.dumps({
        "ads": [{"file": str(image), "at": 1, "part": 1, "rect": [220, 180, 400, 240]}],
    }, ensure_ascii=False), encoding="utf-8")
    subtitle = tmp_path / "Текст.srt"
    subtitle.write_text("1\n00:00:00,700 --> 00:00:01,400\nПривет мир\n", encoding="utf-8")
    subprocess.run([
        sys.executable, "-m", "series_split_studio", "export", str(main), str(game), "--count", "1",
        "--ads", str(config), "--subtitle-file", str(subtitle), "--srt", "--output", str(tmp_path),
        "--name", "Готово",
    ], check=True, timeout=90)
    result = tmp_path / "Готово_Part_001.mp4"
    info = probe(result)
    assert (info.width, info.height, info.fps, info.duration) == (1080, 1920, 30, 5)
    upper = _track(result, 10, 100)
    source = _track(main, 20, 20)
    _close(upper[:30] + upper[90:], source)
    _close(upper[30:90], [upper[29]] * 60, 2)
    _close(_track(result, 300, 240)[30:90], [255] * 60, 4)
    lower = _track(result, 10, 1400)
    loop = _track(game, 20, 20)
    _close(lower, (loop * 4)[:150])

    samples = _sound(result)
    assert _tone(samples[43200:45600], 440) > 500
    assert _rms(samples[50000:140000]) < 15
    assert _tone(samples[145000:147400], 660) > 500
    assert _tone(samples[145000:147400], 440) < 70
    text = "Привет мир"
    assert import_file(result.with_suffix(".srt")) == (
        Cue(Fraction("0.7"), 1, text), Cue(3, Fraction("3.4"), text),
    )
    assert _bright_area(result, "0.8") > 100
    assert _bright_area(result, "1.5") == 0
    assert _bright_area(result, "3.1") > 100
    assert _bright_area(result, "3.5") == 0


def _render(assets, tmp_path, ads, *, cues=()):
    main, game, _, _ = assets
    media = probe(main)
    part, = split_parts(frame_times(media), count=1)
    options = ExportOptions(720, 1280, 30)
    ad_plan = plan_advertisements([part], options.fps, AdvertisementProject(tuple(ads)))[1]
    result = tmp_path / "Результат.mp4"
    export_part(media, probe(game), part, result, options, cues=ad_plan.map_subtitles(cues), ad_plan=ad_plan)
    return result, ad_plan


def test_freeze_gameplay_at_start_and_end_and_keep_subtitles(assets, tmp_path):
    main, game, image, _ = assets
    start = Advertisement(image, 1, Fraction(0), Fraction("0.5"),
                          keep_subtitles=True, pause_gameplay=True)
    end = replace(start, at=Fraction(3), duration=Fraction("0.5"))
    cues = (Cue(0, Fraction("0.2"), "Первый кадр"), Cue(Fraction("2.7"), 3, "Последний кадр"))
    result, plan = _render(assets, tmp_path, (start, end), cues=cues)
    assert probe(result).duration == 4
    upper = _track(result, 10, 100)
    source = _track(main, 20, 20)
    assert len(upper) == 120
    _close(upper, [source[0]] * 15 + source + [source[-1]] * 15)
    loop = _track(game, 20, 20)
    game_frames = loop * 2
    _close(_track(result, 10, 1100), [loop[0]] * 15 + game_frames + [game_frames[-1]] * 15)
    local_cues = plan.map_subtitles(cues)
    assert [(cue.start, cue.end) for cue in local_cues] == [
        (0, Fraction("0.5")), (Fraction("0.5"), Fraction("0.7")),
        (Fraction("3.2"), Fraction("3.5")), (Fraction("3.5"), 4),
    ]
    assert _bright_area(result, "0.2", 720, 1280) > 100
    assert _bright_area(result, "3.7", 720, 1280) > 100


def test_fullscreen_mp4_loops_audio_and_second_banner_keeps_story_running(assets, tmp_path):
    main, _, image, video = assets
    pause = Advertisement(video, 1, Fraction("0.5"), Fraction(1),
                          mode="fullscreen", volume=Fraction("0.5"))
    banner = Advertisement(image, 1, Fraction("1.5"), Fraction(1), mode="banner",
                           rect=(300, 1050, 450, 450), opacity=Fraction("0.5"),
                           fade_in=Fraction("0.2"), fade_out=Fraction("0.2"))
    result, plan = _render(assets, tmp_path, (pause, banner))
    assert probe(result).duration == 4
    assert [(ad.start, ad.end) for ad in plan.placements] == [(15, 45), (75, 105)]
    # Полноэкранный красный материал перекрывает кадр с обеих сторон шва.
    raw = _frame(result, "0.8")
    for x, y in ((2, 2), (350, 638), (718, 1278)):
        index = 3 * (720 * y + x)
        red, green, blue = raw[index:index + 3]
        assert red > 230 and max(green, blue) < 25

    upper = _track(result, 10, 100)
    source = _track(main, 20, 20)
    _close(upper[:15] + upper[45:], source)
    outside = _track(result, 10, 915)
    inside = _track(result, 350, 915)
    assert abs(inside[76] - outside[76]) < 18  # Баннер ещё появляется.
    assert abs(inside[91] - (outside[91] + 255) / 2) <= 5  # Смешивание 50%.
    assert abs(inside[104] - outside[104]) < 5
    assert abs(inside[106] - outside[106]) < 5

    samples = _sound(result)
    for begin in (0.65, 1.15):
        offset = round(begin * 48000)
        window = samples[offset:offset + 2400]
        assert _tone(window, 880) > 200
        assert _tone(window, 440) < 50
    assert _tone(samples[124800:127200], 660) > 500


def test_banner_only_does_not_change_runtime_or_mute_story(assets, tmp_path):
    main, _, _, video = assets
    banner = Advertisement(video, 1, Fraction("0.4"), Fraction(1), mode="banner",
                           volume=Fraction(0), short_media="hold")
    result, _ = _render(assets, tmp_path, (banner,))
    assert probe(result).duration == 3
    _close(_track(result, 10, 100), _track(main, 20, 20))
    center = _track(result, 300, 300)
    _close(center[12:42], [center[12]] * 30, 3)
    samples = _sound(result)
    assert _tone(samples[24000:26400], 440) > 500
    assert _tone(samples[24000:26400], 880) < 50


def test_multi_pause_keeps_active_subtitle_page_not_whole_phrase():
    from series_split_studio.subtitle_style import SubtitleStyle, paginate_cues

    cue = Cue(Fraction(0), Fraction(4), "Первая\nВторая\nТретья\nЧетвёртая")
    pages = paginate_cues((cue,), 1080, SubtitleStyle())
    part = Part(1, Fraction(0), Fraction(4))
    first = Advertisement(Path("ad.png"), 1, Fraction(1), keep_subtitles=True)
    second = replace(first, at=Fraction(3), keep_subtitles=False)
    plan = plan_advertisements([part], 30, AdvertisementProject((first, second)))[1]
    result = plan.map_subtitles(pages)
    assert result == (
        Cue(0, 1, "Первая\nВторая"), Cue(1, 3, "Первая\nВторая"),
        Cue(3, 4, "Первая\nВторая"), Cue(4, 5, "Третья\nЧетвёртая"),
        Cue(7, 8, "Третья\nЧетвёртая"),
    )


def test_remaining_advertisement_formats_with_mixed_inputs(assets, tmp_path):
    _, _, _, source = assets
    materials = []
    for extension, encoder in [("jpg", "mjpeg"), ("webp", "libwebp"),
                               ("mov", "libx264"), ("webm", "libvpx-vp9")]:
        file = tmp_path / f"Объявление.{extension}"
        length = ["-frames:v", "1"] if extension in {"jpg", "webp"} else ["-t", "0.2"]
        ffmpeg("-i", str(source), *length, "-an", "-c:v", encoder, "-threads", "1", str(file))
        materials.append(file)
    ads = [Advertisement(path, 1, Fraction(index, 2), Fraction("0.4"), mode="banner")
           for index, path in enumerate(materials)]
    result, _ = _render(assets, tmp_path, ads)
    for moment in ("0.1", "0.6", "1.1", "1.6"):
        frame = _frame(result, moment)
        offset = 3 * (720 * 330 + 300)
        red, green, blue = frame[offset:offset + 3]
        assert red > 230 and max(green, blue) < 30
    assert probe(result).duration == 3
