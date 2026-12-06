"""Снимок пакетного проекта, приём материалов и нумерация."""
import os
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from ..errors import StudioError
from ..gui.project import load_exclusion
from ..exclusions import Exclusion
from .storage import read_json, write_json
from .templates import Template, decode_template, valid_id

QUEUE_FORMAT = "sss-queue"
SOURCES = frozenset({".mp4", ".mkv", ".mov", ".avi", ".webm"})
ACTIVE = frozenset({"analyse", "search", "speech", "plan", "export"})
STATES = {
    "queued": "В очереди", "analyse": "Анализ", "analysed": "Анализ завершён", "search": "Поиск заставок",
    "confirm": "Требуется подтверждение", "speech": "Создание субтитров", "plan": "Нарезка",
    "export": "Экспорт", "paused": "Приостановлено", "interrupted": "Прервано",
    "stale": "Требуется повторная обработка", "done": "Завершено", "warning": "С предупреждениями",
    "error": "Ошибка", "skipped": "Пропущено",
}

_TAG = re.compile(r"(?<![A-Za-z0-9])S(\d{1,3})[ ._\-]*E(\d{1,4})(?!\d)", re.I)
_EN = re.compile(r"\bSeason\s*(\d{1,3})\s*[-_. ]*Episode\s*(\d{1,4})\b", re.I)
_RU = re.compile(r"\b(\d{1,3})\s*сезон\s*[-_. ]*(\d{1,4})\s*серия\b", re.I)
_EPISODE = re.compile(r"\b(?:Episode\s*(\d{1,4})|(\d{1,4})\s*серия)\b", re.I)
_TRAILING = re.compile(r"\s[-–—]\s*(\d{1,4})$")
_TEMP = re.compile(r"(?:[_. -](?:part[_. -]*\d+|partial|tmp|temp|preview)|^[.~])", re.I)
_AUXILIARY = re.compile(r"\b(?:gameplay|геймплей|реклама|advertisement|advert|banner|ads?)\b", re.I)


def episode_numbers(path: Path) -> tuple[int | None, int | None]:
    stem = path.stem
    pairs = {(int(season), int(number)) for pattern in (_TAG, _EN, _RU)
             for season, number in pattern.findall(stem)}
    if len(pairs) == 1:
        season, number = next(iter(pairs))
        return season or None, number or None
    if pairs:
        return None, None
    numbers = {int(first or second) for first, second in _EPISODE.findall(stem)}
    if not numbers:
        match = re.fullmatch(r"(\d{1,4})", stem) or _TRAILING.search(stem)
        numbers = {int(match[1])} if match else set()
    return None, (next(iter(numbers)) or None) if len(numbers) == 1 else None


def natural_key(name: str):
    return tuple(int(item) if index % 2 else item.casefold()
                 for index, item in enumerate(re.split(r"(\d+)", name)))


def scan_inputs(paths, *, recursive=False, excluded=(), output: Path | None = None) -> list[Path]:
    ignored = {os.path.normcase(str(Path(path).resolve())) for path in excluded if path}
    found = {}
    output = output.resolve() if output else None
    for value in paths:
        path = Path(value)
        folder = path.is_dir()
        candidates = (path.rglob("*") if recursive else path.iterdir()) if folder else (path,)
        for candidate in candidates:
            if folder and (_TEMP.search(candidate.stem) or _AUXILIARY.search(candidate.stem.replace("_", " "))
                           or any(part.startswith(".") for part in candidate.relative_to(path).parts)):
                continue
            if candidate.suffix.lower() not in SOURCES or not candidate.is_file():
                continue
            resolved = candidate.resolve()
            key = os.path.normcase(str(resolved))
            if key not in ignored and (not output or not resolved.is_relative_to(output)):
                found.setdefault(key, resolved)
    return sorted(found.values(), key=lambda path: natural_key(str(path)))


@dataclass
class Episode:
    path: str
    number: int | None = None
    season: int | None = None
    id: str = field(default_factory=lambda: uuid4().hex)
    settings: dict = field(default_factory=dict)
    template: Template | None = None
    exclusions: list[Exclusion] = field(default_factory=list)
    candidates: list[Exclusion] = field(default_factory=list)
    source: dict = field(default_factory=dict)
    analysis_key: str = ""
    speech_key: str = ""
    speech: list[dict] = field(default_factory=list)
    parts: dict[str, dict] = field(default_factory=dict)
    plan: dict = field(default_factory=dict)
    status: str = "queued"
    message: str = ""

    def __post_init__(self):
        if not valid_id(self.id) or self.status not in STATES or not isinstance(self.path, str):
            raise StudioError("Повреждена запись серии.")
        if any(value is not None and (type(value) is not int or value < 1) for value in (self.number, self.season)):
            raise StudioError("Номер сезона и серии должен быть положительным.")


@dataclass
class BatchQueue:
    title: str = "Сериал"
    season: int = 1
    output: str = ""
    template: Template | None = None
    episodes: list[Episode] = field(default_factory=list)
    structure: str = "episode"
    folder: str = "{series}/Season_{season:02d}/S{season:02d}E{episode:02d}"
    collision: str = "skip"
    errors: str = "continue"
    retries: int = 1
    strategy: str = "sequential"
    cache: str = ""
    elapsed: float = 0
    id: str = field(default_factory=lambda: uuid4().hex)
    saved: str = ""

    def __post_init__(self):
        if (not valid_id(self.id) or not isinstance(self.title, str) or type(self.season) is not int or self.season < 1
                or self.structure not in {"episode", "season", "custom"}
                or self.collision not in {"skip", "replace", "version", "ask"}
                or self.errors not in {"continue", "stop", "retry", "defer"}
                or self.strategy not in {"sequential", "preload"}
                or type(self.retries) is not int or not 0 <= self.retries <= 5):
            raise StudioError("Недопустимые параметры пакетного проекта.")

    def add(self, paths: list[Path]):
        existing = {os.path.normcase(episode.path) for episode in self.episodes}
        for path in paths:
            resolved = str(path.resolve())
            key = os.path.normcase(resolved)
            if key not in existing:
                season, number = episode_numbers(path)
                self.episodes.append(Episode(resolved, number, season))
                existing.add(key)

    def snapshot(self, template: Template, *, keep_completed=False):
        if self.template is not None and self.template != template:
            for item in self.episodes:
                if keep_completed and item.status in {"done", "warning"}:
                    item.template = deepcopy(item.template or self.template)
                else:
                    item.template = None
                    if item.parts:
                        item.status = "stale"
        self.template = deepcopy(template)

    def sort(self):
        self.episodes.sort(key=lambda item: (item.season or self.season, item.number is None,
                                             item.number or 0, natural_key(Path(item.path).name)))

    def duplicates(self) -> set[tuple[int, int]]:
        seen, duplicate = set(), set()
        for item in self.episodes:
            if item.number is not None:
                key = item.season or self.season, item.number
                if key in seen:
                    duplicate.add(key)
                seen.add(key)
        return duplicate


def save_queue(path: Path, queue: BatchQueue):
    queue.saved = datetime.now(timezone.utc).isoformat()
    write_json(path, {"format": QUEUE_FORMAT, "version": 1, "queue": asdict(queue)})


def load_queue(path: Path) -> BatchQueue:
    try:
        fields = read_json(path, QUEUE_FORMAT)["queue"].copy()
        if fields.get("template") is not None:
            fields["template"] = decode_template(fields["template"], path.parent)
        episodes = []
        for item in fields.pop("episodes"):
            item = item.copy()
            item["path"] = str((path.parent / item["path"]).resolve())
            if item.get("template") is not None:
                item["template"] = decode_template(item["template"], path.parent)
            for key in ("exclusions", "candidates"):
                item[key] = [load_exclusion(value) for value in item.get(key, ())]
            for record in item.get("parts", {}).values():
                if record.get("state") == "encoding":
                    record["state"] = "interrupted"
            if item.get("status") in ACTIVE:
                item["status"] = "interrupted"
            episodes.append(Episode(**item))
        return BatchQueue(episodes=episodes, **fields)
    except (TypeError, ValueError, KeyError, AttributeError, ZeroDivisionError) as error:
        raise StudioError(f"Повреждена очередь {path.name}: {error}") from error
