"""Выполняет анализ и FFmpeg вне потока событий Qt."""
import logging
from pathlib import Path
from threading import Event

from PySide6.QtCore import QThread, Signal

from ..tools import Cancelled, ToolControl, ffmpeg_folder, tool_control

LOGGER = logging.getLogger("series_split_studio")


class Job(QThread):
    message = Signal(str)
    update_progress = Signal(int, str)
    part_state = Signal(int, str)

    def __init__(self, action, tools_path: str, parent=None):
        super().__init__(parent)
        self.action = action
        self.tools_path = Path(tools_path).expanduser().resolve() if tools_path else None
        self.cancelled = Event()
        self.result = None
        self.error = None
        self.part_seconds = 0.0
        self.part_index = 0
        self.total_parts = 1

    def notify(self, message):
        if self.cancelled.is_set():
            raise Cancelled()
        LOGGER.info(message)
        self.message.emit(message)

    def encoding(self, index: int, total: int, seconds: float):
        self.part_index = index
        self.total_parts = total
        self.part_seconds = seconds

    def metrics(self, metrics):
        try:
            elapsed = int(metrics.get("out_time_us", 0)) / 1_000_000
        except ValueError:
            return
        fraction = min(1.0, max(0.0, elapsed / self.part_seconds)) if self.part_seconds else 0
        progress = int(100 * (self.part_index + fraction) / self.total_parts)
        self.update_progress.emit(progress, metrics.get("speed", ""))

    def run(self):
        token = tool_control.set(ToolControl(self.cancelled, self.metrics))
        folder = ffmpeg_folder.set(self.tools_path)
        try:
            self.result = self.action(self)
        except Cancelled as error:
            self.error = str(error)
        except Exception as error:
            self.error = str(error)
            LOGGER.exception("Ошибка фоновой операции")
        finally:
            ffmpeg_folder.reset(folder)
            tool_control.reset(token)
