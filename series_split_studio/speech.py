"""Локальное распознавание всей аудиодорожки и кэш проекта."""
import hashlib
import json
import logging
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path

from .errors import StudioError
from .media import Media, select_audio
from .subtitles import Cue, Word, log_cues
from .tools import run_tool

MODELS = ("turbo", "large-v3", "medium", "small")
CACHE_SCHEMA = 1
BACKEND_VERSION = "faster-whisper-1.2.1/ctranslate2-4.7.1/av-16.1.0"
Notify = Callable[[str], None]
LOGGER = logging.getLogger(__name__)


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


class SpeechSession:
    """Одна модель на рабочий поток очереди. Модель освобождается при смене режима."""

    def __init__(self):
        self.key = None
        self.model = None

    def clear(self):
        self.key = self.model = None

    def release_cuda(self):
        if self.key and self.key[1] == "cuda":
            self.clear()

    def load(self, factory, path, *, device, compute_type, **kwargs):
        key = (path, device, compute_type)
        if self.key != key:
            self.clear()
            self.model = factory(path, device=device, compute_type=compute_type, **kwargs)
            self.key = key
        return self.model


_session: ContextVar[SpeechSession | None] = ContextVar("speech_session", default=None)


@contextmanager
def speech_session(session):
    token = _session.set(session)
    try:
        yield
    finally:
        session.clear()
        _session.reset(token)


def extract_audio(media: Media, index: int, output: Path) -> None:
    select_audio(media, index)
    # Отсчёт идёт от начала контейнера, в том числе если звук начинается позже видео.
    run_tool("ffmpeg", [
        "-v", "error", "-nostdin", "-xerror", "-n", "-abort_on", "empty_output_stream",
        "-protocol_whitelist", "file", "-i", str(media.path), "-map", f"0:{index}",
        "-af", "aresample=16000:async=1:first_pts=0", "-ac", "1",
        "-c:a", "pcm_s16le", "-f", "wav", str(output.resolve()),
    ])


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
    preferred = ("float16", "int8_float16") if (options.precision == "auto"
                or (options.precision == "float16" and _session.get())) else (options.precision,)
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
    LOGGER.info("Субтитры [Faster-Whisper/VAD] режим=%s язык=%s вход=%.3f с после VAD=%.3f с",
                options.vad, info.language, info.duration, info.duration_after_vad)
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
        else:
            LOGGER.info("Субтитры [Faster-Whisper] %.3f–%.3f с пропущен пустой сегмент или нулевая длительность",
                        float(start), float(end))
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
    session = _session.get()
    for device, precision in attempts:
        if device == "cpu" and options.device == "auto":
            notify("Переход на CPU int8. CUDA недоступна или проверенные режимы завершились ошибкой.")
        notify(f"Распознавание всей дорожки: {device.upper()}, {precision}.")
        try:
            model_factory = (lambda path, **kwargs: session.load(factory, path, **kwargs)) if session else factory
            return _decode(model_factory, model_path, wav, options, device, precision, notify)
        except (RuntimeError, OSError, ValueError, MemoryError) as error:
            if session:
                session.clear()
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
        if data["schema"] != CACHE_SCHEMA or data.get("cleaned", False):
            return None
        cues = tuple(
            Cue(Fraction(cue["start"]), Fraction(cue["end"]), cue["text"], tuple(
                Word(Fraction(word["start"]), Fraction(word["end"]), word["text"])
                for word in cue["words"]
            )) for cue in data["cues"]
        )
        return Transcript(data["language"], cues)
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, ZeroDivisionError):
        return None


def transcribe(media: Media, audio_index: int | None, cache: Path, options: SpeechOptions,
               notify: Notify = print, *, source_identity: str = "") -> Transcript:
    index = select_audio(media, audio_index)
    if index is None:
        raise StudioError("В основном видео нет аудиодорожки для распознавания.")
    cache = cache.expanduser().resolve()
    try:
        key = _cache_key(media, index, options)
        scoped_key = hashlib.sha256(f"batch-v1:{key}:{source_identity}".encode()).hexdigest() if source_identity else key
        path = cache / f"{scoped_key}.json"
        cached = _read_cache(path)
        if cached is not None:
            notify("Использую сохранённое распознавание из кэша проекта.")
            log_cues("кэш → исходник", cached.cues)
            return cached
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="speech-", dir=cache) as work:
            wav = Path(work) / "dialogue.wav"
            # VAD и модель видят непрерывную фонограмму. Результат хранится в исходных PTS.
            LOGGER.info("Субтитры [аудио] исходная дорожка=%d модель=%s VAD=%s",
                        index, options.model, options.vad)
            notify(f"Извлекаю всю аудиодорожку {index}.")
            extract_audio(media, index, wav)
            result = _recognize(wav, options, cache, notify)
            log_cues("Faster-Whisper → исходник", result.cues, words=True)
            if key != _cache_key(media, index, options):
                raise StudioError("Исходник или модель изменились во время распознавания.")
            pending = Path(work) / "transcript.json"
            payload = {"schema": CACHE_SCHEMA, **asdict(result)}
            pending.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
            pending.replace(path)
        return result
    except OSError as error:
        raise StudioError(f"Не удалось обработать файл или сохранить кэш распознавания: {error}") from error
