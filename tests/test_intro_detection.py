import wave
from fractions import Fraction as F
from pathlib import Path

import numpy as np
import pytest

from series_split_studio.fingerprints import RATE, _features, analyse, audio_source, find_matches
from series_split_studio.intro_library import Library, load_library, make_sample, save_library
from series_split_studio.recurrences import compare_episodes
from test_video import ffmpeg


def music(seed, duration):
    generator = np.random.default_rng(seed)
    hop = RATE // 2
    frequencies = np.geomspace(90, 2600, 40)
    time = np.arange(hop) / RATE
    blocks = []
    for _ in range(round(2 * duration)):
        notes = generator.choice(frequencies, 4, replace=False)
        signal = sum(np.sin(2 * np.pi * note * time) for note in notes)
        blocks.append(.08 * signal * np.minimum(1, np.minimum(time, time[-1] - time) * 55))
    return np.concatenate(blocks)


def track(*items):
    return np.concatenate(items)


def features(signal):
    pcm = np.rint(signal * 32767).astype(np.int16)
    return _features(len(pcm), lambda first, last: pcm[first:last], lambda *_: None)


def wav(path, signal):
    with wave.open(str(path), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(RATE)
        file.writeframes(np.rint(signal * 32767).astype("<i2").tobytes())


@pytest.mark.parametrize(("offset", "gain", "noise", "codec"), [
    (0, 1, 0, "wav"), (9, .40, 0, "wav"), (132, .80, .004, "aac"), (28, .75, .007, "aac"),
])
def test_search_aligns_real_audio_at_different_positions(tmp_path, offset, gain, noise, codec):
    intro = music(10, 8)
    before = music(20, offset) if offset else np.zeros(0)
    source = track(before, intro * gain, music(21, 7))
    source += np.random.default_rng(42).normal(0, noise, len(source))
    raw = tmp_path / "Эпизод с пробелами.wav"
    wav(raw, source)
    target = raw
    if codec == "aac":
        target = tmp_path / "Аудиодорожка.m4a"
        ffmpeg("-i", str(raw), "-c:a", "aac", "-b:a", "32k", str(target))
    cache = tmp_path / "cache"
    media = audio_source(target)
    timeline = analyse(media, cache)
    sample = make_sample("Opening 01", "op", F(2), F(10), raw, features(track(music(30, 2), intro, music(45, 2))))
    results = find_matches(timeline, sample.matrix(), sample.duration, sample.offset, ((F(0), media.duration),))
    assert len(results) == 1, results
    hit = results[0]
    assert abs(hit.start - offset) <= F(".1")
    assert abs(hit.end - offset - 8) <= F(".1")
    assert hit.score >= .82
    notices = []
    np.testing.assert_array_equal(analyse(media, cache, notices.append), timeline)
    assert notices and "кэша" in notices[0]


def test_short_music_and_absent_ending_do_not_match_but_repetitions_show():
    intro = music(10, 8)
    outro = music(11, 8)
    episode = track(music(12, 4), intro[:RATE * 2], music(13, 5), intro, music(14, 3), intro, music(15, 5))
    actual = features(episode)
    reference = make_sample("Opening", "op", F(0), F(8), Path("op.wav"), features(intro))
    missing = make_sample("Ending", "ed", F(0), F(8), Path("ed.wav"), features(outro))
    region = ((F(0), F(35)),)
    matches = find_matches(actual, reference.matrix(), F(8), F(0), region)
    assert [hit.start for hit in matches] == [11, 22]
    assert all(hit.strong for hit in matches)
    assert find_matches(actual, missing.matrix(), F(8), F(0), region) == ()
    assert find_matches(actual, reference.matrix(), F(8), F(0), ((F(0), F(7)),)) == ()


def test_persistent_library_keeps_multiple_variants(tmp_path):
    library = Library("Сериал", 2, [
        make_sample("OP 01", "op", F(0), F(8), Path("one.wav"), features(music(10, 8)), "Первая версия"),
        make_sample("OP 02", "op", F(0), F(8), Path("two.wav"), features(music(12, 8))),
        make_sample("ED 01", "ed", F(0), F(8), Path("ed.wav"), features(music(15, 8))),
    ])
    path = tmp_path / "Переносимая библиотека.json"
    save_library(path, library)
    assert load_library(path) == library
    imported = load_library(path, new_id=True)
    assert imported.id != library.id and imported.samples == library.samples


def test_comparison_recovers_distinct_groups_with_shifted_positions():
    a, b = music(100, 8), music(200, 8)
    tracks = {
        Path("one"): features(track(music(1, 3), a, music(2, 17))),
        Path("two"): features(track(music(3, 9), a, music(4, 17))),
        Path("three"): features(track(music(5, 6), a, music(6, 14))),
        Path("four"): features(track(music(7, 4), b, music(8, 15))),
        Path("five"): features(track(music(9, 8), b, music(19, 12))),
        Path("none"): features(music(22, 24)),
    }
    groups = compare_episodes(tracks, F(6), F(12))
    signatures = {frozenset(item.path.name for item in group.items): group for group in groups}
    for delays in ({"one": 3, "two": 9, "three": 6}, {"four": 4, "five": 8}):
        matched = signatures[frozenset(delays)]
        assert all(abs(item.start - delays[item.path.name]) <= F(".3") for item in matched.items)
    assert all(item.path.name != "none" for group in groups for item in group.items)


def test_fractional_alignment_and_review_grade_for_voice_like_interference(tmp_path):
    intro = music(15, 8)
    background = music(77, 8)
    offset = F("9.037")
    raw = track(music(21, 9), np.zeros(round(float(offset - 9) * RATE)),
                0.75 * intro + .30 * background, music(28, 4))
    reference = make_sample("Opening", "op", F(0), F(8), tmp_path / "source.wav", features(intro))
    hits = find_matches(features(raw), reference.matrix(), F(8), F(0), ((F(0), F(22)),))
    assert len(hits) == 1
    assert abs(hits[0].start - offset) <= F(".1")
    assert .70 <= hits[0].score < .88
    assert not hits[0].strong


def test_cancelled_feature_extraction_does_not_publish_partial_cache(tmp_path):
    from series_split_studio.tools import Cancelled

    path = tmp_path / "Длинная дорожка.wav"
    wav(path, music(51, 65))

    def stop(done, total):
        assert done < total
        raise Cancelled()

    cache = tmp_path / "cache"
    with pytest.raises(Cancelled):
        analyse(audio_source(path), cache, progress=stop)
    assert not list(cache.iterdir())


def test_long_video_can_find_opening_outside_typical_region(tmp_path):
    intro = music(18, 8)
    audio = tmp_path / "Длинная дорожка.wav"
    video = tmp_path / "Длинная серия.mp4"
    wav(audio, track(music(13, 605), intro, music(19, 3)))
    ffmpeg("-f", "lavfi", "-i", "color=black:s=32x32:r=1:d=616", "-i", str(audio),
           "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
           "-c:a", "aac", "-b:a", "32k", str(video))
    source = audio_source(video)
    content = analyse(source, tmp_path / "cache")
    sample = make_sample("Поздний OP", "op", F(0), F(8), audio, features(intro))
    assert find_matches(content, sample.matrix(), F(8), F(0), ((F(0), F(600)),)) == ()
    hit, = find_matches(content, sample.matrix(), F(8), F(0), ((F(0), F(616)),))
    assert abs(hit.start - 605) <= F(".1")
