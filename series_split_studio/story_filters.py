"""Граф FFmpeg для чтения сохранённых участков без промежуточного видео."""
from fractions import Fraction

from .advertisements import frame_index
from .errors import StudioError
from .media import Media
from .split import Part


def seconds(value: Fraction) -> str:
    microseconds = value * 1_000_000 // 1
    whole, remainder = divmod(microseconds, 1_000_000)
    return f"{whole}.{remainder:06d}"


def source_input(media: Media, start: Fraction) -> list[str]:
    return ["-protocol_whitelist", "file", "-threads", "2", "-ss", seconds(start), "-i", str(media.path)]


def stitch_story(media: Media, audio: int | None, part: Part, fps: int, frames: int, *, reserve_lower=True):
    if (sum(end - start for start, end in part.source_spans) != part.duration
            or any(start < 0 or start >= end for start, end in part.source_spans)
            or any(left[1] > right[0] for left, right in zip(part.source_spans, part.source_spans[1:]))):
        raise StudioError("Недопустимый список исходных участков части.")
    inputs = []
    filters = []
    video_labels = []
    audio_labels = []
    elapsed = Fraction(0)
    previous_frames = previous_samples = 0
    for i, (start, end) in enumerate(part.source_spans):
        index = i + int(i > 0 and reserve_lower)  # Вход 1 зарезервирован для геймплея.
        inputs.append(source_input(media, start))
        length = end - start
        elapsed += length
        boundary = frames if i == len(part.source_spans) - 1 else frame_index(elapsed, fps)
        count = boundary - previous_frames
        previous_frames = boundary
        if count:
            label = f"[storyv{i}]"
            filters.append(f"[{index}:{media.video_index}]trim=end={seconds(length)},setpts=PTS-STARTPTS,"
                           f"fps={fps}:eof_action=pass,tpad=stop_mode=clone:stop={count},"
                           f"trim=end_frame={count}{label}")
            video_labels.append(label)
        sample_boundary = frame_index(elapsed, 48000)
        if audio is not None and sample_boundary > previous_samples:
            label = f"[storya{i}]"
            filters.append(f"[{index}:{audio}]aresample=48000:async=1:first_pts=0,"
                           f"atrim=end={seconds(length)},apad,atrim=end_sample={sample_boundary - previous_samples},"
                           f"asetpts=PTS-STARTPTS{label}")
            audio_labels.append(label)
        previous_samples = sample_boundary
    filters.append(f"{''.join(video_labels)}concat=n={len(video_labels)}:v=1:a=0,settb=1/{fps},setpts=N[joinedv]")
    if audio_labels:
        filters.append(f"{''.join(audio_labels)}concat=n={len(audio_labels)}:v=0:a=1,"
                       "asetpts=N/SR/TB[joineda]")
    return inputs, filters, "[joinedv]", "[joineda]" if audio_labels else None
