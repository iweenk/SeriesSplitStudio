import os
import re
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .errors import StudioError
from .layout import fill_crop
from .media import Media
from .split import Part
from .tools import run_tool


@dataclass(frozen=True)
class ExportOptions:
    width: int = 1080
    height: int = 1920
    fps: int = 30
    audio_index: int | None = None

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
                options: ExportOptions = ExportOptions()) -> None:
    if part.duration <= 0 or part.start < 0:
        raise StudioError("Недопустимые границы части.")
    audio = options.audio_index
    if audio is None and main.audio:
        audio = main.audio[0].index
    if audio is not None and audio not in {track.index for track in main.audio}:
        raise StudioError(f"В основном видео нет аудиодорожки с индексом {audio}.")

    frames = max(1, int(part.duration * options.fps + Fraction(1, 2)))
    duration = Fraction(frames, options.fps)
    fps = options.fps
    crop = fill_crop(options.width, options.height // 2)
    filters = [
        f"[0:{main.video_index}]trim=end={_seconds(part.duration)},setpts=PTS-STARTPTS,"
        f"fps={fps}:eof_action=pass,tpad=stop_mode=clone:stop={frames},trim=end_frame={frames},{crop}[top]",
        f"[1:{lower.video_index}]setpts=PTS-STARTPTS,fps={fps}:eof_action=pass,trim=end_frame={frames},{crop}[bottom]",
        "[top][bottom]vstack=shortest=1[video]",
    ]
    mapping = ["-map", "[video]"]
    if audio is not None:
        # Добавляем тишину при задержке аудио и на конце короткой дорожки.
        filters.append(
            f"[0:{audio}]aresample=48000:async=1:first_pts=0,"
            f"atrim=end={_seconds(part.duration)},apad,atrim=end={_seconds(duration)}[audio]"
        )
        mapping.extend(["-map", "[audio]", "-c:a", "aac", "-b:a", "192k"])
    if os.path.lexists(target):
        raise StudioError(f"Файл уже существует: {target}")

    temporary = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(prefix=".sss-", suffix=".partial", dir=target.parent)
        temporary = Path(name)
        os.close(handle)
        run_tool("ffmpeg", [
            "-hide_banner", "-loglevel", "error", "-nostdin", "-xerror", "-abort_on", "empty_output_stream", "-y",
            "-filter_complex_threads", "2",
            "-protocol_whitelist", "file", "-threads", "2", "-ss", _seconds(part.start), "-i", str(main.path),
            "-protocol_whitelist", "file", "-threads", "2", "-stream_loop", "-1", "-an", "-sn",
            "-i", str(lower.path),
            "-filter_complex", ";".join(filters), *mapping,
            "-c:v", "libx264", "-threads", "2", "-preset", "fast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-f", "mp4", str(temporary),
        ])
        if temporary.stat().st_size == 0:
            raise StudioError("FFmpeg не создал видео.")
        _publish(temporary, target)
    except FileExistsError as error:
        raise StudioError(f"Файл уже существует: {target}") from error
    except OSError as error:
        raise StudioError(f"Не удалось сохранить файл {target}: {error}") from error
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
