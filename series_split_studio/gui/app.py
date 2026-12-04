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
    args = parser.parse_args()
    app = QApplication([])
    app.setApplicationName("Series Split Studio")
    app.setOrganizationName("SeriesSplitStudio")
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    data = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation))
    if args.smoke_project:
        data = args.smoke_project.resolve().parent / "app-data"
    data.mkdir(parents=True, exist_ok=True)
    _logging(data)
    settings = QSettings(str(data / "smoke.ini"), QSettings.Format.IniFormat) if args.smoke_project else QSettings()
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
    return app.exec()
