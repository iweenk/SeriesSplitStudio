"""Локальное распознавание всей аудиодорожки и кэш проекта."""
import hashlib
import json
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path

from .errors import StudioError
from .exclusions import remap_cut_cues
from .media import Media, select_audio
from .story_filters import seconds, source_input
from .subtitles import Cue, TimelineSpan, Word
from .tools import run_tool

MODELS = ("turbo", "large-v3", "medium", "small")
CACHE_SCHEMA = 1
BACKEND_VERSION = "faster-whisper-1.2.1/ctranslate2-4.7.1/av-16.1.0"
Notify = Callable[[str], None]


@dataclass(frozen=True)
class SpeechOptions:
    model: str = "turbo"
    language: str | None = None
    vad: bool = True
    device: str = "auto"
    precision: str = "auto"
    offline: bool = False
    model_dir: Path | None = None

    def __post_init__(self) -> None:
        if self.model not in MODELS:
            raise StudioError("Выберите модель turbo, large-v3, medium или small.")
        if self.device not in {"auto", "cpu", "cuda"}:
            raise StudioError("Выберите устройство auto, cpu или cuda.")
        if self.precision not in {"auto", "float16", "int8_float16"}:
            raise StudioError("Выберите точность auto, float16 или int8_float16.")
        if self.device == "cpu" and self.precision != "auto":
            raise StudioError("Режим CPU использует int8. Укажите --precision auto.")


@dataclass(frozen=True)
class Transcript:
    language: str
    cues: tuple[Cue, ...]
    unaligned: int = 0
    cleaned: bool = False


def extract_audio(media: Media, index: int, output: Path) -> None:
    select_audio(media, index)
    # Отсчёт идёт от начала контейнера, в том числе если звук начинается позже видео.
    run_tool("ffmpeg", [
        "-v", "error", "-nostdin", "-xerror", "-n", "-abort_on", "empty_output_stream",
        "-protocol_whitelist", "file", "-i", str(media.path), "-map", f"0:{index}",
        "-af", "aresample=16000:async=1:first_pts=0", "-ac", "1",
        "-c:a", "pcm_s16le", "-f", "wav", str(output.resolve()),
    ])


def extract_story_audio(media: Media, index: int, output: Path, spans: tuple[TimelineSpan, ...]) -> None:
    inputs = []
    filters = []
    labels = []
    previous = 0
    for span in spans:
        length = span.end - span.start
        boundary = round(16000 * (span.output_start + length))
        size = boundary - previous
        previous = boundary
        if size <= 0:
            continue
        label = f"[speech{len(labels)}]"
        filters.append(f"[{len(labels)}:{index}]aresample=16000:async=1:first_pts=0,"
                       f"aformat=channel_layouts=mono,atrim=end={seconds(length)},apad,"
                       f"atrim=end_sample={size},asetpts=PTS-STARTPTS{label}")
        labels.append(label)
        inputs.extend(source_input(media, span.start))
    if not labels:
        raise StudioError("Не осталось звука для распознавания.")
    filters.append(f"{''.join(labels)}concat=n={len(labels)}:v=0:a=1[audio]")
    run_tool("ffmpeg", ["-v", "error", "-nostdin", "-xerror", "-n", *inputs,
                        "-filter_complex", ";".join(filters), "-map", "[audio]", "-c:a", "pcm_s16le", str(output)])


def _dependencies():
    try:
        import ctranslate2
        from faster_whisper import WhisperModel, download_model
    except (ImportError, OSError) as error:
        raise StudioError("Не удалось загрузить Faster-Whisper. Запустите setup.ps1 или установите "
                          f"requirements.txt. Подробности: {error}") from error
    return ctranslate2, WhisperModel, download_model


def detect_cuda(backend) -> tuple[frozenset[str], str]:
    try:
        if not backend.get_cuda_device_count():
            return frozenset(), "CTranslate2 не обнаружил устройство CUDA."
        types = frozenset(backend.get_supported_compute_types("cuda", device_index=0))
        supported = types.intersection({"float16", "int8_float16"})
        if supported:
            return supported, "CUDA обнаружена. " + ", ".join(sorted(supported))
        return frozenset(), "Устройство CUDA не поддерживает float16 и int8_float16."
    except (RuntimeError, ValueError, OSError) as error:
        return frozenset(), f"Диагностика CUDA: {error}"


def device_status() -> str:
    backend, _, _ = _dependencies()
    _, status = detect_cuda(backend)
    return status


def _attempts(options: SpeechOptions, backend, notify: Notify) -> list[tuple[str, str]]:
    if options.device == "cpu":
        return [("cpu", "int8")]
    supported, status = detect_cuda(backend)
    notify(status)
    preferred = ("float16", "int8_float16") if options.precision == "auto" else (options.precision,)
    attempts = [("cuda", precision) for precision in preferred if precision in supported]
    if options.device == "auto":
        attempts.append(("cpu", "int8"))
    elif not attempts:
        raise StudioError(f"CUDA недоступна с выбранной точностью. {status} "
                          "На Windows проверьте драйвер, cuBLAS для CUDA 12 и cuDNN 9, "
                          "или запустите с --device cpu.")
    return attempts


def _decode(factory, model_path: str, wav: Path, options: SpeechOptions,
            device: str, precision: str, notify: Notify) -> Transcript:
    model = factory(model_path, device=device, compute_type=precision, cpu_threads=4,
                    local_files_only=True)
    stream, info = model.transcribe(str(wav), language=options.language,
                                    word_timestamps=True, vad_filter=options.vad)
    notify(f"Язык распознавания: {info.language}.")
    cues = []
    reported = 0
    for segment in stream:
        start, end = Fraction(str(segment.start)), Fraction(str(segment.end))
        text = segment.text.strip()
        if start < end and text:
            words = tuple(
                Word(Fraction(str(word.start)), Fraction(str(word.end)), word.word)
                for word in (segment.words or ()) if word.start < word.end
            )
            cues.append(Cue(start, end, text, words))
        if info.duration:
            percentage = int(100 * min(float(end), info.duration) / info.duration)
            if percentage >= reported + 10:
                notify(f"Обработаны фразы до позиции {percentage}% аудиодорожки.")
                reported = percentage
    return Transcript(info.language, tuple(cues))


def _gpu_issue(message: str) -> bool:
    message = message.lower()
    return any(indicator in message for indicator in (
        "cuda", "cublas", "cudnn", "out of memory", "bad_alloc", "allocation failed",
        "device busy", "cannot allocate", "not enough memory",
    ))


def _recognize(wav: Path, options: SpeechOptions, cache: Path, notify: Notify) -> Transcript:
    backend, factory, download = _dependencies()
    attempts = _attempts(options, backend, notify)
    if options.model_dir is not None:
        model_path = str(options.model_dir.expanduser().resolve())
    else:
        from huggingface_hub.errors import LocalEntryNotFoundError

        download_args = {"cache_dir": str(cache / "models")}
        try:
            try:
                model_path = download(options.model, local_files_only=True, **download_args)
                cached_files = all((Path(model_path) / name).is_file()
                                   for name in ("model.bin", "config.json", "tokenizer.json"))
                if not cached_files:
                    raise LocalEntryNotFoundError("Кэш модели неполный.")
                notify(f"Использую локальную модель {options.model}.")
            except LocalEntryNotFoundError:
                if options.offline:
                    raise
                notify(f"Загружаю модель {options.model} с Hugging Face.")
                model_path = download(options.model, local_files_only=False, **download_args)
        except Exception as error:
            raise StudioError(f"Не удалось получить модель {options.model}. При первом запуске "
                              "разрешите доступ к Hugging Face или укажите --model-dir с готовой "
                              f"моделью CTranslate2. Подробности: {error}") from error
    gpu_failure = ""
    for device, precision in attempts:
        notify(f"Распознавание всей дорожки: {device.upper()}, {precision}.")
        try:
            return _decode(factory, model_path, wav, options, device, precision, notify)
        except (RuntimeError, OSError, ValueError, MemoryError) as error:
            detail = str(error) or type(error).__name__
            if device == "cpu" or not (_gpu_issue(detail) or isinstance(error, MemoryError)):
                raise StudioError(f"Не удалось распознать речь ({device.upper()}): {detail}") from error
            gpu_failure = detail
        # Здесь traceback и экземпляр неудавшейся модели уже освобождены.
        notify(f"Режим CUDA {precision} завершился ошибкой: {gpu_failure}")
    raise StudioError("Не удалось выполнить распознавание на GPU. При нехватке видеопамяти "
                      "выберите --model small, --precision int8_float16 или --device cpu. "
                      f"Подробности: {gpu_failure}")


def _file_signature(path: Path) -> tuple[str, int, int]:
    stat = path.stat()
    return str(path), stat.st_size, stat.st_mtime_ns


def _cache_key(media: Media, audio: int, options: SpeechOptions) -> str:
    if options.model_dir is None:
        model = options.model
    else:
        folder = options.model_dir.expanduser().resolve()
        model = [_file_signature(path) for path in sorted(folder.iterdir()) if path.is_file()]
        if not (folder / "model.bin").is_file() or not (folder / "tokenizer.json").is_file():
            raise StudioError("В папке модели CTranslate2 нужны model.bin и tokenizer.json.")
    settings = (CACHE_SCHEMA, BACKEND_VERSION, _file_signature(media.path),
                audio, model, options.language, options.vad)
    return hashlib.sha256(json.dumps(settings).encode("utf-8")).hexdigest()


def _read_cache(path: Path) -> Transcript | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["schema"] != CACHE_SCHEMA:
            return None
        cues = tuple(
            Cue(Fraction(cue["start"]), Fraction(cue["end"]), cue["text"], tuple(
                Word(Fraction(word["start"]), Fraction(word["end"]), word["text"])
                for word in cue["words"]
            )) for cue in data["cues"]
        )
        return Transcript(data["language"], cues, data.get("unaligned", 0), data.get("cleaned", False))
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, ZeroDivisionError):
        return None


def transcribe(media: Media, audio_index: int | None, cache: Path, options: SpeechOptions,
               notify: Notify = print, *, spans: tuple[TimelineSpan, ...] = ()) -> Transcript:
    index = select_audio(media, audio_index)
    if index is None:
        raise StudioError("В основном видео нет аудиодорожки для распознавания.")
    cache = cache.expanduser().resolve()
    try:
        key = _cache_key(media, index, options)
        path = cache / f"{key}.json"
        cached = _read_cache(path)
        if cached is not None:
            notify("Использую сохранённое распознавание из кэша проекта.")
            return cached
        if spans:
            span_key = hashlib.sha256(repr((key, spans)).encode("utf-8")).hexdigest()
            path = cache / f"{span_key}.json"
            cached = _read_cache(path)
            if cached is not None:
                notify("Использую кэш распознавания выбранных сюжетных участков.")
                return cached
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="speech-", dir=cache) as work:
            wav = Path(work) / "dialogue.wav"
            if spans:
                notify(f"Извлекаю звук сохранённых сюжетных участков · дорожка {index}.")
                extract_story_audio(media, index, wav, spans)
            else:
                notify(f"Извлекаю всю аудиодорожку {index}.")
                extract_audio(media, index, wav)
            result = _recognize(wav, options, cache, notify)
            if spans:
                inverse = tuple(TimelineSpan(span.output_start, span.output_start + span.end - span.start, span.start)
                                for span in spans)
                cues, skipped = remap_cut_cues(result.cues, inverse)
                result = Transcript(result.language, cues, skipped, True)
            if key != _cache_key(media, index, options):
                raise StudioError("Исходник или модель изменились во время распознавания.")
            pending = Path(work) / "transcript.json"
            payload = {"schema": CACHE_SCHEMA, **asdict(result)}
            pending.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
            pending.replace(path)
        return result
    except OSError as error:
        raise StudioError(f"Не удалось обработать файл или сохранить кэш распознавания: {error}") from error
