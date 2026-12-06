"""Проверки доступности NVIDIA и реальные локальные пробы."""
import ctypes
import os
import sys
import tempfile
import time
from ctypes.util import find_library
from dataclasses import replace
from fractions import Fraction
from importlib.metadata import version
from pathlib import Path

from .errors import StudioError
from .export import ExportOptions, _encoding, export_part
from .speech import SpeechOptions, _dependencies, _recognize, detect_cuda
from .tools import Cancelled, run_tool


def _attempt(operation):
    try:
        return operation()
    except Cancelled:
        raise
    except (StudioError, OSError, ValueError, RuntimeError) as error:
        return str(error)


def _runtime(name, windows, linux):
    try:
        ctypes.CDLL(windows if os.name == "nt" else find_library(name) or linux)
        return "загружена"
    except OSError as error:
        return str(error)


def available_ram():
    if os.name == "nt":
        class Memory(ctypes.Structure):
            _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                (name, ctypes.c_ulonglong) for name in ("total", "available", "total_page", "available_page",
                                                       "total_virtual", "available_virtual", "extended")]
        status = Memory()
        status.length = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.available
    elif sys.platform.startswith("linux"):
        try:
            values = Path("/proc/meminfo").read_text().splitlines()
            available = next(line for line in values if line.startswith("MemAvailable:"))
            return int(available.split()[1]) * 1024
        except (OSError, StopIteration, ValueError):
            pass
    return None


def dependencies_report():
    return {
        "Компоненты": {name: _attempt(lambda: version(name)) for name in ("faster-whisper", "ctranslate2", "av")},
        "Видеокарта, VRAM (МиБ), свободно (МиБ), драйвер": _attempt(lambda: run_tool("nvidia-smi", [
            "--query-gpu=name,memory.total,memory.free,driver_version", "--format=csv,noheader,nounits"]).strip()),
        "CTranslate2 CUDA": _attempt(lambda: detect_cuda(_dependencies()[0])[1]),
        "cuBLAS CUDA 12": _runtime("cublas", "cublas64_12.dll", "libcublas.so.12"),
        "cuDNN 9": _runtime("cudnn", "cudnn64_9.dll", "libcudnn.so.9"),
        "Свободная RAM, байт": available_ram(),
        "FFmpeg": _attempt(lambda: run_tool("ffmpeg", ["-version"]).splitlines()[0]),
        "Параметры NVENC": _attempt(lambda: " ".join(
            line.strip() for line in run_tool("ffmpeg", ["-hide_banner", "-h", "encoder=h264_nvenc"]).splitlines()
            if "p4 " in line or "delay " in line or "-cq " in line) or "Кодировщик или параметры не найдены."),
    }


def encode_probe(cache: Path, encoder="h264_nvenc", *, quality="standard"):
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        output = Path(folder) / "probe.mp4"
        options = ExportOptions(width=360, height=640, quality=quality, encoder=encoder)
        start = time.monotonic()
        run_tool("ffmpeg", ["-v", "error", "-f", "lavfi", "-i", "testsrc2=s=360x640:r=30:d=2",
                            *_encoding(options), "-pix_fmt", "yuv420p", str(output)])
        if output.stat().st_size <= 1024:
            raise StudioError("Пробное кодирование не создало читаемый MP4.")
        return {"encoder": encoder, "quality": quality, "media_seconds": 2,
                "seconds": round(time.monotonic() - start, 3), "bytes": output.stat().st_size}


def benchmark_part(cache, main, lower, plan, options, style, cues, encoder):
    cache.mkdir(parents=True, exist_ok=True)
    duration = Fraction(plan.frames, plan.fps)
    position = (max(Fraction(), Fraction(plan.placements[0].start, plan.fps) - 1)
                if plan.placements else Fraction())
    length = min(Fraction(8), duration - position)
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        output = Path(folder) / "benchmark.mp4"
        start = time.monotonic()
        export_part(main, lower, plan.part, output, replace(options, encoder=encoder), style=style,
                    cues=cues, ad_plan=plan, window=(position, length))
        return {"encoder": encoder, "quality": options.quality, "resolution": [options.width, options.height],
                "media_seconds": float(length), "position": float(position),
                "seconds": round(time.monotonic() - start, 3), "bytes": output.stat().st_size}


def speech_probe(source: Path, cache: Path, model: Path, *, device="cuda", alias="turbo",
                 precision="auto", notify=lambda _: None):
    if not all((model / name).is_file() for name in ("model.bin", "config.json", "tokenizer.json")):
        raise StudioError("Для теста нужна готовая локальная модель CTranslate2. Проверка не завершена.")
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        wav = Path(folder) / "speech.wav"
        run_tool("ffmpeg", ["-v", "error", "-protocol_whitelist", "file", "-i", str(source),
                            "-t", "8", "-map", "0:a:0", "-ar", "16000", "-ac", "1", str(wav)])
        import wave

        with wave.open(str(wav), "rb") as file:
            length = file.getnframes() / file.getframerate()
        start = time.monotonic()
        result = _recognize(wav, SpeechOptions(model=alias, device=device, precision=precision,
                                             offline=True, model_dir=model), cache, notify)
        if not result.cues:
            raise StudioError("В отрывке не распознана речь. Выберите запись с речью в первых 8 секундах.")
        return {"device": device, "model": alias, "precision": precision, "media_seconds": length,
                "seconds": round(time.monotonic() - start, 3), "cues": len(result.cues)}
