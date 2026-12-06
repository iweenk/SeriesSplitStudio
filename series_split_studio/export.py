import os
import re
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .advertisement_filters import advertisement_graph
from .advertisements import AdvertisementPlan, frame_index
from .errors import StudioError
from .layout import Crop, fill_crop
from .media import Media, select_audio
from .split import Part
from .story_filters import seconds as _seconds, source_input, stitch_story
from .subtitle_style import SubtitleStyle, render_ass
from .subtitles import Cue, srt_text
from .tools import run_tool


@dataclass(frozen=True)
class ExportOptions:
    width: int = 1080
    height: int = 1920
    fps: int = 30
    audio_index: int | None = None
    top_crop: Crop = Crop()
    bottom_crop: Crop = Crop()
    top_percent: int = 50
    gameplay_loop: bool = True
    gameplay_offset: Fraction = Fraction(0)
    gameplay_volume: int = 0
    quality: str = "standard"
    encoder: str = "libx264"

    @property
    def top_height(self) -> int:
        return 2 * round(Fraction(self.height * self.top_percent, 200))

    def frame_count(self, source_duration: Fraction) -> int:
        return max(1, frame_index(source_duration, self.fps))

    def __post_init__(self) -> None:
        if (self.width, self.height) not in {(360, 640), (720, 1280), (1080, 1920)}:
            raise StudioError("Недопустимое разрешение видео.")
        if self.fps not in {24, 25, 30, 60}:
            raise StudioError("Выберите частоту кадров 24, 25, 30 или 60.")

        if not 25 <= self.top_percent <= 75 or not 0 <= self.gameplay_volume <= 100 or self.gameplay_offset < 0:
            raise StudioError("Недопустимая компоновка, начальная позиция или громкость.")
        if self.quality not in {"low", "standard", "high"} or self.encoder not in {"libx264", "h264_nvenc"}:
            raise StudioError("Недопустимое качество или кодировщик.")


def nvidia_encoder_available() -> bool:
    try:
        run_tool("ffmpeg", ["-v", "error", "-f", "lavfi", "-i", "color=s=128x128",
                            "-frames:v", "1", "-c:v", "h264_nvenc", "-f", "null", "-"])
    except StudioError:
        return False
    return True


def _encoding(options: ExportOptions) -> list[str]:
    rate = {"low": "27", "standard": "20", "high": "16"}[options.quality]
    if options.encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", rate, "-b:v", "0"]
    preset = "ultrafast" if options.height == 640 else "fast"
    return ["-c:v", "libx264", "-threads", "2", "-preset", preset, "-crf", rate]


def output_paths(folder: Path, base: str, parts: list[Part]) -> list[Path]:
    base = base.strip()
    if not base or base.endswith(".") or re.search(r'[<>:"/\\|?*\x00-\x1f]', base):
        raise StudioError("Укажите допустимое имя для выходных файлов.")
    paths = [folder / f"{base}_Part_{part.number:03d}.mp4" for part in parts]
    for path in paths:
        if os.path.lexists(path):
            raise StudioError(f"Файл уже существует: {path}")
    return paths


def _publish(source: Path, target: Path) -> None:
    if os.name == "nt":
        source.rename(target)  # Windows не заменяет существующий файл при rename.
    else:
        os.link(source, target)


def export_part(main: Media, lower: Media, part: Part, target: Path,
                options: ExportOptions = ExportOptions(), *, cues: tuple[Cue, ...] = (),
                style: SubtitleStyle = SubtitleStyle(), ad_plan: AdvertisementPlan | None = None,
                window: tuple[Fraction, Fraction] | None = None) -> None:
    if part.duration <= 0 or part.start < 0:
        raise StudioError("Недопустимые границы части.")
    audio = select_audio(main, options.audio_index)

    frames = options.frame_count(part.duration)
    duration = Fraction(frames, options.fps)
    fps = options.fps
    top_crop = fill_crop(options.width, options.top_height, crop=options.top_crop)
    bottom_crop = fill_crop(options.width, options.height - options.top_height, crop=options.bottom_crop)
    captions = ",ass=filename=captions.ass" if cues else ""
    story_time = _seconds(part.duration)
    top = (f"[0:{main.video_index}]trim=end={story_time},setpts=PTS-STARTPTS,"
           f"fps={fps}:eof_action=pass,tpad=stop_mode=clone:stop={frames}")
    story_input = source_input(main, part.start)
    story_inputs = []
    story_filters = []
    story_audio = f"[0:{audio}]" if audio is not None else None
    if part.source_spans:
        sources, story_filters, top, story_audio = stitch_story(main, audio, part, fps, frames)
        story_input, *story_inputs = sources
        top += "null"
    bottom = f"[1:{lower.video_index}]setpts=PTS-STARTPTS,fps={fps}:eof_action=pass"
    if ad_plan is not None and (ad_plan.part != part or ad_plan.fps != fps):
        raise StudioError("План рекламы рассчитан для другой части или частоты кадров.")
    inputs = []
    gameplay_audio = select_audio(lower, None) if options.gameplay_volume else None
    if not options.gameplay_loop:
        total = ad_plan.frames if ad_plan else frames
        bottom += f",tpad=stop_mode=clone:stop={total}"
    if (ad_plan is not None and ad_plan.placements) or gameplay_audio is not None:
        plan = ad_plan or AdvertisementPlan(part, fps, frames, frames, ())
        inputs, filters, has_audio = advertisement_graph(
            plan, options.width, options.height, top, bottom, captions, story_audio, story_time,
            top_crop, bottom_crop, gameplay_audio, options.gameplay_volume,
            first_ad_input=2 + len(story_inputs),
        )
    else:
        filters = [
            f"{top},trim=end_frame={frames},{top_crop}{captions}[top]",
            f"{bottom},trim=end_frame={frames},{bottom_crop}[bottom]",
            "[top][bottom]vstack=shortest=1[video]",
        ]
        has_audio = story_audio is not None
        if has_audio:
            filters.append(
                f"{story_audio}aresample=48000:async=1:first_pts=0,"
                f"atrim=end={story_time},apad,atrim=end={_seconds(duration)}[audio]"
            )
    mapping = ["-map", "[video]"]
    if has_audio:
        mapping.extend(["-map", "[audio]", "-c:a", "aac", "-b:a", "192k"])
    lower_input = ["-protocol_whitelist", "file", "-threads", "2", "-sn"]
    if gameplay_audio is None:
        lower_input.append("-an")
    if options.gameplay_loop:
        lower_input.extend(["-stream_loop", "-1"])
    if options.gameplay_offset:
        lower_input.extend(["-ss", _seconds(options.gameplay_offset)])
    # Ограничиваем оба выходных потока по плану даже с бесконечным входом геймплея.
    output_duration = Fraction(ad_plan.frames, fps) if ad_plan else duration
    clipping = ["-t", _seconds(output_duration)]
    if window is not None:
        position, length = window
        if position < 0 or length <= 0:
            raise StudioError("Недопустимый интервал предпросмотра.")
        clipping = ["-ss", _seconds(position), "-t", _seconds(length)]
    if os.path.lexists(target):
        raise StudioError(f"Файл уже существует: {target}")

    try:
        target = target.absolute()
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".sss-", dir=target.parent) as work:
            folder = Path(work)
            temporary = folder / "video.partial"
            if cues:
                captions = render_ass(cues, options.width, options.top_height, style, fps)
                (folder / "captions.ass").write_text(captions, encoding="utf-8")
            filters = story_filters + filters
            if inputs or story_inputs:
                (folder / "filters.txt").write_text(";".join(filters), encoding="utf-8")
                graph = ["-/filter_complex", "filters.txt"]
            else:
                graph = ["-filter_complex", ";".join(filters)]
            run_tool("ffmpeg", [
                "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror", "-abort_on", "empty_output_stream", "-y",
                "-filter_complex_threads", "2",
                *story_input, *lower_input, "-i", str(lower.path),
                *(arg for item in story_inputs for arg in item), *inputs, *graph, *mapping,
                *clipping, *_encoding(options),
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-f", "mp4", str(temporary),
            ], cwd=folder, report_progress=True)
            if temporary.stat().st_size == 0:
                raise StudioError("FFmpeg не создал видео.")
            _publish(temporary, target)
    except FileExistsError as error:
        raise StudioError(f"Файл уже существует: {target}") from error
    except OSError as error:
        raise StudioError(f"Не удалось сохранить файл {target}: {error}") from error


def export_srt(cues: tuple[Cue, ...], target: Path) -> None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".sss-", dir=target.parent) as work:
            temporary = Path(work) / "captions.srt"
            temporary.write_text(srt_text(cues), encoding="utf-8")
            _publish(temporary, target)
    except FileExistsError as error:
        raise StudioError(f"Файл уже существует: {target}") from error
    except OSError as error:
        raise StudioError(f"Не удалось сохранить субтитры {target}: {error}") from error
