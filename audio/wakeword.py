"""Continuous local ONNX wake-word listener using PipeWire raw PCM."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort
import yaml

from .pipewire import PipeWireError, capture_pcm

LOG = logging.getLogger("james.audio.wakeword")


def load_config() -> tuple[dict[str, Any], Path]:
    path = Path(os.environ.get("JAMES_CONFIG", "config/assistant.yaml"))
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeError(f"Cannot load assistant config {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise RuntimeError("Assistant config must be a YAML mapping")
    return config, path.parent.parent


class WakeWordDetector:
    """Score a complete rolling waveform window with a phrase-specific ONNX model.

    Model contract: mono normalized float32 waveform input of `window_samples`
    and a detection score/probability as the first output. The model—not the
    display label in YAML—must be trained for the configured wake phrase.
    """

    def __init__(self, model_path: Path, threshold: float, window_samples: int):
        if not model_path.is_file():
            raise RuntimeError(f"Wake-word ONNX model not found: {model_path}")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        self.session = ort.InferenceSession(
            str(model_path), sess_options=options, providers=["CPUExecutionProvider"]
        )
        self.input = self.session.get_inputs()[0]
        self.threshold = threshold
        self.window_samples = window_samples

    def score(self, pcm: bytes) -> float:
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        if len(samples) != self.window_samples:
            raise ValueError(f"Expected {self.window_samples} samples, got {len(samples)}")
        rank = len(self.input.shape)
        if rank == 1:
            tensor = samples
        elif rank == 2:
            tensor = samples.reshape(1, -1)
        elif rank == 3:
            tensor = samples.reshape(1, 1, -1)
        else:
            raise RuntimeError(f"Unsupported wake-word model input rank: {rank}")
        output = self.session.run(None, {self.input.name: tensor})
        values = np.asarray(output[0], dtype=np.float32).reshape(-1)
        if values.size == 0 or not np.isfinite(values).all():
            return 0.0
        score = float(np.max(values))
        if score < 0.0 or score > 1.0:
            score = 1.0 / (1.0 + np.exp(-np.clip(score, -60.0, 60.0)))
        return score


async def listen(config: dict[str, Any], root: Path) -> None:
    assistant = config.get("assistant", {})
    wake = assistant.get("wake_word", {})
    audio = config.get("audio", {})
    model_value = wake.get("model_path")
    keyword = str(wake.get("text", "")).strip()
    if not model_value or not keyword:
        raise RuntimeError("assistant.wake_word.model_path and text must be configured")
    model_path = Path(model_value)
    if not model_path.is_absolute():
        model_path = root / model_path
    rate = int(audio.get("sample_rate", 16000))
    frame_samples = int(wake.get("frame_samples", 1280))
    window_samples = int(wake.get("window_samples", rate))
    if rate != 16000:
        raise RuntimeError("Wake-word listener currently requires 16 kHz PCM")
    if frame_samples < 160 or frame_samples > rate or window_samples < frame_samples:
        raise RuntimeError("Configure valid frame_samples and window_samples for the ONNX model")
    threshold = float(wake.get("threshold", 0.5))
    if not 0.0 < threshold <= 1.0:
        raise RuntimeError("assistant.wake_word.threshold must be >0 and <=1")
    cooldown = max(0.0, float(wake.get("cooldown_seconds", 2.0)))
    detector = WakeWordDetector(model_path, threshold, window_samples)
    frame_bytes = frame_samples * 2
    window_bytes = window_samples * 2
    pending = bytearray()
    rolling = bytearray()
    last_wake = 0.0
    LOG.info("Listening for configured wake word %r on PipeWire", keyword)
    while True:
        async for chunk in capture_pcm(rate=rate, channels=1, chunk_bytes=frame_bytes):
            pending.extend(chunk)
            while len(pending) >= frame_bytes:
                frame = bytes(pending[:frame_bytes])
                del pending[:frame_bytes]
                rolling.extend(frame)
                if len(rolling) > window_bytes:
                    del rolling[:len(rolling) - window_bytes]
                if len(rolling) < window_bytes:
                    continue
                score = detector.score(bytes(rolling))
                now = time.monotonic()
                if score >= threshold and now - last_wake >= cooldown:
                    last_wake = now
                    print(json.dumps({
                        "event": "wake_word_detected",
                        "wake_word": keyword,
                        "score": round(score, 4),
                        "timestamp": time.time(),
                    }), flush=True)
        LOG.warning("PipeWire capture ended; retrying shortly")
        await asyncio.sleep(2)


async def _run() -> None:
    config, root = load_config()
    await listen(config, root)


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper())
    try:
        asyncio.run(_run())
    except (RuntimeError, PipeWireError, OSError) as exc:
        LOG.error("Wake-word daemon stopped: %s", exc)
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
