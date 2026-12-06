import os
import subprocess
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest

from series_split_studio import speech
from series_split_studio.errors import StudioError
from series_split_studio.media import probe
from series_split_studio.speech import SpeechOptions, Transcript, transcribe
from series_split_studio.subtitles import Cue, Word


@pytest.fixture
def input_video(tmp_path):
    source = tmp_path / "Пример.mkv"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=10:d=1.5",
        "-f", "lavfi", "-i", "sine=f=440:r=48000:d=1.5", "-c:v", "ffv1",
        "-c:a", "pcm_s16le", str(source),
    ], check=True, timeout=30)
    return probe(source)


def test_transcript_cache_keeps_words_and_invalidates_changed_vad(input_video, tmp_path, monkeypatch):
    calls = []
    expected = Transcript("ru", (Cue(Fraction("0.3"), Fraction("1.2"), "Привет",
                                    (Word(Fraction("0.3"), Fraction("1.2"), " Привет"),)),))

    def recognize(wav, options, cache, notify):
        assert wav.is_file()
        calls.append(options.vad)
        return expected

    monkeypatch.setattr(speech, "_recognize", recognize)
    cache = tmp_path / "Кэш"
    messages = []
    assert transcribe(input_video, None, cache, SpeechOptions(vad=True), messages.append) == expected
    assert transcribe(input_video, 1, cache, SpeechOptions(vad=True), messages.append) == expected
    assert any("из кэша проекта" in message for message in messages)
    assert transcribe(input_video, 1, cache, SpeechOptions(vad=False), messages.append) == expected
    assert calls == [True, False]
    assert len(list(cache.glob("*.json"))) == 2


def test_cuda_absence_has_cpu_fallback_and_explains_manual_error(monkeypatch, tmp_path):
    backend = SimpleNamespace(get_cuda_device_count=lambda: 0)
    monkeypatch.setattr(speech, "_dependencies", lambda: (backend, None, None))
    observed = []

    def decode(factory, model_path, wav, options, device, precision, notify):
        observed.append((device, precision))
        return Transcript("en", ())

    monkeypatch.setattr(speech, "_decode", decode)
    wav = tmp_path / "speech.wav"
    result = speech._recognize(wav, SpeechOptions(model_dir=tmp_path), tmp_path, lambda _: None)
    assert result.language == "en" and observed == [("cpu", "int8")]
    with pytest.raises(StudioError, match="CUDA недоступна.+устройство CUDA"):
        speech._recognize(wav, SpeechOptions(device="cuda", model_dir=tmp_path), tmp_path, lambda _: None)


def test_cuda_retries_after_oom(monkeypatch, tmp_path):
    backend = SimpleNamespace(get_cuda_device_count=lambda: 1,
                              get_supported_compute_types=lambda *_, **__: {"float16", "int8_float16"})
    monkeypatch.setattr(speech, "_dependencies", lambda: (backend, None, None))
    observed = []

    def decode(factory, model_path, wav, options, device, precision, notify):
        observed.append((device, precision))
        if device == "cuda":
            raise RuntimeError("CUDA out of memory")
        return Transcript("en", ())

    monkeypatch.setattr(speech, "_decode", decode)
    wav = tmp_path / "speech.wav"
    speech._recognize(wav, SpeechOptions(model_dir=tmp_path), tmp_path, lambda _: None)
    assert observed == [("cuda", "float16"), ("cuda", "int8_float16"), ("cpu", "int8")]
    with pytest.raises(StudioError, match="нехватке видеопамяти"):
        speech._recognize(wav, SpeechOptions(device="cuda", model_dir=tmp_path), tmp_path, lambda _: None)


def test_decode_passes_language_vad_and_returns_word_timestamps(tmp_path):
    class Model:
        def __init__(self, path, **kwargs):
            assert kwargs["device"] == "cpu"
            assert kwargs["local_files_only"]

        def transcribe(self, wav, *, language, word_timestamps, vad_filter):
            assert language is None and word_timestamps and vad_filter
            word = SimpleNamespace(start=0.25, end=0.48, word=" Жёлтый")
            segment = SimpleNamespace(start=0.2, end=0.5, text=" Жёлтый ", words=[word])
            return iter([segment]), SimpleNamespace(language="ru", duration=1, duration_after_vad=.4)

    result = speech._decode(Model, "local-model", tmp_path / "audio.wav", SpeechOptions(),
                            "cpu", "int8", lambda _: None)
    assert result == Transcript("ru", (Cue(Fraction("0.2"), Fraction("0.5"), "Жёлтый",
                                           (Word(Fraction("0.25"), Fraction("0.48"), " Жёлтый"),)),))


def test_model_cache_used_without_online_request(monkeypatch, tmp_path):
    backend = SimpleNamespace()
    attempts = []

    def download(alias, *, cache_dir, local_files_only):
        attempts.append(local_files_only)
        return str(tmp_path)

    for name in ("model.bin", "config.json", "tokenizer.json"):
        (tmp_path / name).touch()
    monkeypatch.setattr(speech, "_dependencies", lambda: (backend, None, download))
    monkeypatch.setattr(speech, "_decode", lambda *_: Transcript("en", ()))
    speech._recognize(tmp_path / "sound.wav", SpeechOptions(device="cpu"), tmp_path, lambda _: None)
    assert attempts == [True]


def test_real_speech_if_local_model_is_available(tmp_path):
    configured_model = os.environ.get("SSS_TEST_MODEL")
    if not configured_model:
        pytest.skip("Требуется локальная модель CTranslate2, укажите SSS_TEST_MODEL.")
    model = Path(configured_model).resolve()
    source = tmp_path / "Generated English speech.mp4"
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=64x64:r=12:d=8",
        "-f", "lavfi", "-i", "flite=text=Hello world. This is a speech recognition test.",
        "-c:v", "libx264", "-c:a", "aac", str(source),
    ], check=True, timeout=30)
    result = transcribe(probe(source), None, tmp_path / "cache",
                        SpeechOptions(device="cpu", language="en", model_dir=model, offline=True))
    text = " ".join(cue.text for cue in result.cues).lower()
    assert "hello" in text and "world" in text
    assert any(word.start < word.end for cue in result.cues for word in cue.words)


def test_installed_backend_can_decode_extracted_wav_and_run_vad(input_video, tmp_path):
    import numpy as np
    from faster_whisper.audio import decode_audio
    from faster_whisper.vad import get_speech_timestamps

    wav = tmp_path / "Извлечённый звук.wav"
    speech.extract_audio(input_video, input_video.audio[0].index, wav)
    waveform = decode_audio(str(wav))
    assert waveform.shape == (24_000,)
    assert 0.1 < np.max(np.abs(waveform)) < 0.2
    assert get_speech_timestamps(np.zeros_like(waveform)) == []
