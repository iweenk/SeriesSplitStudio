"""Локальные спектральные отпечатки. Постоянный шаг позволяет искать смещение."""
import hashlib
import json
import tempfile
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import numpy as np

from .errors import StudioError
from .tools import run_tool

VERSION = "spectral-v1"
RATE = 8000
HOP = 800
STEP = Fraction(HOP, RATE)
WINDOW = 2048
BANDS = 30
MIN_TEMPLATE = Fraction(4)
REVIEW_SCORE = .70
STRONG_SCORE = .88

_EDGES = np.geomspace(65, 3900, BANDS + 1)
_BINS = np.searchsorted(np.fft.rfftfreq(WINDOW, 1 / RATE), _EDGES)
_TAPER = np.hanning(WINDOW).astype(np.float32)


@dataclass(frozen=True)
class AudioSource:
    path: Path
    index: int
    duration: Fraction


def audio_source(path: Path, index: int | None = None) -> AudioSource:
    path = path.resolve()
    data = json.loads(run_tool("ffprobe", [
        "-v", "error", "-protocol_whitelist", "file", "-select_streams", "a", "-show_entries",
        "stream=index,duration:format=duration", "-of", "json", str(path),
    ]))
    streams = data.get("streams", [])
    track = next((track for track in streams if index is None or track["index"] == index), None)
    if track is None:
        raise StudioError(f"В файле нет выбранной аудиодорожки: {path.name}")
    try:
        duration = Fraction(data.get("format", {}).get("duration") or track.get("duration", "0"))
    except ValueError as error:
        raise StudioError(f"Неизвестна длительность аудио: {path.name}") from error
    if duration <= 0:
        raise StudioError(f"Пустое аудио: {path.name}")
    return AudioSource(path, track["index"], duration)


def _features(sample_count: int, read_pcm, progress) -> np.ndarray:
    rows = (sample_count + HOP - 1) // HOP
    output = np.empty((rows, BANDS), dtype=np.float32)
    for begin in range(0, rows, 512):
        end = min(begin + 512, rows)
        left = begin * HOP - WINDOW // 2
        right = (end - 1) * HOP + WINDOW // 2
        samples = read_pcm(max(0, left), min(sample_count, right)).astype(np.float32) / 32768
        samples = np.pad(samples, (max(0, -left), max(0, right - sample_count)))
        windows = np.lib.stride_tricks.sliding_window_view(samples, WINDOW)[::HOP]
        powers = np.square(np.abs(np.fft.rfft(windows * _TAPER, axis=1)))
        accumulated = np.pad(np.cumsum(powers, axis=1), ((0, 0), (1, 0)))
        spectrum = (accumulated[:, _BINS[1:]] - accumulated[:, _BINS[:-1]]) / np.diff(_BINS)
        peak = spectrum.max(axis=1, keepdims=True)
        log_bands = np.log(np.maximum(spectrum, np.maximum(peak * 0.0005, 1e-10)))
        log_bands -= log_bands.mean(axis=1, keepdims=True)
        log_bands /= np.maximum(np.linalg.norm(log_bands, axis=1, keepdims=True), 1e-8)
        log_bands[np.max(np.abs(windows), axis=1) < .002] = 0
        output[begin:end] = log_bands
        progress(end, rows)
    return output


def analyse(source: AudioSource, cache: Path, notify=lambda _: None, progress=lambda *_: None) -> np.ndarray:
    stat = source.path.stat()
    key = hashlib.sha256(repr((VERSION, str(source.path), source.index, stat.st_mtime_ns, stat.st_size)).encode()).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    file = cache / f"{key}.npy"
    if file.exists():
        try:
            values = np.load(file, allow_pickle=False)
            if values.ndim == 2 and values.shape[1] == BANDS and values.dtype == np.float32:
                notify("Отпечаток загружен из кэша.")
                return values
        except (ValueError, OSError):
            pass
    with tempfile.TemporaryDirectory(dir=cache) as folder:
        raw = Path(folder) / "audio.pcm"
        notify("Извлекаю аудиодорожку для анализа…")
        run_tool("ffmpeg", ["-v", "error", "-protocol_whitelist", "file", "-i", str(source.path),
                            "-map", f"0:{source.index}", "-vn", "-sn", "-af",
                            f"aresample={RATE}:async=1:first_pts=0", "-ac", "1", "-f", "s16le", str(raw)],
                 report_progress=True)
        sample_count = raw.stat().st_size // 2
        if not sample_count:
            raise StudioError("Аудиодорожка пуста.")
        notify("Вычисляю спектральный отпечаток…")
        with raw.open("rb") as pcm:
            def read_pcm(first, last):
                pcm.seek(first * 2)
                return np.frombuffer(pcm.read((last - first) * 2), dtype="<i2")

            result = _features(sample_count, read_pcm, progress)
        pending = Path(folder) / "features.npy"
        np.save(pending, result, allow_pickle=False)
        pending.replace(file)
    return result


def correlate(signal: np.ndarray, pattern: np.ndarray) -> np.ndarray:
    length = len(signal) + len(pattern) - 1
    fft_size = 1 << (length - 1).bit_length()
    product = np.zeros(fft_size // 2 + 1, dtype=np.complex128)
    for band in range(BANDS):
        product += np.fft.rfft(signal[:, band], fft_size) * np.fft.rfft(pattern[::-1, band], fft_size)
    return np.fft.irfft(product, fft_size)[:length]


def excerpt(features: np.ndarray, start: Fraction, end: Fraction) -> tuple[np.ndarray, Fraction]:
    if start < 0 or end - start < MIN_TEMPLATE or end - start > 600:
        raise StudioError("Длина аудиообразца должна быть от 4 до 600 секунд.")
    first = -(-start // STEP)
    last = -(-end // STEP)
    values = features[first:last]
    if len(values) != last - first:
        raise StudioError("Границы образца выходят за пределы аудиодорожки.")
    if np.mean(np.linalg.norm(values, axis=1) > .5) < .8 or float(np.var(values, axis=0).sum()) < .04:
        raise StudioError("В образце недостаточно меняющегося звука для надёжного поиска.")
    return values, first * STEP - start


@dataclass(frozen=True)
class Match:
    start: Fraction
    end: Fraction
    score: float
    strong: bool


def find_matches(signal: np.ndarray, pattern: np.ndarray, duration: Fraction, offset: Fraction,
                 regions: tuple[tuple[Fraction, Fraction], ...]) -> tuple[Match, ...]:
    size = len(pattern)
    if size < MIN_TEMPLATE // STEP or size > len(signal):
        return ()
    values = correlate(signal, pattern)[size - 1:len(signal)] / size
    previous = np.concatenate(([-np.inf], values[:-1]))
    following = np.concatenate((values[1:], [-np.inf]))
    peaks = np.flatnonzero((values >= REVIEW_SCORE) & (values >= previous) & (values > following))
    matches = []
    used = []
    for index in sorted(peaks, key=lambda i: values[i], reverse=True):
        if any(abs(index - other) < size * .65 for other in used):
            continue
        scores = np.sum(signal[index:index + size] * pattern, axis=1)
        coverage = float(np.mean(scores >= .60))
        if coverage < .78 or min(float(chunk.mean()) for chunk in np.array_split(scores, 4)) < .62:
            continue
        start = max(Fraction(), int(index) * STEP - offset)
        end = start + duration
        if not any(left <= start and end <= right for left, right in regions):
            continue
        score = min(1.0, float(values[index]))
        used.append(index)
        matches.append(Match(start, end, score, score >= STRONG_SCORE and coverage >= .90))
    return tuple(sorted(matches, key=lambda match: match.start))
