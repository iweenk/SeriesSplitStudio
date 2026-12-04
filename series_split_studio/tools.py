import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from .errors import StudioError


def executable(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise StudioError(f"Не найден {name}. Установите FFmpeg и добавьте его папку bin в PATH.")
    return path


def run_tool(name: str, arguments: Sequence[str], *, cwd: Path | None = None) -> str:
    environment = None
    if getattr(sys, "frozen", False) and sys.platform.startswith("linux"):
        # FFmpeg — внешний бинарник и должен видеть системные библиотеки.
        environment = os.environ.copy()
        original = environment.pop("LD_LIBRARY_PATH_ORIG", None)
        if original is None:
            environment.pop("LD_LIBRARY_PATH", None)
        else:
            environment["LD_LIBRARY_PATH"] = original
    try:
        result = subprocess.run(
            [executable(name), *arguments],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            env=environment,
            cwd=cwd,
        )
    except OSError as error:
        raise StudioError(f"Не удалось запустить {name}: {error}") from error
    if result.returncode:
        message = result.stderr.strip() or f"код завершения {result.returncode}"
        raise StudioError(f"Ошибка {name}: {message}")
    return result.stdout
