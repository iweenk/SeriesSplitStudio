"""Поиск повторяющихся фрагментов в разных сериях."""
from dataclasses import dataclass
from fractions import Fraction
from itertools import combinations
from pathlib import Path

import numpy as np

from .errors import StudioError
from .fingerprints import MIN_TEMPLATE, STEP, correlate


@dataclass(frozen=True)
class Occurrence:
    path: Path
    start: Fraction
    end: Fraction
    score: float


@dataclass
class Recurrence:
    items: list[Occurrence]
    category: str


def _runs(scores: np.ndarray, minimum: int, maximum: int):
    # Усреднение гасит краткие реплики поверх заставки, а проверка
    # исходных оценок отбрасывает хвосты, возникшие из-за сглаживания.
    width = min(9, minimum)
    smooth = np.convolve(scores, np.ones(width) / width, mode="same")
    boundaries = np.flatnonzero(np.diff(np.r_[False, smooth >= .72, False]))
    for left, right in zip(boundaries[::2], boundaries[1::2]):
        left = max(0, left - width // 2)
        right = min(len(scores), right + width // 2)
        while left < right and scores[left] < .65:
            left += 1
        while right > left and scores[right - 1] < .65:
            right -= 1
        if right - left < minimum:
            continue
        right = min(right, left + maximum)
        score = float(scores[left:right].mean())
        if score >= .73:
            yield int(left), int(right), min(1.0, score)


def _pair(left, right, minimum, maximum, check):
    a = left - left.mean(axis=0)
    b = right - right.mean(axis=0)
    votes = correlate(b, a)
    peaks = np.flatnonzero((votes[1:-1] >= votes[:-2]) & (votes[1:-1] > votes[2:])) + 1
    explored = []
    matches = []
    for peak in sorted(peaks, key=lambda p: votes[p], reverse=True):
        if len(explored) >= 24:
            break
        lag = int(peak) - len(left) + 1
        first, second = max(0, -lag), max(0, lag)
        size = min(len(left) - first, len(right) - second)
        if size < minimum or any(abs(lag - other) < 3 for other in explored):
            continue
        explored.append(lag)
        check()
        scores = np.sum(left[first:first + size] * right[second:second + size], axis=1)
        for start, end, score in _runs(scores, minimum, maximum):
            if np.var(left[first + start:first + end], axis=0).sum() >= .04:
                matches.append((first + start, second + start, end - start, score))
    return sorted(matches, key=lambda item: (item[3], item[2]), reverse=True)


def _overlap(a, b):
    return min(a.end, b.end) - max(a.start, b.start) >= min(a.end - a.start, b.end - b.start) * Fraction(3, 5)


def compare_episodes(episodes: dict[Path, np.ndarray], minimum: Fraction, maximum: Fraction,
                     progress=lambda *_: None, check=lambda: None) -> list[Recurrence]:
    if len(episodes) < 2:
        raise StudioError("Для сравнения выберите хотя бы две разные серии.")
    if not MIN_TEMPLATE <= minimum <= maximum <= 600:
        raise StudioError("Укажите диапазон длительности от 4 до 600 секунд.")
    pairs = list(combinations(episodes, 2))
    groups = []
    for number, (a, b) in enumerate(pairs, 1):
        progress(number - 1, len(pairs))
        for first, second, length, score in _pair(episodes[a], episodes[b], -(-minimum // STEP),
                                                 maximum // STEP, check):
            items = [Occurrence(path, start * STEP, (start + length) * STEP, score)
                     for path, start in ((a, first), (b, second))]
            accepted = []
            for group in groups:
                conflicts = [old for old in group.items for new in items if old.path == new.path]
                if conflicts and all(any(new.path == old.path and _overlap(old, new) for new in items)
                                     for old in conflicts):
                    accepted.append(group)
            if accepted:
                target = accepted[0]
                for item in items:
                    if not any(item.path == old.path for old in target.items):
                        target.items.append(item)
                for other in accepted[1:]:
                    if all(not any(item.path == old.path and not _overlap(item, old) for old in target.items)
                           for item in other.items):
                        target.items.extend(item for item in other.items
                                            if not any(item.path == old.path for old in target.items))
                        groups.remove(other)
            else:
                category = "op" if first / len(episodes[a]) + second / len(episodes[b]) < 1 else "ed"
                groups.append(Recurrence(items, category))
    progress(len(pairs), len(pairs))
    return sorted(groups, key=lambda group: (len(group.items), max(item.score for item in group.items)), reverse=True)
