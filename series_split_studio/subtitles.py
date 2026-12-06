"""Текст и рациональные временные метки на исходной шкале контейнера."""
import html
import logging
import re
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path

from .errors import StudioError
from .media import Media
from .tools import run_tool

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Word:
    start: Fraction
    end: Fraction
    text: str


@dataclass(frozen=True)
class Cue:
    start: Fraction
    end: Fraction
    text: str
    words: tuple[Word, ...] = ()


@dataclass(frozen=True)
class TimelineSpan:
    """Интервал исходника, перенесённый на выходную шкалу без изменения скорости."""

    start: Fraction
    end: Fraction
    output_start: Fraction = Fraction(0)


def log_cues(stage: str, cues: tuple[Cue, ...], *, words=False) -> None:
    """В журнал попадают только тайм-коды и числа, без текста реплик."""
    if not LOGGER.isEnabledFor(logging.INFO):
        return
    LOGGER.info("Субтитры [%s] реплик=%d", stage, len(cues))
    for number, cue in enumerate(cues, 1):
        LOGGER.info("Субтитры [%s] #%d %.3f–%.3f с слов=%d", stage, number,
                    float(cue.start), float(cue.end), len(cue.words))
        if words and cue.words:
            LOGGER.info("Субтитры [%s] #%d метки слов: %s", stage, number,
                        " ".join(f"{float(word.start):.3f}–{float(word.end):.3f}" for word in cue.words))


def remap_cues(cues: tuple[Cue, ...], *spans: TimelineSpan) -> tuple[Cue, ...]:
    mapped = []
    for span in spans:
        shift = span.output_start - span.start
        for cue in cues:
            start, end = max(cue.start, span.start), min(cue.end, span.end)
            if start >= end:
                continue
            words = tuple(
                Word(max(word.start, start) + shift, min(word.end, end) + shift, word.text)
                for word in cue.words if max(word.start, start) < min(word.end, end)
            )
            mapped.append(Cue(start + shift, end + shift, cue.text, words))
    return tuple(sorted(mapped, key=lambda cue: cue.start))


_TIMESTAMP = r"(\d{2,}:\d{2}:\d{2}[,.]\d{3})"
_TIMELINE = re.compile(rf"^{_TIMESTAMP}\s*-->\s*{_TIMESTAMP}(?:\s.*)?$")
_SRT_TAGS = re.compile(r"</?(?:b|i|u|s|font)(?:\s[^>]*)?>", re.IGNORECASE)


def _parse_time(value: str) -> Fraction:
    hours, minutes, seconds = value.replace(",", ".").split(":")
    if int(minutes) >= 60 or Fraction(seconds) >= 60:
        raise StudioError(f"Недопустимый тайм-код субтитров: {value}")
    return int(hours) * 3600 + int(minutes) * 60 + Fraction(seconds)


def parse_srt(text: str) -> tuple[Cue, ...]:
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    cues = []
    for block in re.split(r"\n[ \t]*\n", text.strip()):
        if not block:
            continue
        lines = block.split("\n")
        if lines[0].strip().isdigit():
            lines.pop(0)
        match = _TIMELINE.fullmatch(lines[0].strip()) if lines else None
        if not match:
            raise StudioError("Неверный формат SRT: ожидается строка с началом и концом субтитра.")
        start, end = map(_parse_time, match.groups())
        body = html.unescape(_SRT_TAGS.sub("", "\n".join(lines[1:])).strip())
        if start >= end:
            raise StudioError("Конец субтитра должен быть позже начала.")
        if body:
            cues.append(Cue(start, end, body))
    return tuple(sorted(cues, key=lambda cue: cue.start))


def _convert_subtitles(path: Path, mapping: str, *, normalize: bool) -> tuple[Cue, ...]:
    timestamp_options = ["-copyts", "-start_at_zero"] if normalize else ["-copyts"]
    text = run_tool("ffmpeg", [
        "-v", "error", "-nostdin", "-protocol_whitelist", "file",
        *timestamp_options, "-i", str(path), "-map", mapping, "-c:s", "srt", "-f", "srt", "-",
    ])
    return parse_srt(text)


def import_file(path: Path) -> tuple[Cue, ...]:
    path = path.expanduser().resolve()
    if not path.is_file():
        raise StudioError(f"Файл субтитров недоступен: {path}")
    if path.suffix.lower() == ".ass":
        return _convert_subtitles(path, "0:s:0", normalize=False)
    if path.suffix.lower() != ".srt":
        raise StudioError("Выберите файл субтитров SRT или ASS.")
    try:
        raw = path.read_bytes()
        encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        return parse_srt(raw.decode(encoding))
    except UnicodeError as error:
        raise StudioError("Сохраните файл SRT в кодировке UTF-8 или UTF-16 с BOM.") from error
    except OSError as error:
        raise StudioError(f"Не удалось прочитать субтитры: {path}") from error


def import_track(media: Media, index: int) -> tuple[Cue, ...]:
    track = next((track for track in media.subtitles if track.index == index), None)
    if track is None:
        raise StudioError(f"В основном видео нет дорожки субтитров с индексом {index}.")
    if track.codec in {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub", "dvb_teletext"}:
        raise StudioError("Дорожка содержит графические субтитры. Используйте автоматическое распознавание речи.")
    return _convert_subtitles(media.path, f"0:{track.index}", normalize=True)


def format_time(value: Fraction, precision: int, separator: str) -> str:
    units = 10 ** precision
    whole, fraction = divmod(round(max(0, value) * units), units)
    minutes, seconds = divmod(whole, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}{separator}{fraction:0{precision}}"


def srt_text(cues: tuple[Cue, ...]) -> str:
    blocks = []
    for number, cue in enumerate(cues, 1):
        start = format_time(cue.start, 3, ",")
        end = format_time(max(cue.end, cue.start + Fraction(1, 1000)), 3, ",")
        LOGGER.info("Субтитры [SRT] #%d %s → %s", number, start, end)
        text = "\n".join(html.escape(line, quote=False) for line in cue.text.splitlines() if line.strip())
        blocks.append(f"{number}\n{start} --> {end}\n{text}\n")
    return "\n".join(blocks)


def single_cue_at_a_time(cues: tuple[Cue, ...]) -> tuple[Cue, ...]:
    """При наложении реплик показываем последнюю начавшуюся."""
    ordered = sorted(cues, key=lambda cue: cue.start)
    result = []
    for index, cue in enumerate(ordered):
        if index + 1 < len(ordered):
            cue = replace(cue, end=min(cue.end, ordered[index + 1].start))
        if cue.start < cue.end:
            result.append(cue)
    return tuple(result)
