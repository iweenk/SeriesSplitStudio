"""Поиск по библиотеке и общее правило безопасного автоподтверждения."""
from dataclasses import replace

from .errors import StudioError
from .exclusions import Exclusion, parse_time, snap_interval
from .fingerprints import find_matches


def candidates(features, frames, samples, values, notify=lambda _: None, progress=lambda *_: None):
    region = (frames.starts[0], frames.end)
    area = values.get("intro_area", "all")
    if area == "custom":
        region = (parse_time(values["intro_search_start"]), parse_time(values["intro_search_end"]))
        if not frames.starts[0] <= region[0] < region[1] <= frames.end:
            raise StudioError("Область поиска должна находиться внутри исходной серии.")
    found = []
    repeated = False
    for index, sample in enumerate(samples, 1):
        notify(f"Сопоставление · образец {index} из {len(samples)}")
        bounds = region
        if area == "typical":
            bounds = ((region[0], min(region[1], region[0] + 600)) if sample.category == "op"
                      else (max(region[0], region[1] - 600), region[1]))
        hits = find_matches(features, sample.matrix(), sample.duration, sample.offset,
                            ((frames.starts[0], frames.end),))
        repeated |= len(hits) > 1
        for match in hits:
            if bounds[0] <= match.start < match.end <= bounds[1]:
                item = Exclusion(match.start, match.end, sample.category, sample.name, confirmed=False,
                                 score=match.score, strong=match.strong and len(hits) == 1)
                try:
                    found.append(snap_interval(item, frames, inward=True))
                except StudioError:
                    continue
        progress(index, len(samples))
    return found, repeated


def confirm_confident(items):
    return [replace(item, confirmed=True)
            if item.enabled and item.strong and sum(other.category == item.category for other in items) == 1
            else item for item in items]
