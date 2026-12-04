import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .errors import StudioError
from .tools import run_tool


def _fraction(value: str | None) -> Fraction | None:
    try:
        return Fraction(value) if value and value != "N/A" else None
    except (ValueError, ZeroDivisionError):
        return None


@dataclass(frozen=True)
class Track:
    index: int
    codec: str
    language: str
    title: str


@dataclass(frozen=True)
class Media:
    path: Path
    duration: Fraction
    start: Fraction
    video_index: int
    width: int
    height: int
    display_aspect: Fraction
    fps: Fraction | None
    codec: str
    audio: tuple[Track, ...]
    subtitles: tuple[Track, ...]


def probe(path: Path) -> Media:
    file = path.expanduser().resolve()
    if not file.is_file():
        raise StudioError(f"Файл недоступен: {file}")
    raw = json.loads(run_tool("ffprobe", [
        "-v", "error", "-protocol_whitelist", "file", "-show_format", "-show_streams", "-of", "json", str(file),
    ]))
    streams = raw.get("streams", [])
    video = next((stream for stream in streams
                  if stream.get("codec_type") == "video"
                  and not stream.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise StudioError(f"В файле нет видеодорожки: {file.name}")
    width, height = video.get("width", 0), video.get("height", 0)
    if not width or not height:
        raise StudioError(f"Не удалось определить размер кадра: {file.name}")
    sar = _fraction(video.get("sample_aspect_ratio", "").replace(":", "/"))
    aspect = Fraction(width, height) * (sar or 1)
    rotation = next((item["rotation"] for item in video.get("side_data_list", [])
                     if "rotation" in item), 0)
    if rotation % 180 == 90:
        aspect = 1 / aspect
    container = raw.get("format", {})
    start = _fraction(container.get("start_time")) or Fraction()
    duration = _fraction(container.get("duration"))
    if duration is None or duration <= 0:
        time_base = _fraction(video.get("time_base"))
        ticks = video.get("duration_ts")
        duration = ticks * time_base if ticks is not None and time_base else None
    if duration is None or duration <= 0:
        raise StudioError(f"Не удалось определить продолжительность: {file.name}")

    def tracks(kind: str) -> tuple[Track, ...]:
        return tuple(
            Track(stream["index"], stream.get("codec_name", ""),
                  stream.get("tags", {}).get("language", ""),
                  stream.get("tags", {}).get("title", ""))
            for stream in streams if stream.get("codec_type") == kind
        )

    return Media(file, duration, start, video["index"], width, height, aspect,
                 _fraction(video.get("avg_frame_rate")) or _fraction(video.get("r_frame_rate")),
                 video.get("codec_name", ""), tracks("audio"), tracks("subtitle"))


@dataclass(frozen=True)
class FrameTimes:
    starts: tuple[Fraction, ...]
    end: Fraction


def frame_times(media: Media) -> FrameTimes:
    """Читает индекс временных меток. Пиксели кадров остаются в FFprobe."""
    stream = json.loads(run_tool("ffprobe", [
        "-v", "error", "-protocol_whitelist", "file", "-select_streams", str(media.video_index),
        "-show_streams", "-show_entries", "stream=time_base", "-of", "json", str(media.path),
    ]))["streams"][0]
    time_base = Fraction(stream["time_base"])
    raw = run_tool("ffprobe", [
        "-v", "error", "-protocol_whitelist", "file", "-select_streams", str(media.video_index), "-show_frames",
        "-show_entries", "frame=best_effort_timestamp,duration,pkt_duration",
        "-of", "compact=p=0:nk=0", str(media.path),
    ])
    starts: list[Fraction] = []
    last_duration = None
    for line in raw.splitlines():
        # У первого кадра также могут присутствовать метаданные SEI.
        fields = dict(field.split("=", 1) for field in line.split("|") if "=" in field)
        pts = _fraction(fields.get("best_effort_timestamp"))
        if pts is None:
            continue
        timestamp = pts * time_base - media.start
        if not starts or timestamp > starts[-1]:
            starts.append(timestamp)
            last_duration = _fraction(fields.get("duration")) or _fraction(fields.get("pkt_duration"))
    if not starts:
        raise StudioError(f"Не найдены временные метки кадров: {media.path.name}")
    if last_duration and last_duration > 0:
        end = starts[-1] + last_duration * time_base
    elif len(starts) > 1:
        end = starts[-1] + (starts[-1] - starts[-2])
    else:
        end = starts[-1] + 1 / (media.fps or Fraction(30))
    return FrameTimes(tuple(starts), end)


def select_audio(media: Media, index: int | None) -> int | None:
    if index is None:
        return media.audio[0].index if media.audio else None
    if index not in {track.index for track in media.audio}:
        raise StudioError(f"В основном видео нет аудиодорожки с индексом {index}.")
    return index
