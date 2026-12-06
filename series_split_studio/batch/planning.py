"""Сборка плана серии из существующих модулей нарезки и рекламы."""
import re
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from string import Formatter

from ..advertisements import AdvertisementProject, frame_index, plan_advertisements
from ..errors import StudioError

_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)


class Review(StudioError):
    pass


def split(timeline, values):
    if values["split"] == "count":
        return timeline.parts(count=values["count"])
    return timeline.parts(seconds=Fraction(60 * values["minutes"] + values["seconds"]),
                          spread_remainder=values["spread"])


def schedule(parts, fps, ads, limit, policy):
    numbers = {part.number for part in parts}
    warnings = []
    for ad in ads:
        if ad.part != "all" and ad.part not in numbers:
            warnings.append(f"Части {ad.part} нет в плане, реклама пропущена.")
    plans = {}
    for part in parts:
        placements = []
        for ad in ads:
            if ad.part not in {"all", part.number}:
                continue
            story_frames = max(1, frame_index(part.duration, fps))
            # Баннер должен поместиться в кадры сюжета, пауза может стоять в конце.
            latest = (min(part.duration, Fraction(story_frames - frame_index(ad.duration, fps), fps))
                      if ad.mode == "banner" else part.duration)
            if ad.at <= latest:
                placements.append(ad)
            elif policy == "move" and latest >= 0:
                placements.append(replace(ad, at=latest))
                warnings.append(f"Часть {part.number}. Реклама перенесена на {float(latest):.3f} с.")
            elif policy in {"skip", "move"}:
                warnings.append(f"Часть {part.number}. Слишком короткий сюжет, реклама пропущена.")
            else:
                raise Review(f"Часть {part.number} слишком коротка для рекламы. Измените политику шаблона.")
        plans.update(plan_advertisements([part], fps, AdvertisementProject(tuple(placements), limit)))
    return plans, warnings


def safe_component(value: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    if not name or name in {".", ".."}:
        raise StudioError("Пустое имя файла или папки после обработки шаблона.")
    if _RESERVED.match(name):
        name = f"_{name}"
    if len(name) > 160:
        raise StudioError("Сократите имя файла или папки до 160 символов.")
    return name


def _format(pattern, fields) -> str:
    try:
        for _, name, spec, conversion in Formatter().parse(pattern):
            if name is not None and (name not in fields or conversion or not re.fullmatch(r"(?:0?[1-9]?d)?", spec)):
                raise ValueError()
        return pattern.format(**fields)
    except (ValueError, KeyError) as error:
        raise StudioError("Используйте переменные {series}, {season}, {episode}, {part}, например {part:03d}.") from error


def destinations(queue, episode, template, numbers):
    root = Path(queue.output).expanduser().resolve()
    library = safe_component(queue.title.replace(" ", "_"))
    season = episode.season or queue.season
    folder = {"episode": "{series}/Season_{season:02d}/S{season:02d}E{episode:02d}",
              "season": "{series}/Season_{season:02d}", "custom": queue.folder}[queue.structure]
    paths = {}
    seen = set()
    for number in numbers:
        fields = {"series": library, "season": season, "episode": episode.number, "part": number}
        segments = re.split(r"[/\\]", folder)
        if any(segment.strip() in {"", ".", ".."} for segment in segments):
            raise StudioError("Шаблон папки должен быть относительным и без переходов '..'.")
        parent = root.joinpath(*(safe_component(_format(part, fields)) for part in segments))
        name = _format(template.filename, fields)
        if name.lower().endswith(".mp4"):
            name = name[:-4]
        path = parent / (safe_component(name) + ".mp4")
        if not path.resolve().is_relative_to(root) or len(str(path)) > 240:
            raise StudioError(f"Путь экспорта выходит за папку назначения или слишком длинный: {path}")
        key = str(path).casefold()
        if key in seen:
            raise StudioError("Шаблон имён создаёт одинаковые файлы. Добавьте номер части.")
        paths[number] = path
        seen.add(key)
    return paths
