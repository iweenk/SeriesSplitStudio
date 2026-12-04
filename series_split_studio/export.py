import os
import re
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .advertisement_filters import advertisement_graph
from .advertisements import AdvertisementPlan, frame_index
from .errors import StudioError
from .layout import fill_crop
from .media import Media, select_audio
from .split import Part
from .subtitle_style import SubtitleStyle, render_ass
from .subtitles import Cue, srt_text
from .tools import run_tool


@dataclass(frozen=True)
class ExportOptions:
    width: int = 1080
    height: int = 1920
    fps: int = 30
    audio_index: int | None = None

    def frame_count(self, source_duration: Fraction) -> int:
        return max(1, frame_index(source_duration, self.fps))

    def __post_init__(self) -> None:
        if (self.width, self.height) not in {(720, 1280), (1080, 1920)}:
            raise StudioError("Выберите разрешение 720 × 1280 или 1080 × 1920.")
        if self.fps not in {24, 25, 30, 60}:
            raise StudioError("Выберите частоту кадров 24, 25, 30 или 60.")


def _seconds(value: Fraction) -> str:
    # Не округляем точку входа вперёд за PTS нужного кадра.
    microseconds = value * 1_000_000 // 1
    seconds, remainder = divmod(microseconds, 1_000_000)
    return f"{seconds}.{remainder:06d}"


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
                style: SubtitleStyle = SubtitleStyle(), ad_plan: AdvertisementPlan | None = None) -> None:
    if part.duration <= 0 or part.start < 0:
        raise StudioError("Недопустимые границы части.")
    audio = select_audio(main, options.audio_index)

    frames = options.frame_count(part.duration)
    duration = Fraction(frames, options.fps)
    fps = options.fps
    crop = fill_crop(options.width, options.height // 2)
    captions = ",ass=filename=captions.ass" if cues else ""
    story_time = _seconds(part.duration)
    top = (f"[0:{main.video_index}]trim=end={story_time},setpts=PTS-STARTPTS,"
           f"fps={fps}:eof_action=pass,tpad=stop_mode=clone:stop={frames}")
    bottom = f"[1:{lower.video_index}]setpts=PTS-STARTPTS,fps={fps}:eof_action=pass"
    if ad_plan is not None and (ad_plan.part != part or ad_plan.fps != fps):
        raise StudioError("План рекламы рассчитан для другой части или частоты кадров.")
    inputs = []
    if ad_plan is not None and ad_plan.placements:
        inputs, filters, has_audio = advertisement_graph(
            ad_plan, options.width, options.height, top, bottom, captions, audio, story_time,
        )
    else:
        filters = [
            f"{top},trim=end_frame={frames},{crop}{captions}[top]",
            f"{bottom},trim=end_frame={frames},{crop}[bottom]",
            "[top][bottom]vstack=shortest=1[video]",
        ]
        has_audio = audio is not None
        if has_audio:
            filters.append(
                f"[0:{audio}]aresample=48000:async=1:first_pts=0,"
                f"atrim=end={story_time},apad,atrim=end={_seconds(duration)}[audio]"
            )
    mapping = ["-map", "[video]"]
    if has_audio:
        mapping.extend(["-map", "[audio]", "-c:a", "aac", "-b:a", "192k"])
    if os.path.lexists(target):
        raise StudioError(f"Файл уже существует: {target}")

    try:
        target = target.absolute()
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".sss-", dir=target.parent) as work:
            folder = Path(work)
            temporary = folder / "video.partial"
            if cues:
                captions = render_ass(cues, options.width, options.height // 2, style, fps)
                (folder / "captions.ass").write_text(captions, encoding="utf-8")
            if inputs:
                (folder / "filters.txt").write_text(";".join(filters), encoding="utf-8")
                graph = ["-/filter_complex", "filters.txt"]
            else:
                graph = ["-filter_complex", ";".join(filters)]
            run_tool("ffmpeg", [
                "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror", "-abort_on", "empty_output_stream", "-y",
                "-filter_complex_threads", "2",
                "-protocol_whitelist", "file", "-threads", "2", "-ss", _seconds(part.start), "-i", str(main.path),
                "-protocol_whitelist", "file", "-threads", "2", "-stream_loop", "-1", "-an", "-sn",
                "-i", str(lower.path), *inputs, *graph, *mapping,
                "-c:v", "libx264", "-threads", "2", "-preset", "fast", "-crf", "20",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-f", "mp4", str(temporary),
            ], cwd=folder)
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
