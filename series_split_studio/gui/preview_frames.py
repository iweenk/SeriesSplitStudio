from fractions import Fraction
from pathlib import Path

from ..export import export_part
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
