import json
from fractions import Fraction
from pathlib import Path

import pytest

from series_split_studio.advertisements import Advertisement, AdvertisementProject, ChromaKey, plan_advertisements
from series_split_studio.errors import StudioError
from series_split_studio.export import ExportOptions, export_part, export_srt, nvidia_encoder_available
from series_split_studio.gui.project import Project, load_project, save_project
from series_split_studio.media import frame_times, probe
from series_split_studio.split import Part, split_parts
from series_split_studio.subtitles import Cue, import_file
from test_advertisements import _bright_area, _rms, _sound, assets
from test_video import _frame, _tone, ffmpeg


@pytest.fixture(scope="module")
def chroma_video(tmp_path_factory):
    path = tmp_path_factory.mktemp("Материалы хромакея") / "Зелёный фон.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=c=0x00FF00:s=1080x1920:r=30:d=0.3,"
           "drawbox=x=400:y=300:w=280:h=380:c=red:t=fill",
           "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1", str(path))
    return path


def _render(assets, tmp_path, ad, *, encoder="libx264", cues=()):
    main, gameplay, _, _ = assets
    media = probe(main)
    part, = split_parts(frame_times(media), count=1)
    options = ExportOptions(720, 1280, 30, encoder=encoder)
    plan = plan_advertisements([part], options.fps, AdvertisementProject((ad,)))[1]
    result = tmp_path / "Экспорт.mp4"
    mapped = plan.map_subtitles(cues)
    export_part(media, probe(gameplay), part, result, options, cues=mapped, ad_plan=plan)
    export_srt(mapped, result.with_suffix(".srt"))
    return result


def _pixel(frame, x, y, width=720):
    index = 3 * (width * y + x)
    return tuple(frame[index:index + 3])


def _gray(pixel):
    return min(pixel) > 15 and max(pixel) - min(pixel) < 10


def _red(pixel):
    return pixel[0] > 225 and max(pixel[1:]) < 30


@pytest.mark.parametrize("mode", ["pause", "banner", "fullscreen"])
def test_chroma_video_reveals_both_tracks_and_preserves_story(assets, chroma_video, tmp_path, mode):
    rect = None if mode == "fullscreen" else (0, 0, 1080, 1920)
    ad = Advertisement(chroma_video, 1, Fraction(1), Fraction("0.7"), mode=mode,
                       rect=rect, chroma_key=ChromaKey(enabled=True))
    text = "Сюжет продолжается"
    result = _render(assets, tmp_path, ad, cues=(Cue(Fraction("0.8"), Fraction("1.4"), text),))
    prior = _frame(result, "0.96")
    during = _frame(result, "1.2")
    after = _frame(result, "1.85")
    top_before = _pixel(prior, 25, 100)
    top_during = _pixel(during, 25, 100)
    assert _gray(top_before) and _gray(top_during)
    assert _gray(_pixel(during, 25, 900))
    assert abs(_pixel(during, 25, 900)[0] - _pixel(prior, 25, 900)[0]) > 12
    assert _red(_pixel(during, 360, 300))
    assert _gray(_pixel(after, 360, 300))

    samples = _sound(result)
    if mode == "banner":
        assert probe(result).duration == 3
        assert top_during[0] - top_before[0] > 10
        assert _tone(samples[55200:57600], 660) > 500
        assert import_file(result.with_suffix(".srt")) == (Cue(Fraction("0.8"), Fraction("1.4"), text),)
    else:
        assert probe(result).duration == Fraction("3.7")
        assert abs(top_before[0] - top_during[0]) <= 4
        assert _pixel(after, 25, 100)[0] > top_before[0] + 8
        assert _rms(samples[54000:72000]) < 15
        assert _tone(samples[86400:88800], 660) > 500
        assert _bright_area(result, "1.2", 720, 1280) == 0
        assert _bright_area(result, "1.85", 720, 1280) > 100
        assert import_file(result.with_suffix(".srt")) == (
            Cue(Fraction("0.8"), Fraction(1), text),
            Cue(Fraction("1.7"), Fraction("2.1"), text),
        )


def test_chroma_fits_vertical_material_into_wide_rectangle(assets, chroma_video, tmp_path):
    ad = Advertisement(chroma_video, 1, Fraction(1), Fraction("0.5"), mode="banner",
                       rect=(180, 300, 720, 360), chroma_key=ChromaKey(enabled=True))
    result = _render(assets, tmp_path, ad)
    frame = _frame(result, "1.2")
    red = [(x, y) for y in range(195, 441) for x in range(115, 605) if _red(_pixel(frame, x, y))]
    assert red
    x0, y0 = min(x for x, _ in red), min(y for _, y in red)
    x1, y1 = max(x for x, _ in red), max(y for _, y in red)
    assert (x0, x1) == pytest.approx((342, 377), abs=3)
    assert (y0, y1) == pytest.approx((237, 284), abs=3)
    assert _gray(_pixel(frame, 150, 280))  # Прозрачные поля вокруг вписанного материала.


def test_key_preserves_source_alpha_and_multiplies_opacity(assets, tmp_path):
    image = tmp_path / "Альфа.png"
    ffmpeg("-f", "lavfi", "-i", "nullsrc=s=180x320:r=30,format=rgba,"
           "geq=r='if(lt(X,W/2),255,0)':g='if(lt(X,W/2),0,255)':b=0:a='if(lt(Y,H/2),0,255)'",
           "-frames:v", "1", "-threads", "1", str(image))
    result = _render(assets, tmp_path, Advertisement(
        image, 1, Fraction(1), Fraction("0.5"), mode="banner", rect=(0, 0, 1080, 1920),
        opacity=Fraction("0.5"), chroma_key=ChromaKey(enabled=True),
    ))
    frame = _frame(result, "1.2")
    assert _gray(_pixel(frame, 120, 400))  # Прозрачный красный участок исходного PNG.
    assert _gray(_pixel(frame, 560, 850))  # Непрозрачный зелёный участок удалён.
    red, green, blue = _pixel(frame, 120, 850)
    assert 85 < red - green < 155 and abs(green - blue) < 8


def test_chromakey_settings_round_trip_and_default_for_legacy_json(tmp_path):
    project_path = tmp_path / "Проект.json"
    ad = Advertisement(tmp_path / "file.mp4", "all", Fraction(1),
                       chroma_key=ChromaKey(True, "#00af10", 32, 24, False))
    save_project(project_path, Project(ads=[ad]))
    loaded = load_project(project_path)
    assert loaded.ads == [ad]
    assert loaded.ads[0].part == "all"
    parts = [Part(1, Fraction(0), Fraction(3)), Part(2, Fraction(3), Fraction(6))]
    plans = plan_advertisements(parts, 30, AdvertisementProject(tuple(loaded.ads)))
    assert all(plan.placements[0].ad.chroma_key == ad.chroma_key for plan in plans.values())
    data = json.loads(project_path.read_text(encoding="utf-8"))
    data["ads"][0].pop("chroma_key")
    project_path.write_text(json.dumps(data), encoding="utf-8")
    assert load_project(project_path).ads[0].chroma_key == ChromaKey()


@pytest.mark.parametrize("settings", [{"color": "white"}, {"softness": -1},
                                       {"tolerance": 0}, {"despill": "yes"}])
def test_invalid_chromakey_config(settings):
    with pytest.raises(StudioError):
        ChromaKey(**settings)


def test_same_chroma_filter_with_nvenc_if_available(assets, chroma_video, tmp_path):
    if not nvidia_encoder_available():
        pytest.skip("Отсутствует доступное устройство кодирования NVIDIA NVENC.")
    ad = Advertisement(chroma_video, "all", Fraction(1), Fraction("0.5"),
                       mode="fullscreen", chroma_key=ChromaKey(enabled=True))
    result = _render(assets, tmp_path, ad, encoder="h264_nvenc")
    frame = _frame(result, "1.2")
    assert _gray(_pixel(frame, 25, 900))
    assert _red(_pixel(frame, 360, 300))


def test_soft_edges_and_despill_change_real_pixels(assets, tmp_path):
    image = tmp_path / "Контрольные цвета.png"
    ffmpeg("-f", "lavfi", "-i", "color=c=0x00FF00:s=180x320,"
           "drawbox=x=30:y=30:w=50:h=50:c=0x50A028:t=fill,"
           "drawbox=x=100:y=30:w=50:h=50:c=0x6ECD82:t=fill",
           "-frames:v", "1", "-threads", "1", str(image))
    frames = []
    for name, softness, despill in (("hard", 0, False), ("soft", 20, False), ("despill", 20, True)):
        result = _render(assets, tmp_path / name, Advertisement(
            image, 1, Fraction(1), Fraction("0.5"), mode="banner", rect=(0, 0, 1080, 1920),
            chroma_key=ChromaKey(True, softness=softness, despill=despill),
        ))
        frames.append(_frame(result, "1.2"))
    hard_edge, soft_edge = (_pixel(frame, 220, 220) for frame in frames[:2])
    assert hard_edge[1] - hard_edge[0] > 45
    assert 8 < soft_edge[1] - soft_edge[0] < hard_edge[1] - hard_edge[0] - 25
    with_spill, without_spill = (_pixel(frame, 500, 220) for frame in frames[1:])
    assert with_spill[1] - without_spill[1] > 45
    assert abs(with_spill[0] - without_spill[0]) < 8
