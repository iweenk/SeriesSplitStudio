"""Данные проекта и подготовка заданий без зависимости от Qt."""
import json
import logging
import random
import tempfile
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from pathlib import Path

from ..advertisements import Advertisement, AdvertisementPlan, advertisement_from_mapping
from ..errors import StudioError
from ..exclusions import Exclusion
from ..export import ExportOptions
from ..layout import Crop
from ..split import Part
from ..subtitle_style import SubtitleStyle, paginate_cues
from ..subtitles import Cue, TimelineSpan, Word, log_cues, remap_cues

LOGGER = logging.getLogger(__name__)


@dataclass
class Project:
    main: str = ""
    lower: str = ""
    assets: list[str] = field(default_factory=list)
    ads: list[Advertisement] = field(default_factory=list)
    cues: tuple[Cue, ...] = ()
    controls: dict = field(default_factory=dict)
    speech_spans: tuple[tuple[Fraction, Fraction], ...] = ()  # Покрытие старого распознавания на склеенном звуке.
    exclusions: list[Exclusion] = field(default_factory=list)
    random_seed: int = field(default_factory=lambda: random.SystemRandom().getrandbits(64))


def save_project(path: Path, project: Project) -> None:
    data = {"version": 2, **asdict(project)}
    try:
        with tempfile.TemporaryDirectory(prefix=".sss-project-", dir=path.parent) as work:
            pending = Path(work) / "project.json"
            pending.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            pending.replace(path)
    except OSError as error:
        raise StudioError(f"Не удалось сохранить проект: {error}") from error


def load_project(path: Path) -> Project:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if data.pop("version") not in {1, 2}:
            raise ValueError("неподдерживаемая версия проекта")
        data["speech_spans"] = tuple((Fraction(start), Fraction(end)) for start, end in data.get("speech_spans", []))
        data["exclusions"] = [load_exclusion(item) for item in data.get("exclusions", [])]
        data["ads"] = [advertisement_from_mapping(item, path.parent) for item in data["ads"]]
        data["cues"] = tuple(
            Cue(Fraction(item["start"]), Fraction(item["end"]), item["text"], tuple(
                Word(Fraction(word["start"]), Fraction(word["end"]), word["text"])
                for word in item["words"]
            )) for item in data["cues"]
        )
        for field_name in ("main", "lower"):
            if data[field_name]:
                data[field_name] = str((path.parent / data[field_name]).resolve())
        data["assets"] = [str((path.parent / item).resolve()) for item in data["assets"]]
        if not isinstance(data["controls"], dict) or type(data["random_seed"]) is not int:
            raise ValueError("неверные настройки проекта")
        return Project(**data)
    except (OSError, UnicodeError, LookupError, TypeError, ValueError, ZeroDivisionError, AttributeError) as error:
        raise StudioError(f"Не удалось открыть проект: {error}") from error


def load_exclusion(item: dict) -> Exclusion:
    return Exclusion(**{**item, "start": Fraction(item["start"]), "end": Fraction(item["end"])})


def export_options(values: dict) -> ExportOptions:
    height = values["height"]
    return ExportOptions(
        width=height * 9 // 16, height=height, fps=values["fps"], audio_index=values["audio"],
        top_crop=Crop(values["top_x"], values["top_zoom"]),
        bottom_crop=Crop(values["bottom_x"], values["bottom_zoom"]),
        top_percent=values["top_percent"], gameplay_loop=values["loop"],
        gameplay_volume=0 if values["mute"] else values["volume"],
        quality=values["quality"], encoder=values["encoder"],
    )


def subtitle_style(values: dict) -> SubtitleStyle:
    return SubtitleStyle(
        font=values["font"], size=values["size"], color=values["color"], bold=values["bold"],
        outline_color=values["outline_color"], outline=values["outline"], shadow=values["shadow"],
        background=values["background"], background_opacity=values["background_opacity"] / 100,
        margin_bottom=values["margin"], horizontal=values["alignment"],
    )


def local_subtitles(cues: tuple[Cue, ...], plan: AdvertisementPlan, width: int,
                    style: SubtitleStyle, *, trace=False) -> tuple[Cue, ...]:
    part = plan.part
    prepared = paginate_cues(cues, width, style) if plan.placements else cues
    mapped = plan.map_subtitles(prepared)
    if trace:
        LOGGER.info("Субтитры [часть %d] сюжет %.3f–%.3f с, рекламных пауз=%d",
                    part.number, float(part.start), float(part.end), len(plan.pauses))
        limit = min(part.end, part.start + Fraction(plan.story_frames, plan.fps))
        log_cues(f"часть {part.number} · локально до рекламы",
                 remap_cues(prepared, TimelineSpan(part.start, limit)))
        log_cues(f"часть {part.number} · выход после рекламы", mapped)
    return mapped


def gameplay_offsets(plans: dict[int, AdvertisementPlan], duration: Fraction,
                     mode: str, seed: int, *, loop: bool = True,
                     last_frame: Fraction | None = None) -> dict[int, Fraction]:
    offsets = {}
    played = Fraction()
    for number, plan in plans.items():
        if mode == "continue":
            offsets[number] = played % duration if loop else played
        elif mode == "random":
            # Детерминированно по номеру, чтобы повторный экспорт выбранной части совпадал.
            steps = max(1, int(duration * plan.fps))
            offsets[number] = Fraction(random.Random(seed + number).randrange(steps), plan.fps)
        else:
            offsets[number] = Fraction()
        if last_frame is not None:
            offsets[number] = min(last_frame, offsets[number])
        frozen = sum(item.frames for item in plan.pauses if item.ad.pause_gameplay)
        played += Fraction(plan.frames - frozen, plan.fps)
    return offsets


def story_time(plan: AdvertisementPlan, output: Fraction) -> Fraction:
    delay = 0
    for item in plan.pauses:
        if output < Fraction(item.start, plan.fps):
            break
        if output < Fraction(item.end, plan.fps):
            return min(plan.part.duration, Fraction(item.story_frame, plan.fps))
        delay += item.frames
    return min(plan.part.duration, max(Fraction(), output - Fraction(delay, plan.fps)))
