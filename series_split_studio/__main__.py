import argparse
import re
import sys
from fractions import Fraction
from pathlib import Path

from series_split_studio.errors import StudioError
from series_split_studio.export import ExportOptions, export_part, output_paths
from series_split_studio.media import frame_times, probe
from series_split_studio.split import split_parts


def _duration(value: str) -> Fraction:
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as error:
        raise argparse.ArgumentTypeError("Укажите продолжительность в секундах.") from error


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Series Split Studio · видеодвижок")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("probe", help="Информация о файле").add_argument("main", type=Path)
    plan = commands.add_parser("plan", help="Рассчитать границы частей")
    export = commands.add_parser("export", help="Обработать видео и создать MP4")
    for command in (plan, export):
        command.add_argument("main", type=Path, help="Основное видео")
        split = command.add_mutually_exclusive_group(required=True)
        split.add_argument("--count", type=int, help="Количество равных частей")
        split.add_argument("--seconds", type=_duration, help="Заданная длительность части")
        command.add_argument("--spread-remainder", action="store_true",
                             help="Распределить остаток между всеми частями")
    export.add_argument("lower", type=Path, help="Нижнее видео")
    export.add_argument("--output", type=Path, required=True, help="Папка экспорта")
    export.add_argument("--name", help="Базовое имя выходных файлов")
    export.add_argument("--part", type=int, action="append", help="Номер части, можно указать несколько раз")
    export.add_argument("--audio-index", type=int, help="Индекс аудиодорожки из команды probe")
    export.add_argument("--height", type=int, choices=[1280, 1920], default=1920)
    export.add_argument("--fps", type=int, choices=[24, 25, 30, 60], default=30)
    return parser.parse_args()


def main() -> int:
    args = _arguments()
    try:
        source = probe(args.main)
        if args.command == "probe":
            print(f"{source.path.name}\nДлительность контейнера: {float(source.duration):.3f} с")
            print(f"{source.width} × {source.height}, {source.display_aspect}, {source.codec}")
            rate = f"{float(source.fps):.3f}" if source.fps else "не определена"
            print(f"Частота кадров: {rate}")
            for label, tracks in [("Аудио", source.audio), ("Субтитры", source.subtitles)]:
                print(f"{label}:")
                if not tracks:
                    print("  Дорожек нет")
                for track in tracks:
                    print(f"  {track.index}: {track.codec} {track.language} {track.title}".rstrip())
            return 0

        parts = split_parts(frame_times(source), count=args.count, seconds=args.seconds,
                            spread_remainder=args.spread_remainder)
        if args.command == "plan":
            for part in parts:
                print(f"{part.number:03d}  {float(part.start):.6f}–{float(part.end):.6f} с")
            return 0

        lower = probe(args.lower)
        if args.part:
            requested = set(args.part)
            if not requested.issubset({part.number for part in parts}):
                raise StudioError("Выбран номер части, которой нет в плане.")
            parts = [part for part in parts if part.number in requested]
        default_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", source.path.stem).strip(" .")
        paths = output_paths(args.output.expanduser().resolve(),
                             args.name if args.name is not None else (default_name or "Series"), parts)
        options = ExportOptions(args.height * 9 // 16, args.height, args.fps, args.audio_index)
        for part, path in zip(parts, paths):
            print(f"Кодирование части {part.number} (CPU)…", flush=True)
            export_part(source, lower, part, path, options)
            print(f"Сохранено: {path}", flush=True)
        return 0
    except StudioError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Обработка прервана.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
