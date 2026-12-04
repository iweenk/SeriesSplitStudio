import array
import json
import math
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

import pytest

from series_split_studio.errors import StudioError
from series_split_studio.export import ExportOptions, export_part
from series_split_studio.media import frame_times, probe
from series_split_studio.split import split_parts


def ffmpeg(*args: str) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
         "-filter_threads", "1", *args],
        capture_output=True, check=True, timeout=90,
    ).stdout


@pytest.fixture(scope="module", autouse=True)
def require_tools():
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            pytest.fail(f"{tool} должен быть доступен в PATH для интеграционных тестов")


@pytest.fixture(scope="module")
def sources(tmp_path_factory):
    directory = tmp_path_factory.mktemp("Исходные видео")
    main = directory / "Основное видео.mkv"
    lower = directory / "Нижнее видео.mp4"
    frames = ("color=gray:s=320x180:r=30:d=2.2,"
              "drawbox=x=0:y=0:w=56:h=ih:color=red:t=fill,"
              "drawbox=x=264:y=0:w=56:h=ih:color=blue:t=fill,"
              "drawbox=x=135:y=65:w=50:h=50:color=lime:t=fill")
    subtitles = directory / "Субтитры.srt"
    subtitles.write_text("1\n00:00:00,000 --> 00:00:01,000\nTest\n", encoding="utf-8")
    ffmpeg("-f", "lavfi", "-i", frames,
           "-f", "lavfi", "-i", "sine=f=440:r=48000:d=2.2",
           "-f", "lavfi", "-i", "sine=f=660:r=48000:d=2.2", "-i", str(subtitles),
           "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:s",
           "-metadata:s:a:1", "language=rus", "-c:v", "ffv1", "-threads", "1",
           "-c:a", "pcm_s16le", "-c:s", "srt", str(main))
    ffmpeg("-f", "lavfi", "-i",
           "color=blue:s=180x320:r=30:d=0.4,drawbox=c=yellow:t=fill:enable='gte(t,0.2)'",
           "-f", "lavfi", "-i", "sine=f=1000:r=48000:d=0.4",
           "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(lower))
    return main, lower


def test_probe_streams(sources):
    main, _ = sources
    media = probe(main)
    assert (media.width, media.height, media.display_aspect, media.fps) == (320, 180, Fraction(16, 9), 30)
    assert [track.index for track in media.audio] == [1, 2]
    assert media.audio[1].language == "rus"
    assert media.subtitles[0].codec == "subrip"
    assert media.duration == Fraction("2.2")


def test_actual_180_seconds_split(tmp_path):
    source = tmp_path / "Длинный таймер.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=s=32x32:r=2:d=180", "-c:v", "libx264",
           "-threads", "1", str(source))
    parts = split_parts(frame_times(probe(source)), count=3)
    assert [(part.start, part.end) for part in parts] == [(0, 60), (60, 120), (120, 180)]


def _pixel(frame: bytes, x: int, y: int, width: int = 1080) -> tuple[int, ...]:
    offset = 3 * (y * width + x)
    return tuple(frame[offset:offset + 3])


def _frame(path: Path, seconds: str) -> bytes:
    return ffmpeg("-ss", seconds, "-i", str(path), "-frames:v", "1",
                  "-c:v", "rawvideo", "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-")


def _tone(samples: array.array, hz: int) -> float:
    angle = 2 * math.pi * hz / 48000
    real = sum(value * math.cos(angle * n) for n, value in enumerate(samples))
    imaginary = sum(value * math.sin(angle * n) for n, value in enumerate(samples))
    return math.hypot(real, imaginary) / len(samples)


def test_cli_export_layout_loop_audio_and_no_overwrite(sources, tmp_path):
    main, lower = sources
    directory = tmp_path / "Готовые ролики"
    command = [
        sys.executable, "-m", "series_split_studio", "export", str(main), str(lower),
        "--count", "2", "--audio-index", "2", "--output", str(directory), "--name", "Серия 1",
    ]
    subprocess.run(command, capture_output=True, check=True, timeout=120)
    results = sorted(directory.glob("*.mp4"))
    assert [path.name for path in results] == ["Серия 1_Part_001.mp4", "Серия 1_Part_002.mp4"]
    for path in results:
        raw = subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)])
        video, audio = json.loads(raw)["streams"]
        assert (video["width"], video["height"], video["pix_fmt"]) == (1080, 1920, "yuv420p")
        assert video["sample_aspect_ratio"] == "1:1"
        assert video["codec_name"] == "h264"
        assert audio["codec_name"] == "aac"
        assert video["avg_frame_rate"] == "30/1"
        assert video["nb_frames"] == "33"
        assert abs(Fraction(audio["duration"]) - Fraction("1.1")) <= Fraction(1, 30)
        header = path.read_bytes()
        assert 0 < header.index(b"moov") < header.index(b"mdat")

    path = results[0]
    frame = _frame(path, "0.1")
    for x in (10, 1070):
        red, green, blue = _pixel(frame, x, 480)
        assert max(red, green, blue) - min(red, green, blue) < 12
        assert 110 < red < 145  # Цвет исходного серого поля.

    def green_pixels(points):
        return sum(
            g > 180 and r < 70 and b < 70
            for r, g, b in (_pixel(frame, x, y) for x, y in points)
        )

    box_width = green_pixels((x, 480) for x in range(1080))
    box_height = green_pixels((540, y) for y in range(960))
    assert abs(box_width - 50 * 960 / 180) <= 12
    assert abs(box_width - box_height) <= 4

    for time in ("0.1", "0.5", "0.9"):
        red, green, blue = _pixel(_frame(path, time), 540, 1440)
        assert blue > 200 and red < 40 and green < 40
    for time in ("0.3", "0.7"):
        red, green, blue = _pixel(_frame(path, time), 540, 1440)
        assert red > 200 and green > 200 and blue < 40

    samples = array.array("h", ffmpeg("-ss", "0.1", "-i", str(path), "-t", "0.5", "-vn",
                                    "-ac", "1", "-ar", "48000", "-f", "s16le", "-"))
    assert _tone(samples, 660) > 1000
    assert _tone(samples, 440) < 80
    assert _tone(samples, 1000) < 80
    before = [file.read_bytes() for file in results]
    attempt = subprocess.run(command, capture_output=True, timeout=30)
    assert attempt.returncode == 1
    assert [file.read_bytes() for file in results] == before
    assert not list(directory.glob("*.partial"))


def test_variable_frame_rate_boundaries_and_no_audio(tmp_path, sources):
    source = tmp_path / "VFR.mkv"
    _, lower = sources
    ffmpeg("-f", "lavfi", "-i",
           "color=red:s=64x64:r=10:d=0.6,drawbox=c=blue:t=fill:enable='gte(t,0.3)',"
           "select='eq(n,0)+eq(n,1)+eq(n,3)+eq(n,5)'",
           "-fps_mode", "vfr", "-c:v", "ffv1", "-threads", "1", str(source))
    media = probe(source)
    timeline = frame_times(media)
    assert timeline.starts == tuple(Fraction(time, 10) for time in (0, 1, 3, 5))
    assert timeline.end == Fraction("0.6")
    first, second = split_parts(timeline, count=2)
    assert first.end == second.start == Fraction("0.3")
    for part, channel in [(first, 0), (second, 2)]:
        path = tmp_path / f"part{part.number}.mp4"
        export_part(media, probe(lower), part, path, ExportOptions(720, 1280, 30))
        assert not probe(path).audio
        for time in ("0", "0.266"):
            pixel = _pixel(_frame(path, time), 360, 320, 720)
            assert pixel[channel] > 200
        assert probe(path).duration == Fraction("0.3")


def test_invalid_media_and_audio_index(sources, tmp_path):
    main, lower = sources
    damaged = tmp_path / "broken.mp4"
    damaged.write_bytes(b"not an mp4")
    with pytest.raises(StudioError, match="ffprobe"):
        probe(damaged)
    media = probe(main)
    target = tmp_path / "unexpected.mp4"
    with pytest.raises(StudioError, match="индексом 99"):
        export_part(media, probe(lower), split_parts(frame_times(media), count=1)[0],
                    target, ExportOptions(audio_index=99))
    assert not target.exists()


def test_single_high_fps_frame_exports(tmp_path, sources):
    source = tmp_path / "frame.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=red:s=64x64:r=120", "-frames:v", "1",
           "-c:v", "libx264", "-threads", "1", str(source))
    main = probe(source)
    target = tmp_path / "single.mp4"
    export_part(main, probe(sources[1]), split_parts(frame_times(main), count=1)[0],
                target, ExportOptions(720, 1280, 30))
    assert abs(probe(target).duration - Fraction(1, 30)) < Fraction(1, 1000)


def test_short_audio_track_padded_in_later_part(tmp_path, sources):
    source = tmp_path / "short audio.mkv"
    ffmpeg("-f", "lavfi", "-i", "color=red:s=64x64:r=30:d=1",
           "-f", "lavfi", "-i", "sine=f=440:r=48000:d=0.1",
           "-c:v", "ffv1", "-threads", "1", "-c:a", "pcm_s16le", str(source))
    main = probe(source)
    _, part = split_parts(frame_times(main), count=2)
    target = tmp_path / "silence.mp4"
    export_part(main, probe(sources[1]), part, target, ExportOptions(720, 1280, 30))
    silence = ffmpeg("-i", str(target), "-vn", "-f", "s16le", "-")
    assert silence and not any(silence)


@pytest.mark.parametrize(("extension", "encoder"), [
    ("mp4", "libx264"), ("mkv", "ffv1"), ("mov", "libx264"),
    ("avi", "mpeg4"), ("webm", "libvpx-vp9"),
])
def test_probe_supported_containers(tmp_path, extension, encoder):
    source = tmp_path / f"Видео.{extension}"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=64x36:r=10:d=0.3",
           "-c:v", encoder, "-threads", "1", str(source))
    media = probe(source)
    assert (media.width, media.height, media.display_aspect) == (64, 36, Fraction(16, 9))
    times = frame_times(media)
    assert times.starts == (0, Fraction("0.1"), Fraction("0.2"))
    assert times.end == Fraction("0.3")


def test_embedded_subtitles_and_container_start(sources, tmp_path):
    from series_split_studio.subtitles import Cue, import_track

    main, _ = sources
    shifted = tmp_path / "Другая точка отсчёта.mkv"
    ffmpeg("-i", str(main), "-map", "0", "-c", "copy", "-output_ts_offset", "5", str(shifted))
    media = probe(shifted)
    assert media.start == 5
    assert import_track(media, media.subtitles[0].index) == (Cue(0, 1, "Test"),)
    with pytest.raises(StudioError, match="нет дорожки субтитров"):
        import_track(media, media.video_index)


def test_graphical_subtitle_stream_message(sources):
    from dataclasses import replace
    from series_split_studio.media import Track
    from series_split_studio.subtitles import import_track

    media = replace(probe(sources[0]), subtitles=(Track(3, "hdmv_pgs_subtitle", "", ""),))
    with pytest.raises(StudioError, match="графические субтитры"):
        import_track(media, 3)


def test_delay_and_selected_audio_track_extract(sources, tmp_path):
    import wave

    from series_split_studio.speech import extract_audio

    main, _ = sources
    shifted = tmp_path / "Отложенное аудио.mkv"
    ffmpeg("-i", str(main), "-itsoffset", "0.5", "-i", str(main),
           "-map", "0:v", "-map", "0:a:0", "-map", "1:a:1", "-c", "copy", str(shifted))
    output = tmp_path / "Речь.wav"
    extract_audio(probe(shifted), 2, output)
    with wave.open(str(output), "rb") as wav:
        assert wav.getframerate() == 16000
        assert wav.getnchannels() == 1
        assert not any(wav.readframes(7900))
        wav.setpos(8000)
        pcm = array.array("h", wav.readframes(8000))
        # Частота оценивается по числу периодов; оба тестовых тона имеют одну амплитуду.
        rising_crossings = sum(a <= 0 < b for a, b in zip(pcm, pcm[1:]))
        assert 329 <= rising_crossings <= 331


def test_cli_burns_cyrillic_above_seam_and_seeks_srt(sources, tmp_path):
    from series_split_studio.subtitles import Cue, import_file

    main, lower = sources
    subtitle = tmp_path / "Диалог [1].srt"
    output = tmp_path / "Готово [2]"
    subtitle.write_text(
        "1\n00:00:00,900 --> 00:00:01,400\nЖЖЖ Жёлтый мир\nТочная метка\n\n"
        "2\n00:00:01,700 --> 00:00:01,900\nЯЯЯ Ясный день\n",
        encoding="utf-8",
    )
    subprocess.run([
        sys.executable, "-m", "series_split_studio", "export", str(main), str(lower),
        "--count", "2", "--subtitle-file", str(subtitle), "--srt", "--height", "1280",
        "--output", str(output), "--name", "Диалог",
    ], check=True, timeout=90)
    first, second = sorted(output.glob("*.mp4"))
    text = "ЖЖЖ Жёлтый мир\nТочная метка"
    assert import_file(first.with_suffix(".srt")) == (Cue(Fraction("0.9"), Fraction("1.1"), text),)
    assert import_file(second.with_suffix(".srt")) == (
        Cue(0, Fraction("0.3"), text), Cue(Fraction("0.6"), Fraction("0.8"), "ЯЯЯ Ясный день"),
    )
    assert not probe(first).subtitles

    def bright_pixels(path: Path, time: str) -> set[tuple[int, int]]:
        frame = _frame(path, time)
        return {(index % 720, index // 720)
                for index in range(len(frame) // 3) if min(frame[index * 3:index * 3 + 3]) > 220}

    assert not bright_pixels(first, "0.8")
    before_boundary = bright_pixels(first, "0.9")
    after_boundary = bright_pixels(second, "0")
    assert len(before_boundary) > 400 and len(after_boundary) > 400
    before_rows = [y for _, y in before_boundary]
    after_rows = [y for _, y in after_boundary]
    # Антиалиасинг шрифта и кодирование могут сдвинуть границу ярких пикселей на строку.
    assert abs(min(before_rows) - min(after_rows)) <= 2
    assert abs(max(before_rows) - max(after_rows)) <= 2
    assert all(320 < y < 640 and 42 <= x < 678 for x, y in after_boundary)
    left, right = min(x for x, _ in after_boundary), max(x for x, _ in after_boundary)
    assert abs((left + right) / 2 - 360) <= 4
    assert not bright_pixels(second, "0.3")
    different_text = bright_pixels(second, "0.6")
    assert len(different_text) > 200 and different_text != after_boundary
    assert not bright_pixels(second, "0.8")
