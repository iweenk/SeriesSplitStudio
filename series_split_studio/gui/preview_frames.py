from fractions import Fraction
from pathlib import Path

from ..advertisements import frame_index
from ..export import export_part
from ..media import select_audio
from ..split import Part
from ..story_filters import seconds, stitch_story
from ..tools import run_tool


def read_frame(video: Path, image: Path, position: float = 0, stream: str = "0:v:0") -> Path:
    seek = ["-ss", f"{position:.3f}"] if position else []
    run_tool("ffmpeg", ["-v", "error", *seek, "-protocol_whitelist", "file", "-i", str(video),
                        "-map", stream, "-frames:v", "1", "-threads", "1",
                        "-f", "image2", "-update", "1", str(image)])
    return image


def render_frame(main, lower, plan, options, style, cues, frame: int, video: Path) -> Path:
    export_part(main, lower, plan.part, video, options, cues=cues, style=style, ad_plan=plan,
                window=(Fraction(frame, plan.fps), Fraction(1, plan.fps)))
    return read_frame(video, video.with_suffix(".png"))

def render_clean(main, audio_index, timeline, start, end, fps, file):
    part = Part(1, start, end, timeline.source_ranges(start, end))
    frames = max(1, frame_index(part.duration, fps))
    audio = select_audio(main, audio_index)
    inputs, graph, video_label, audio_label = stitch_story(main, audio, part, fps, frames, reserve_lower=False)
    graph.append(f"{video_label}scale=w='max(2,trunc(min(iw,960)/2)*2)':h=-2:force_divisible_by=2,format=yuv420p[preview]")
    mapping = ["-map", "[preview]"]
    if audio_label:
        graph.append(f"{audio_label}apad,atrim=end={seconds(Fraction(frames, fps))}[sound]")
        mapping.extend(["-map", "[sound]", "-c:a", "aac"])
    run_tool("ffmpeg", ["-v", "error", "-filter_complex_threads", "2",
                        *(arg for item in inputs for arg in item), "-filter_complex", ";".join(graph),
                        *mapping, "-c:v", "libx264", "-r", str(fps), "-threads", "2", "-preset", "ultrafast", str(file)])
    return file
