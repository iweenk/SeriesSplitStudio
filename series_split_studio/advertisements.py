"""Настройки рекламы и расписание в кадрах выходного видео."""
import json
import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .errors import StudioError
from .split import Part
from .subtitles import Cue, TimelineSpan, remap_cues

IMAGE_FORMATS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
VIDEO_FORMATS = frozenset({".mp4", ".mov", ".webm"})


def frame_index(seconds: Fraction, fps: int) -> int:
    return int(seconds * fps + Fraction(1, 2))


def _time(value: str | int | Fraction) -> Fraction:
    if isinstance(value, bool):
        raise ValueError("ожидается время")
    if isinstance(value, str) and ":" in value:
        hours, minutes, seconds = value.split(":")
        if not (int(hours) >= 0 and 0 <= int(minutes) < 60 and 0 <= Fraction(seconds) < 60):
            raise ValueError("ожидается тайм-код ЧЧ:ММ:СС")
        return int(hours) * 3600 + int(minutes) * 60 + Fraction(seconds)
    return Fraction(value)


@dataclass(frozen=True)
class ChromaKey:
    enabled: bool = False
    color: str = "#00FF00"
    tolerance: int = 25
    softness: int = 10
    despill: bool = True

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or type(self.despill) is not bool:
            raise StudioError("Параметры enabled и despill должны быть логическими.")
        if not isinstance(self.color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", self.color):
            raise StudioError("Укажите цвет хромакея в формате #RRGGBB.")
        if type(self.tolerance) is not int or not 1 <= self.tolerance <= 100:
            raise StudioError("Допуск цвета должен быть от 1 до 100%.")
        if type(self.softness) is not int or not 0 <= self.softness <= 100:
            raise StudioError("Мягкость краёв должна быть от 0 до 100%.")
        object.__setattr__(self, "color", self.color.upper())


@dataclass(frozen=True)
class Advertisement:
    file: Path
    part: int | str
    at: Fraction
    duration: Fraction = Fraction(2)
    mode: str = "pause"
    rect: tuple[int, int, int, int] | None = None
    opacity: Fraction = Fraction(1)
    volume: Fraction = Fraction(1)
    fade_in: Fraction = Fraction(0)
    fade_out: Fraction = Fraction(0)
    keep_subtitles: bool = False
    pause_gameplay: bool = False
    short_media: str = "loop"
    chroma_key: ChromaKey = ChromaKey()

    def __post_init__(self) -> None:
        if self.part != "all" and (type(self.part) is not int or self.part < 1):
            raise StudioError("Укажите номер части или «all».")
        if self.file.suffix.lower() not in IMAGE_FORMATS | VIDEO_FORMATS:
            raise StudioError(f"Формат рекламного файла не поддерживается: {self.file.name}")
        if self.mode not in {"pause", "fullscreen", "banner"} or self.short_media not in {"loop", "hold"}:
            raise StudioError("Проверьте режим рекламы и способ воспроизведения короткого материала.")
        if self.at < 0 or self.duration <= 0:
            raise StudioError("Начало рекламы должно быть неотрицательным, а длительность положительной.")
        if not 0 <= self.opacity <= 1 or not 0 <= self.volume <= 1:
            raise StudioError("Прозрачность и громкость задаются числом от 0 до 1.")
        if min(self.fade_in, self.fade_out) < 0 or self.fade_in + self.fade_out > self.duration:
            raise StudioError("Длительности плавного появления и исчезновения должны помещаться во вставку.")
        if type(self.keep_subtitles) is not bool or type(self.pause_gameplay) is not bool:
            raise StudioError("В параметрах keep_subtitles и pause_gameplay укажите true или false.")
        if self.mode == "banner" and (self.keep_subtitles or self.pause_gameplay):
            raise StudioError("Баннер не приостанавливает геймплей или субтитры.")
        if self.rect is not None:
            if len(self.rect) != 4 or any(type(value) is not int for value in self.rect):
                raise StudioError("Размер и положение рекламы задаются четырьмя целыми числами.")
            x, y, width, height = self.rect
            if min(x, y) < 0 or min(width, height) < 2 or x + width > 1080 or y + height > 1920:
                raise StudioError("Прямоугольник рекламы должен помещаться в кадр 1080 × 1920.")
            if self.mode == "fullscreen":
                raise StudioError("Полноэкранная реклама использует весь кадр. Удалите параметр rect.")


@dataclass(frozen=True)
class AdvertisementProject:
    ads: tuple[Advertisement, ...] = ()
    max_duration: Fraction | None = None

    def __post_init__(self) -> None:
        if self.max_duration is not None and self.max_duration <= 0:
            raise StudioError("Лимит длительности должен быть положительным.")


def advertisement_from_mapping(item: dict, directory: Path) -> Advertisement:
    if not isinstance(item, dict):
        raise ValueError("ожидается объект с параметрами вставки")
    fields = item.copy()
    fields["file"] = (directory / fields["file"]).resolve()
    for key in ("at", "duration", "fade_in", "fade_out", "opacity", "volume"):
        if key in fields:
            fields[key] = _time(fields[key])
    if fields.get("rect") is not None:
        fields["rect"] = tuple(fields["rect"])
    if "chroma_key" in fields:
        fields["chroma_key"] = ChromaKey(**fields["chroma_key"])
    return Advertisement(**fields)


def load_advertisements(path: Path) -> AdvertisementProject:
    path = path.expanduser().resolve()
    try:
        root = json.loads(path.read_text(encoding="utf-8-sig"), parse_float=Fraction)
        if not isinstance(root, dict) or root.keys() - {"ads", "max_duration"} or not isinstance(root.get("ads"), list):
            raise ValueError("ожидается объект с массивом ads и необязательным max_duration")
        limit = _time(root["max_duration"]) if "max_duration" in root else None
        ads = []
        for number, item in enumerate(root["ads"], 1):
            try:
                ad = advertisement_from_mapping(item, path.parent)
                if not ad.file.is_file():
                    raise StudioError(f"Файл недоступен: {ad.file}")
                ads.append(ad)
            except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError, StudioError) as error:
                raise StudioError(f"Рекламная вставка №{number}: {error}") from error
        return AdvertisementProject(tuple(ads), limit)
    except (OSError, UnicodeError, ValueError, TypeError, ZeroDivisionError, OverflowError) as error:
        raise StudioError(f"Ошибка чтения конфигурации рекламы {path}: {error}") from error


@dataclass(frozen=True)
class ScheduledAd:
    ad: Advertisement
    story_frame: int
    start: int
    frames: int

    @property
    def end(self) -> int:
        return self.start + self.frames


@dataclass(frozen=True)
class AdvertisementPlan:
    part: Part
    fps: int
    story_frames: int
    frames: int
    placements: tuple[ScheduledAd, ...]

    @property
    def pauses(self) -> tuple[ScheduledAd, ...]:
        return tuple(placement for placement in self.placements if placement.ad.mode != "banner")

    def map_subtitles(self, cues: tuple[Cue, ...]) -> tuple[Cue, ...]:
        limit = min(self.part.end, self.part.start + Fraction(self.story_frames, self.fps))
        spans = []
        frozen = []
        cursor = self.part.start
        output = 0
        for pause in self.pauses:
            cut = min(limit, self.part.start + Fraction(pause.story_frame, self.fps))
            spans.append(TimelineSpan(cursor, cut, Fraction(output, self.fps)))
            cursor = cut
            output = pause.end
            if pause.ad.keep_subtitles and pause.ad.mode == "pause":
                previous = self.part.start + Fraction(max(0, pause.story_frame - 1), self.fps)
                active = max((cue for cue in cues if cue.start <= previous < cue.end),
                             key=lambda cue: cue.start, default=None)
                if active is not None:
                    frozen.append(Cue(Fraction(pause.start, self.fps), Fraction(pause.end, self.fps), active.text))
        spans.append(TimelineSpan(cursor, limit, Fraction(output, self.fps)))
        return tuple(sorted((*remap_cues(cues, *spans), *frozen), key=lambda cue: cue.start))


def plan_advertisements(parts: list[Part], fps: int, project: AdvertisementProject) -> dict[int, AdvertisementPlan]:
    if fps not in {24, 25, 30, 60}:
        raise StudioError("Недопустимая частота кадров для плана рекламы.")
    numbers = {part.number for part in parts}
    for ad in project.ads:
        if ad.part != "all" and ad.part not in numbers:
            raise StudioError(f"Части {ad.part} нет в плане экспорта.")
    return {part.number: _plan_part(part, fps, project) for part in parts}


def _plan_part(part: Part, fps: int, project: AdvertisementProject) -> AdvertisementPlan:
    story_frames = max(1, frame_index(part.duration, fps))
    ads = sorted((ad for ad in project.ads if ad.part in {"all", part.number}), key=lambda ad: ad.at)
    delay = 0
    placements = []
    previous_story_frame = -1
    for ad in ads:
        at = min(story_frames, frame_index(ad.at, fps))
        frames = frame_index(ad.duration, fps)
        if ad.at > part.duration or frames < 1:
            raise StudioError(f"Недопустимый тайм-код или длительность рекламы в части {part.number}.")
        if ad.mode == "banner" and at + frames > story_frames:
            raise StudioError(f"Баннер выходит за конец части {part.number}.")
        placement = ScheduledAd(ad, at, at + delay, frames)
        if placements and (at == previous_story_frame or placement.start < placements[-1].end):
            raise StudioError(f"Пересекающиеся рекламные вставки в части {part.number}.")
        placements.append(placement)
        previous_story_frame = at
        if ad.mode != "banner":
            delay += frames
    total = story_frames + delay
    if project.max_duration is not None and Fraction(total, fps) > project.max_duration:
        raise StudioError(f"Часть {part.number} с рекламой превышает max_duration.")
    return AdvertisementPlan(part, fps, story_frames, total, tuple(placements))
