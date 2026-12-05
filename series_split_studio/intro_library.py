"""Переносимая локальная библиотека аудиообразцов, без копий исходников."""
import base64
import binascii
import json
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from uuid import uuid4

import numpy as np

from .errors import StudioError
from .fingerprints import BANDS, MIN_TEMPLATE, STEP, VERSION, excerpt


@dataclass(frozen=True)
class Sample:
    name: str
    category: str
    start: Fraction
    end: Fraction
    source: str
    features: str
    offset: Fraction
    notes: str = ""
    created: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    id: str = field(default_factory=lambda: uuid4().hex)
    enabled: bool = True
    algorithm: str = VERSION

    @property
    def duration(self):
        return self.end - self.start

    def matrix(self) -> np.ndarray:
        if (self.algorithm != VERSION or self.category not in {"op", "ed"}
                or not MIN_TEMPLATE <= self.duration <= 600 or not 0 <= self.offset < STEP
                or type(self.enabled) is not bool):
            raise StudioError("Несовместимый или неверный образец заставки.")
        try:
            expected_rows = -(-(self.duration - self.offset) // STEP)
            raw = base64.b64decode(self.features, validate=True)
            if len(raw) != expected_rows * BANDS:
                raise ValueError()
            matrix = np.frombuffer(raw, dtype=np.int8).reshape(-1, BANDS).astype(np.float32) / 127
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            return matrix / np.maximum(norms, 1e-8)
        except (ValueError, TypeError, binascii.Error) as error:
            raise StudioError("Повреждён аудиоотпечаток образца.") from error


def make_sample(name, category, start, end, source, feature, notes="") -> Sample:
    if category not in {"op", "ed"} or not name.strip():
        raise StudioError("Укажите название образца и категорию OP или ED.")
    values, offset = excerpt(feature, start, end)
    fingerprints = base64.b64encode(np.rint(values * 127).astype(np.int8).tobytes()).decode("ascii")
    return Sample(name.strip(), category, start, end, str(source), fingerprints, offset, notes=notes)


@dataclass
class Library:
    series: str
    season: int
    samples: list[Sample] = field(default_factory=list)
    id: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self):
        if (not isinstance(self.series, str) or not self.series.strip() or type(self.season) is not int
                or self.season < 1 or len(self.id) != 32 or any(ch not in "0123456789abcdef" for ch in self.id)):
            raise StudioError("Укажите название сериала и положительный номер сезона.")


def save_library(path: Path, library: Library) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            pending = Path(folder) / "library.json"
            pending.write_text(json.dumps({"version": 1, **asdict(library)}, ensure_ascii=False, default=str),
                               encoding="utf-8")
            pending.replace(path)
    except OSError as error:
        raise StudioError(f"Не удалось сохранить библиотеку: {error}") from error


def load_library(path: Path, *, new_id=False) -> Library:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if data.pop("version") != 1:
            raise ValueError("неизвестная версия библиотеки")
        samples = []
        for item in data.pop("samples"):
            for name in ("start", "end", "offset"):
                item[name] = Fraction(item[name])
            sample = Sample(**item)
            sample.matrix()
            samples.append(sample)
        library = Library(samples=samples, **data)
        return replace(library, id=uuid4().hex) if new_id else library
    except (OSError, ValueError, TypeError, LookupError, AttributeError, ZeroDivisionError, OverflowError) as error:
        raise StudioError(f"Не удалось открыть библиотеку: {error}") from error
