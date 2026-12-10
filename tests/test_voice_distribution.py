"""Optional voice-wheel compatibility, without downloading or running a model."""

import importlib.metadata
import io
import os
import socket
import wave

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("CHAT_REQUIRE_VOICE") != "1",
    reason="requires the installed voice extra",
)


def test_real_voice_api_with_synthetic_model_boundary(monkeypatch):
    """Exercise real Python/native parameters but mock the model/inference boundary."""
    import numpy as np
    from pywhispercpp import utils
    from pywhispercpp.model import Model, Segment

    from chat_plugin import voice

    def reject_network(*args, **kwargs):
        raise AssertionError("voice compatibility tests must not access the network")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(socket, "create_connection", reject_network)
    monkeypatch.setattr(utils, "resolve_model_path", lambda *args: "/synthetic/model.bin")
    monkeypatch.setattr(Model, "_init_model", lambda self: None)
    calls = []

    def transcribe(model, audio, **kwargs):
        calls.append((audio, kwargs))
        return [Segment(0, 10, " synthetic ")]

    monkeypatch.setattr(Model, "_transcribe", transcribe)
    # This is Chat's constructor form. No native model context is created.
    model = Model("/synthetic/model.bin", n_threads=4)
    samples = np.zeros(1600, dtype=np.float32)
    monkeypatch.setattr(model, "_load_audio", lambda path: samples)
    monkeypatch.setattr(voice, "_get_whisper_model", lambda name: model)
    result = voice._transcribe_sync(b"synthetic audio", "base", "en")

    assert importlib.metadata.version("pywhispercpp") == "1.5.1"
    assert voice._whisper_available
    assert result["text"] == "synthetic"
    assert result["segments"][0]["text"] == "synthetic"
    assert len(calls) == 1 and calls[0][0] is samples
    assert model.get_params()["n_threads"] == 4


def test_installed_pyav_converts_synthetic_wave(monkeypatch):
    from chat_plugin import voice

    def reject_network(*args, **kwargs):
        raise AssertionError("voice compatibility tests must not access the network")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(socket, "create_connection", reject_network)
    source = io.BytesIO()
    with wave.open(source, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\0\0" * 1600)

    result = voice._convert_audio_to_wav(source.getvalue(), "wav")

    with wave.open(io.BytesIO(result), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getframerate() == 16000
        assert wav.getnframes() == 1600
