import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread

from .errors import StudioError


class Cancelled(StudioError):
    def __init__(self):
        super().__init__("Обработка отменена.")


@dataclass
class ToolControl:
    cancelled: Event
    progress: Callable[[dict[str, str]], None] = lambda _: None


tool_control: ContextVar[ToolControl | None] = ContextVar("tool_control", default=None)
ffmpeg_folder: ContextVar[Path | None] = ContextVar("ffmpeg_folder", default=None)


def executable(name: str) -> str:
    folder = ffmpeg_folder.get()
    suffix = ".exe" if os.name == "nt" else ""
    if folder is not None:
        candidate = folder / f"{name}{suffix}"
        if candidate.is_file():
            return str(candidate)
        raise StudioError(f"В выбранной папке нет {candidate.name}: {folder}")
    path = shutil.which(name)
    if path is None:
        raise StudioError(f"Не найден {name}. Выберите папку FFmpeg в настройках или добавьте её в PATH.")
    return path


def _process_options(cwd: Path | None) -> dict:
    environment = None
    if getattr(sys, "frozen", False) and sys.platform.startswith("linux"):
        environment = os.environ.copy()
        original = environment.pop("LD_LIBRARY_PATH_ORIG", None)
        if original is None:
            environment.pop("LD_LIBRARY_PATH", None)
        else:
            environment["LD_LIBRARY_PATH"] = original
    return dict(stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace", env=environment,
                cwd=cwd, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)


def _stop_process(process) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        # ffmpeg.exe может быть запускателем Chocolatey, который наследует канал дочернему процессу.
        try:
            taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
            subprocess.run([str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW, timeout=5, check=False)
        except (OSError, KeyError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()



def _stream(command: list[str], options: dict, control: ToolControl) -> tuple[int, str]:
    updates: queue.SimpleQueue[str | None] = queue.SimpleQueue()

    def read_lines(stream):
        try:
            for line in stream:
                updates.put(line)
        finally:
            updates.put(None)

    with tempfile.TemporaryFile(mode="w+b") as errors:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors, **options) as process:
            reader = Thread(target=read_lines, args=(process.stdout,), daemon=True)
            reader.start()
            metrics = {}
            try:
                while True:
                    if control.cancelled.is_set():
                        raise Cancelled()
                    try:
                        line = updates.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if line is None:
                        while process.poll() is None:
                            if control.cancelled.wait(0.1):
                                raise Cancelled()
                        break
                    key, separator, value = line.strip().partition("=")
                    if separator:
                        metrics[key] = value
                    if key == "progress":
                        control.progress(metrics)
                        metrics = {}
            finally:
                _stop_process(process)
                reader.join()
            errors.seek(0)
            return process.returncode, errors.read().decode("utf-8", errors="replace")


def run_tool(name: str, arguments: Sequence[str], *, cwd: Path | None = None,
             report_progress: bool = False) -> str:
    control = tool_control.get()
    if control and control.cancelled.is_set():
        raise Cancelled()
    command = [executable(name), *arguments]
    options = _process_options(cwd)
    if control and os.name != "nt":
        options["start_new_session"] = True
    try:
        if control and report_progress:
            code, stderr = _stream([command[0], "-progress", "pipe:1", "-stats_period", "0.3", *command[1:]],
                                   options, control)
            stdout = ""
        elif control:
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as process:
                try:
                    while True:
                        if control.cancelled.is_set():
                            raise Cancelled()
                        try:
                            stdout, stderr = process.communicate(timeout=0.2)
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    if process.poll() is None:
                        _stop_process(process)
                        process.communicate()
                code = process.returncode
        else:
            result = subprocess.run(command, capture_output=True, check=False, **options)
            code, stdout, stderr = result.returncode, result.stdout, result.stderr
    except OSError as error:
        raise StudioError(f"Не удалось запустить {name}: {error}") from error
    if control and control.cancelled.is_set():
        raise Cancelled()
    if code:
        raise StudioError(f"Ошибка {name}: {stderr.strip() or f'код завершения {code}'}")
    return stdout
