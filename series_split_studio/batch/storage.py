"""Атомарные снимки и идентичность материалов очереди."""
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

from ..errors import StudioError


@contextmanager
def queue_lock(path: Path):
    """Одна программа сохраняет очередь за раз. ОС снимает блокировку после сбоя."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as file:
        try:
            if os.name == "nt":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise StudioError(f"Очередь уже используется другой копией приложения: {path.name}") from error
        yield


def read_json(path: Path, kind: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if data.get("format") != kind or data.get("version") != 1:
            raise ValueError("неподдерживаемый формат или версия")
        return data
    except (OSError, ValueError, AttributeError) as error:
        raise StudioError(f"Не удалось прочитать {path.name}: {error}") from error


def write_json(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".sss-state-", dir=path.parent) as work:
            pending = Path(work) / "snapshot.json"
            with pending.open("w", encoding="utf-8") as file:
                json.dump(data, file, ensure_ascii=False, indent=2, default=str)
                file.flush()
                os.fsync(file.fileno())
            pending.replace(path)
    except OSError as error:
        raise StudioError(f"Не удалось сохранить {path}: {error}") from error


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def identity(path: Path) -> dict:
    path = path.resolve(strict=True)
    if not path.is_file():
        raise StudioError(f"Ожидался файл: {path}")
    info = path.stat()
    return {"path": str(path), "size": info.st_size, "mtime": info.st_mtime_ns,
            "ctime": info.st_ctime_ns, "inode": info.st_ino}


def file_digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()
