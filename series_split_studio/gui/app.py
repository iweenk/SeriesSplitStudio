import argparse
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QSettings, QStandardPaths, QTimer
from PySide6.QtWidgets import QApplication

from .theme import STYLE
from .window import StudioWindow


def _logging(directory):
    logger = logging.getLogger("series_split_studio")
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(directory / "studio.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    if sys.stdout is None or sys.stderr is None:
        # PyInstaller --windowed не предоставляет консольных потоков.
        output = (directory / "runtime.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = output
        if sys.stderr is None:
            sys.stderr = output


def main():
    parser = argparse.ArgumentParser(description="Series Split Studio")
    parser.add_argument("--smoke-project", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--smoke-batch", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--smoke-pause", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    app = QApplication([])
    app.setApplicationName("Series Split Studio")
    app.setOrganizationName("SeriesSplitStudio")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    data = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
    smoke_path = args.smoke_project or args.smoke_batch
    if smoke_path:
        data = smoke_path.resolve().parent / "app-data"
    data.mkdir(parents=True, exist_ok=True)
    _logging(data)
    settings = QSettings(str(data / "smoke.ini"), QSettings.Format.IniFormat) if smoke_path else QSettings()
    window = StudioWindow(settings, data)
    window.show()
    if args.smoke_project:
        def finished(name, success):
            if name == "Открываю проект…" and success and window.export_all_button.isEnabled():
                QTimer.singleShot(0, window.export_all_button.click)
            else:
                window.close()
                app.exit(0 if name == "Экспорт…" and success else 1)

        window.job_completed.connect(finished)
        QTimer.singleShot(0, lambda: window.open_project(args.smoke_project))
        QTimer.singleShot(120_000, lambda: app.exit(2))
    elif args.smoke_batch:
        batch = window.batch

        def verify(name, success):
            if name != "Пакетная очередь…":
                return
            states = [item.status for item in batch.queue.episodes]
            ready = sum(record.get("state") == "ready" for item in batch.queue.episodes for record in item.parts.values())
            completed = all(status in {"done", "warning"} for status in states)
            expected = bool(ready and "paused" in states) if args.smoke_pause else completed and ready > 1
            window.close()
            app.exit(0 if success and expected else 1)

        def pause_after_part(queue):
            if any(record.get("state") == "ready" for item in queue.episodes for record in item.parts.values()):
                batch.pause()

        def begin_batch():
            try:
                batch.open_path(args.smoke_batch)
                window.tabs.setCurrentIndex(window.batch_tab)
                if args.smoke_pause:
                    batch.updated.connect(pause_after_part)
                batch.run_button.click()
                if window.job is None:
                    raise RuntimeError(batch.status.text())
            except Exception:
                logging.getLogger("series_split_studio").exception("Проверка очереди не запустилась")
                window.close()
                app.exit(1)

        window.job_completed.connect(verify)
        QTimer.singleShot(0, begin_batch)
        QTimer.singleShot(120_000, lambda: app.exit(2))
    return app.exec()
