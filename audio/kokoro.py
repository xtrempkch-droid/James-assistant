"""Offline Kokoro-82M TTS adapter with verified-tmpfs output and PipeWire playback."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import wave
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from .pipewire import PipeWireError, play_file, require_tmpfs

LOG = logging.getLogger("james.audio.kokoro")


def read_config() -> tuple[dict[str, Any], Path]:
    path = Path(os.environ.get("JAMES_CONFIG", "config/assistant.yaml"))
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeError(f"Cannot load assistant config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("Assistant config must be a YAML mapping")
    return data, path.parent.parent


def _local_path(value: str, root: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


class KokoroTTS:
    def __init__(self, config: dict[str, Any], root: Path):
        settings = config.get("audio", {}).get("tts", {})
        self.tmp_dir = require_tmpfs(config.get("assistant", {}).get("audio_tmp_dir", "/tmp/assistant_audio"))
        model_path = _local_path(str(settings.get("model_path", "models/tts/kokoro-v1.0.onnx")), root)
        voices_path = _local_path(str(settings.get("voices_path", "models/tts/voices-v1.0.bin")), root)
        if not model_path.is_file() or not voices_path.is_file():
            raise RuntimeError(
                f"Local Kokoro files missing (model={model_path}, voices={voices_path}); install them offline"
            )
        # Enforce offline operation before initializing the inference runtime.
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        try:
            from kokoro_onnx import Kokoro
        except ImportError as exc:
            raise RuntimeError("Install the pinned audio/requirements.txt dependencies") from exc
        self.engine = Kokoro(str(model_path), str(voices_path))
        self.voice = str(settings.get("voice", "af_heart"))
        self.language = str(settings.get("language", "en-us"))
        self.speed = float(settings.get("speed", 1.0))

    def synthesize(self, text: str) -> Path:
        if not text.strip():
            raise ValueError("TTS text must not be empty")
        samples, sample_rate = self.engine.create(text, voice=self.voice, speed=self.speed, lang=self.language)
        samples = np.asarray(samples, dtype=np.float32)
        if samples.size == 0 or sample_rate <= 0:
            raise RuntimeError("Kokoro returned an empty audio buffer")
        # Keep the WAV in RAM only; require_tmpfs checks the real mount, not just path naming.
        fd, filename = tempfile.mkstemp(prefix="kokoro-", suffix=".wav", dir=self.tmp_dir)
        os.close(fd)
        output = Path(filename)
        pcm = np.clip(samples, -1.0, 1.0)
        pcm16 = (pcm * 32767.0).astype("<i2")
        try:
            with wave.open(str(output), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(int(sample_rate))
                wav.writeframes(pcm16.tobytes())
        except Exception:
            output.unlink(missing_ok=True)
            raise
        return output

    async def speak(self, text: str) -> None:
        output = self.synthesize(text)
        try:
            await play_file(output)
        finally:
            output.unlink(missing_ok=True)


async def _run() -> None:
    config, root = read_config()
    tts = KokoroTTS(config, root)
    LOG.info("Kokoro TTS ready; waiting for text on stdin (Ctrl-D to exit)")
    while True:
        text = await asyncio.to_thread(input, "")
        if text.strip():
            await tts.speak(text)


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper())
    try:
        asyncio.run(_run())
    except EOFError:
        return
    except (RuntimeError, PipeWireError, OSError) as exc:
        LOG.error("Kokoro TTS stopped: %s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
