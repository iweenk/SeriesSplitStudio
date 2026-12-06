"""Переносимые шаблоны, не привязанные к разметке отдельной серии."""
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from uuid import uuid4

from ..advertisements import Advertisement, advertisement_from_mapping
from ..errors import StudioError
from ..gui.project import Project
from .storage import read_json, write_json

TEMPLATE_FORMAT = "sss-montage"
EXCLUDED = {"audio", "output", "name", "ffmpeg", "intro_method", "intro_auto"}


def valid_id(value) -> bool:
    return isinstance(value, str) and len(value) == 32 and all(ch in "0123456789abcdef" for ch in value)


@dataclass
class Template:
    name: str
    lower: str = ""
    controls: dict = field(default_factory=dict)
    ads: tuple[Advertisement, ...] = ()
    policy: str = "manual"
    short_ads: str = "review"
    subtitle_source: str = "speech"
    filename: str = "{series}_S{season:02d}E{episode:02d}_Part_{part:03d}"
    id: str = field(default_factory=lambda: uuid4().hex)
    revision: int = 1

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name.strip() or not valid_id(self.id):
            raise StudioError("У шаблона должно быть название и корректный идентификатор.")
        if (self.policy not in {"manual", "confident", "safe"} or self.short_ads not in {"review", "skip", "move"}
                or self.subtitle_source not in {"speech", "embedded", "external", "off"}
                or not isinstance(self.controls, dict) or type(self.revision) is not int or self.revision < 1):
            raise StudioError("Недопустимые параметры шаблона.")
        self.controls = deepcopy({key: value for key, value in self.controls.items() if key not in EXCLUDED})

    @classmethod
    def from_project(cls, name: str, project: Project):
        return cls(name, project.lower, project.controls, tuple(project.ads))

    def copy_as(self, name: str):
        return replace(self, name=name, id=uuid4().hex, revision=1)


def decode_template(data: dict, directory: Path) -> Template:
    fields = data.copy()
    fields["ads"] = tuple(advertisement_from_mapping(ad, directory) for ad in fields.get("ads", ()))
    if fields.get("lower"):
        fields["lower"] = str((directory / fields["lower"]).resolve())
    return Template(**fields)


def save_template(path: Path, template: Template) -> None:
    write_json(path, {"format": TEMPLATE_FORMAT, "version": 1, "template": asdict(template)})


def load_template(path: Path) -> Template:
    try:
        return decode_template(read_json(path, TEMPLATE_FORMAT)["template"], path.parent)
    except (TypeError, ValueError, KeyError) as error:
        raise StudioError(f"Повреждён шаблон {path.name}: {error}") from error


class Templates:
    def __init__(self, directory: Path):
        self.directory = directory

    def list(self) -> list[Template]:
        templates = []
        for path in self.directory.glob("*.json"):
            try:
                templates.append(load_template(path))
            except StudioError:
                # Один повреждённый шаблон не блокирует остальные.
                continue
        return sorted(templates, key=lambda item: (item.name.casefold(), item.id))

    def save(self, template: Template):
        save_template(self.directory / f"{template.id}.json", template)

    def remove(self, template: Template):
        (self.directory / f"{template.id}.json").unlink(missing_ok=True)
