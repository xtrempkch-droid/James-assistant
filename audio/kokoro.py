"""Offline Kokoro-82M TTS adapter with verified-tmpfs output."""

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
from aiohttp import web

from .pipewire import PipeWireError, require_tmpfs

LOG = logging.getLogger("james.audio.kokoro")
MAX_TEXT_CHARS = 8000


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
            raise RuntimeError(f"Local Kokoro files missing (model={model_path}, voices={voices_path}); install them offline")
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

    def synthesize(self, text: str) -> tuple[Path, int]:
        if not text.strip():
            raise ValueError("TTS text must not be empty")
        samples, sample_rate = self.engine.create(text, voice=self.voice, speed=self.speed, lang=self.language)
        samples = np.asarray(samples, dtype=np.float32)
        if samples.size == 0 or sample_rate <= 0:
            raise RuntimeError("Kokoro returned an empty audio buffer")
        fd, filename = tempfile.mkstemp(prefix="kokoro-", suffix=".wav", dir=self.tmp_dir)
        os.close(fd)
        output = Path(filename)
        pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2")
        try:
            with wave.open(str(output), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(int(sample_rate))
                wav.writeframes(pcm16.tobytes())
        except Exception:
            output.unlink(missing_ok=True)
            raise
        return output, int(sample_rate)


def create_app(config: dict[str, Any], root: Path) -> web.Application:
    settings = config.get("audio", {}).get("tts", {})
    app = web.Application(client_max_size=MAX_TEXT_CHARS + 1024)
    app["tts_config"] = config
    app["root"] = root
    app["tts"] = None

    async def startup(application: web.Application) -> None:
        application["tts"] = KokoroTTS(application["tts_config"], application["root"])
        LOG.info("Kokoro TTS ready on loopback HTTP endpoint")

    async def synthesize(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (ValueError, web.HTTPBadRequest) as exc:
            raise web.HTTPBadRequest(text="Request body must be valid JSON") from exc
        if not isinstance(body, dict) or not isinstance(body.get("text"), str) or not body["text"].strip():
            raise web.HTTPBadRequest(text="JSON body must contain non-empty text")
        text = body["text"].strip()
        if len(text) > MAX_TEXT_CHARS:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_TEXT_CHARS, actual_size=len(text))

        tts: KokoroTTS = request.app["tts"]
        path, sample_rate = await asyncio.to_thread(tts.synthesize, text)
        try:
            audio_bytes = await asyncio.to_thread(path.read_bytes)
        finally:
            path.unlink(missing_ok=True)
        return web.Response(
            body=audio_bytes,
            content_type="audio/wav",
            headers={"X-Audio-Sample-Rate": str(sample_rate)},
        )

    app.on_startup.append(startup)
    app.router.add_post("/synthesize", synthesize)
    return app


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper())
    config, root = read_config()
    settings = config.get("audio", {}).get("tts", {})
    web.run_app(
        create_app(config, root),
        host=str(settings.get("host", "127.0.0.1")),
        port=int(settings.get("port", 8090)),
    )


if __name__ == "__main__":
    main()
