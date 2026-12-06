"""Подтверждённые исключения и проекция исходной шкалы на сюжет."""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from fractions import Fraction
import logging

from .errors import StudioError
from .media import FrameTimes
from .split import Part, split_parts
from .subtitles import Cue, TimelineSpan, log_cues, remap_cues

LOGGER = logging.getLogger(__name__)

CATEGORIES = {
    "op": "Опенинг", "ed": "Эндинг", "credits_start": "Начальные титры",
    "credits_end": "Конечные титры", "recap": "Рекап", "preview": "Анонс", "other": "Другой фрагмент",
}


@dataclass(frozen=True)
class Exclusion:
    start: Fraction
    end: Fraction
    category: str = "other"
    name: str = ""
    confirmed: bool = True
    enabled: bool = True
    score: float | None = None
    strong: bool = False

    def __post_init__(self):
        if self.start < 0 or self.end <= self.start or self.category not in CATEGORIES:
            raise StudioError("Неверные границы или категория исключения.")
        if self.score is not None and not -1 <= self.score <= 1:
            raise StudioError("Неверная оценка аудиосходства.")
        if not isinstance(self.name, str) or type(self.confirmed) is not bool or type(self.enabled) is not bool:
            raise StudioError("Неверные параметры исключения.")


def parse_time(value: str) -> Fraction:
    try:
        fields = value.strip().replace(",", ".").split(":")
        if len(fields) == 1:
            result = Fraction(fields[0])
        else:
            hours, minutes, seconds = fields
            if int(hours) < 0 or not 0 <= int(minutes) < 60 or not 0 <= Fraction(seconds) < 60:
                raise ValueError()
            result = 3600 * int(hours) + 60 * int(minutes) + Fraction(seconds)
        if result >= 0:
            return result
    except (ValueError, ZeroDivisionError):
        pass
    raise StudioError("Введите секунды или тайм-код ЧЧ:ММ:СС.мс.")


def snap_interval(item: Exclusion, frames: FrameTimes, *, inward=False) -> Exclusion:
    if item.start < frames.starts[0] or item.end > frames.end:
        raise StudioError("Исключаемый интервал выходит за границы серии.")
    boundaries = frames.starts
    left = bisect_left(boundaries, item.start)
    right = (bisect_right(boundaries, item.end) - 1 if inward and item.end != frames.end
             else bisect_left(boundaries, item.end))

    def nearest(pos, point):
        after = boundaries[pos] if pos < len(boundaries) else frames.end
        if pos and point - boundaries[pos - 1] <= after - point:
            return boundaries[pos - 1]
        return after

    if inward:
        start = boundaries[left] if left < len(boundaries) else frames.end
        end = boundaries[right] if right < len(boundaries) else frames.end
    else:
        start, end = nearest(left, item.start), nearest(right, item.end)
    if start >= end:
        raise StudioError("После привязки к кадрам интервал пуст.")
    return replace(item, start=start, end=end)


@dataclass(frozen=True)
class CleanTimeline:
    frames: FrameTimes
    spans: tuple[TimelineSpan, ...] = ()
    removed: Fraction = Fraction()

    def parts(self, **options) -> list[Part]:
        parts = split_parts(self.frames, **options)
        if not self.spans:
            return parts
        return [replace(part, source_spans=self.source_ranges(part.start, part.end)) for part in parts]

    def source_ranges(self, start: Fraction, end: Fraction) -> tuple[tuple[Fraction, Fraction], ...]:
        if not self.spans:
            return ((start, end),)
        ranges = []
        for span in self.spans:
            left = max(span.output_start, start)
            right = min(span.output_start + span.end - span.start, end)
            if left < right:
                shift = span.start - span.output_start
                ranges.append((left + shift, right + shift))
        return tuple(ranges)

    def source_to_clean(self, position: Fraction) -> Fraction | None:
        if not self.spans:
            return position if self.frames.starts[0] <= position <= self.frames.end else None
        for span in self.spans:
            if span.start <= position < span.end:
                return span.output_start + position - span.start
        return self.frames.end if position == self.spans[-1].end else None

    def subtitles(self, cues: tuple[Cue, ...], *, trace=False) -> tuple[tuple[Cue, ...], int]:
        if trace:
            for span in self.spans:
                LOGGER.info("Субтитры [стык] исходник %.3f–%.3f с → сюжет %.3f с",
                            float(span.start), float(span.end), float(span.output_start))
            log_cues("исходник до исключений", cues)
        result, warnings = remap_cut_cues(cues, self.spans, trace=trace) if self.spans else (cues, 0)
        if trace:
            log_cues("сюжет после исключений", result)
        return result, warnings


def remap_cut_cues(cues: tuple[Cue, ...], spans: tuple[TimelineSpan, ...], *, trace=False) -> tuple[tuple[Cue, ...], int]:
    result = []
    warnings = 0
    for number, cue in enumerate(cues, 1):
        affected = [span for span in spans if cue.start < span.end and cue.end > span.start]
        if any(span.start <= cue.start and cue.end <= span.end for span in affected):
            result.extend(remap_cues((cue,), *affected))
        elif affected and cue.words:
            retained_count = 0
            for span in affected:
                words = tuple(word for word in cue.words if span.start <= word.start and word.end <= span.end)
                if words:
                    # Faster-Whisper сохраняет разделители слов в самих токенах.
                    retained = Cue(words[0].start, words[-1].end, "".join(word.text for word in words).strip(), words)
                    result.extend(remap_cues((retained,), span))
                    retained_count += len(words)
            if trace:
                LOGGER.info("Субтитры [исключения] #%d на границе, сохранено слов %d/%d",
                            number, retained_count, len(cue.words))
        elif affected:
            warnings += 1
            if trace:
                LOGGER.info("Субтитры [исключения] #%d пропущена пограничная реплика без меток слов", number)
        elif trace:
            LOGGER.info("Субтитры [исключения] #%d целиком в удалённом интервале или за пределами видео", number)
    return tuple(sorted(result, key=lambda cue: cue.start)), warnings

def clean_timeline(frames: FrameTimes, exclusions, *, remove_op=True, remove_ed=True) -> CleanTimeline:
    active = sorted(
        (snap_interval(item, frames) for item in exclusions if item.enabled and item.confirmed
         and (item.category != "op" or remove_op) and (item.category != "ed" or remove_ed)),
        key=lambda item: item.start,
    )
    if not active:
        return CleanTimeline(frames)
    cursor = frames.starts[0]
    kept = []
    for item in active:
        if item.start > cursor:
            kept.append((cursor, item.start))
        cursor = max(cursor, item.end)
    if cursor < frames.end:
        kept.append((cursor, frames.end))
    if not kept:
        raise StudioError("Исключается вся серия. Оставьте хотя бы один сюжетный кадр.")
    output = Fraction(0)
    starts = []
    spans = []
    for start, end in kept:
        spans.append(TimelineSpan(start, end, output))
        left, right = bisect_left(frames.starts, start), bisect_left(frames.starts, end)
        starts.extend(output + timestamp - start for timestamp in frames.starts[left:right])
        output += end - start
    return CleanTimeline(FrameTimes(tuple(starts), output), tuple(spans), frames.end - frames.starts[0] - output)
