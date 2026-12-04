import argparse
import os
import re
import sys
from fractions import Fraction
from pathlib import Path

from series_split_studio.advertisements import AdvertisementProject, load_advertisements, plan_advertisements
from series_split_studio.errors import StudioError
from series_split_studio.export import ExportOptions, export_part, export_srt, output_paths
from series_split_studio.media import frame_times, probe
from series_split_studio.speech import MODELS, SpeechOptions, device_status, transcribe
from series_split_studio.split import split_parts
from series_split_studio.subtitle_style import SubtitleStyle, paginate_cues
from series_split_studio.subtitles import import_file, import_track


def _duration(value: str) -> Fraction:
    try:
        return Fraction(value)
    except (ValueError, ZeroDivisionError) as error:
        raise argparse.ArgumentTypeError("Укажите продолжительность в секундах.") from error


def _speech_arguments(command: argparse.ArgumentParser) -> None:
    command.add_argument("--model", choices=MODELS, default="turbo", help="Модель распознавания")
    command.add_argument("--model-dir", type=Path, help="Папка локальной модели CTranslate2")
    command.add_argument("--language", default="auto", help="auto, ru, en или другой код Whisper")
    command.add_argument("--device", choices=["auto", "cpu", "cuda"], default="auto")
    command.add_argument("--precision", choices=["auto", "float16", "int8_float16"], default="auto")
    command.add_argument("--no-vad", action="store_true", help="Отключить фильтрацию пауз")
    command.add_argument("--offline", action="store_true", help="Использовать только локальную модель")
    command.add_argument("--subtitle-cache", type=Path, default=Path(".series-split-cache"),
                         help="Каталог кэша проекта и моделей")


def _speech_options(args: argparse.Namespace) -> SpeechOptions:
    language = args.language.lower()
    return SpeechOptions(
        model=args.model, language=None if language == "auto" else language,
        vad=not args.no_vad, device=args.device, precision=args.precision,
        offline=args.offline, model_dir=args.model_dir,
    )


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Series Split Studio · видеодвижок")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("probe", help="Информация о файле").add_argument("main", type=Path)
    commands.add_parser("subtitle-devices", help="Проверить наличие CUDA для распознавания")
    speech = commands.add_parser("transcribe", help="Распознать всю аудиодорожку и сохранить SRT")
    speech.add_argument("main", type=Path, help="Основное видео")
    speech.add_argument("--output", type=Path, required=True, help="Выходной SRT-файл")
    speech.add_argument("--audio-index", type=int, help="Индекс аудиодорожки из команды probe")
    _speech_arguments(speech)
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
    subtitles = export.add_mutually_exclusive_group()
    subtitles.add_argument("--subtitle-file", type=Path, help="Внешние субтитры SRT или ASS")
    subtitles.add_argument("--subtitle-index", type=int, help="Индекс текстовой дорожки из команды probe")
    subtitles.add_argument("--auto-subtitles", action="store_true", help="Распознать звук всей серии")
    export.add_argument("--srt", action="store_true", help="Сохранить отдельные SRT рядом с MP4")
    export.add_argument("--ads", type=Path, help="Конфигурация рекламных вставок в JSON")
    _speech_arguments(export)
    args = parser.parse_args()
    if args.command == "export" and args.srt and not (
        args.subtitle_file is not None or args.subtitle_index is not None or args.auto_subtitles
    ):
        parser.error("--srt требует источник субтитров.")
    return args


def main() -> int:
    args = _arguments()
    try:
        if args.command == "subtitle-devices":
            print(device_status())
            return 0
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

        if args.command == "transcribe":
            target = args.output.expanduser().absolute()
            if target.suffix.lower() != ".srt":
                raise StudioError("Укажите выходной файл с расширением .srt.")
            if os.path.lexists(target):
                raise StudioError(f"Файл уже существует: {target}")
            transcript = transcribe(source, args.audio_index, args.subtitle_cache, _speech_options(args))
            export_srt(transcript.cues, target)
            print(f"Сохранено: {target}")
            return 0

        cues = ()
        if args.command == "export":
            lower = probe(args.lower)
            if args.auto_subtitles:
                cues = transcribe(source, args.audio_index, args.subtitle_cache, _speech_options(args)).cues
            elif args.subtitle_file is not None:
                cues = import_file(args.subtitle_file)
            elif args.subtitle_index is not None:
                cues = import_track(source, args.subtitle_index)

        parts = split_parts(frame_times(source), count=args.count, seconds=args.seconds,
                            spread_remainder=args.spread_remainder)
        if args.command == "plan":
            for part in parts:
                print(f"{part.number:03d}  {float(part.start):.6f}–{float(part.end):.6f} с")
            return 0

        project = load_advertisements(args.ads) if args.ads is not None else AdvertisementProject()
        ad_plans = plan_advertisements(parts, args.fps, project)
        if args.part:
            requested = set(args.part)
            if not requested.issubset({part.number for part in parts}):
                raise StudioError("Выбран номер части, которой нет в плане.")
            parts = [part for part in parts if part.number in requested]
        default_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", source.path.stem).strip(" .")
        paths = output_paths(args.output.expanduser().resolve(),
                             args.name if args.name is not None else (default_name or "Series"), parts)
        options = ExportOptions(args.height * 9 // 16, args.height, args.fps, args.audio_index)
        styled_cues = paginate_cues(cues, options.width, SubtitleStyle()) if project.ads else ()
        if args.srt:
            for path in paths:
                sidecar = path.with_suffix(".srt")
                if os.path.lexists(sidecar):
                    raise StudioError(f"Файл уже существует: {sidecar}")
        for part, path in zip(parts, paths):
            print(f"Кодирование части {part.number} (CPU)…", flush=True)
            ad_plan = ad_plans[part.number]
            local_cues = ad_plan.map_subtitles(styled_cues if ad_plan.placements else cues)
            export_part(source, lower, part, path, options, cues=local_cues, ad_plan=ad_plan)
            if args.srt:
                export_srt(local_cues, path.with_suffix(".srt"))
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
