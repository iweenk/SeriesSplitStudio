from bisect import bisect_left
from dataclasses import dataclass
from fractions import Fraction
from math import ceil

from .errors import StudioError
from .media import FrameTimes


@dataclass(frozen=True)
class Part:
    number: int
    start: Fraction
    end: Fraction
    source_spans: tuple[tuple[Fraction, Fraction], ...] = ()

    @property
    def duration(self) -> Fraction:
        return self.end - self.start


def split_parts(
    frames: FrameTimes,
    *,
    count: int | None = None,
    seconds: Fraction | None = None,
    spread_remainder: bool = False,
) -> list[Part]:
    if (count is None) == (seconds is None):
        raise StudioError("Укажите количество частей или продолжительность части.")
    starts = frames.starts
    first = starts[0]
    total = frames.end - first
    if seconds is not None:
        if seconds <= 0:
            raise StudioError("Продолжительность части должна быть больше нуля.")
        count = ceil(total / seconds)
    if count is None or not 1 <= count <= len(starts):
        raise StudioError("Количество частей должно быть от 1 до количества кадров.")
    interval = total / count if seconds is None or spread_remainder else seconds
    boundaries = [first]
    previous = 0
    for number in range(1, count):
        ideal = first + interval * number
        left = previous + 1
        right = len(starts) - (count - number)
        index = bisect_left(starts, ideal, left, right + 1)
        if index > right or (index > left and ideal - starts[index - 1] <= starts[index] - ideal):
            index -= 1
        boundaries.append(starts[index])
        previous = index
    boundaries.append(frames.end)
    return [Part(number, start, end)
            for number, (start, end) in enumerate(zip(boundaries, boundaries[1:]), 1)]
