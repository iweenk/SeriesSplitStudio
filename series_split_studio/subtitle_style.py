import logging
import re
import textwrap
from dataclasses import dataclass, replace
from fractions import Fraction
from math import ceil

from .errors import StudioError
from .subtitles import Cue, TimelineSpan, format_time, remap_cues, single_cue_at_a_time

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SubtitleStyle:
    """Размеры заданы для верхней области 1080 × 960 и масштабируются при экспорте."""

    font: str = "Arial"
    size: int = 58
    color: str = "#FFFFFF"
    bold: bool = True
    outline_color: str = "#000000"
    outline: int = 4
    shadow: int = 0
    background: str = "#000000"
    background_opacity: float = 0
    horizontal: str = "center"
    margin_bottom: int = 64
    margin_side: int = 64
    line_length: int = 30

    def __post_init__(self) -> None:
        if not self.font.strip() or any(char in self.font for char in ",\r\n"):
            raise StudioError("Название шрифта должно быть непустым и без запятых.")
        if not (16 <= self.size <= 120 and 0 <= self.outline <= 16 and 0 <= self.shadow <= 16):
            raise StudioError("Недопустимый размер текста, тени или обводки.")
        if not (0 <= self.background_opacity <= 1 and 16 <= self.margin_side <= 240
                and 16 <= self.margin_bottom <= 640 and 6 <= self.line_length <= 60):
            raise StudioError("Недопустимые параметры подложки, отступов или длины строки.")
        if self.horizontal not in {"left", "center", "right"}:
            raise StudioError("Укажите горизонтальное выравнивание left, center или right.")
        for color in (self.color, self.outline_color, self.background):
            if not re.fullmatch(r"#[a-fA-F0-9]{6}", color):
                raise StudioError("Укажите цвет в формате #RRGGBB.")


def _ass_color(rgb: str, opacity: float = 1) -> str:
    return f"&H{round((1 - opacity) * 255):02X}{rgb[5:7]}{rgb[3:5]}{rgb[1:3]}"


def _escape(text: str) -> str:
    # Не даём тексту образовать ASS-теги, рисунок или управляющие переносы.
    return text.replace("\\", "\\⁠").replace("{", "\\{").replace("}", "\\}")


def _frame_time(value: Fraction, fps: int) -> str:
    frame = ceil(value * fps)
    centiseconds = frame * 100 // fps
    return format_time(Fraction(centiseconds, 100), 2, ".")


def paginate_cues(cues: tuple[Cue, ...], width: int, style: SubtitleStyle) -> tuple[Cue, ...]:
    size = round(style.size * width / 1080)
    outline = round(style.outline * width / 1080)
    side = round(style.margin_side * width / 1080)
    # Запас на широкие символы и обводку. ASS clip дополнительно ограничивает область.
    line_length = max(4, min(style.line_length, int((width - 2 * (side + outline)) / (size * 0.96))))
    result = []
    for cue in single_cue_at_a_time(cues):
        paragraphs = [line for line in cue.text.splitlines() if line.strip()]
        wrapped = [segment for paragraph in paragraphs
                   for segment in textwrap.wrap(paragraph, width=line_length, break_on_hyphens=False)]
        pages = [wrapped[index:index + 2] for index in range(0, len(wrapped), 2)]
        if not pages:
            continue
        step = (cue.end - cue.start) / len(pages)
        for index, page in enumerate(pages):
            start = cue.start + index * step
            end = start + step
            piece, = remap_cues((cue,), TimelineSpan(start, end, start))
            result.append(replace(piece, text="\n".join(page)))
    return tuple(result)


def render_ass(cues: tuple[Cue, ...], width: int, height: int, style: SubtitleStyle, fps: int) -> str:
    size = round(style.size * width / 1080)
    outline = round(style.outline * width / 1080)
    side = round(style.margin_side * width / 1080)
    bottom = round(style.margin_bottom * height / 960)
    shadow = round(style.shadow * width / 1080)
    alignment = {"left": 1, "center": 2, "right": 3}[style.horizontal]
    bold = -1 if style.bold else 0
    border_style = 4 if style.background_opacity else 1
    foreground = _ass_color(style.color)
    stroke = _ass_color(style.outline_color)
    background = _ass_color(style.background, style.background_opacity)
    header = (
        f"[Script Info]\nScriptType: v4.00+\nWrapStyle: 2\nScaledBorderAndShadow: yes\n"
        f"PlayResX: {width}\nPlayResY: {height}\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Dialogue,{style.font},{size},{foreground},{foreground},{stroke},{background},"
        f"{bold},0,0,0,100,100,0,0,{border_style},{outline},{shadow},{alignment},{side},{side},{bottom},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = []
    clip = rf"{{\clip({side},0,{width - side},{height})}}"
    for number, cue in enumerate(paginate_cues(cues, width, style), 1):
        start = _frame_time(cue.start, fps)
        end = _frame_time(cue.end, fps)
        if start != end:
            text = r"\N".join(_escape(line) for line in cue.text.splitlines())
            lines.append(f"Dialogue: 0,{start},{end},Dialogue,,0,0,0,,{clip}{text}\n")
            LOGGER.info("Субтитры [ASS] #%d %s → %s", number, start, end)
        else:
            LOGGER.info("Субтитры [ASS] #%d %.3f–%.3f с не занимает ни одного кадра", number,
                        float(cue.start), float(cue.end))
    return header + "".join(lines)
