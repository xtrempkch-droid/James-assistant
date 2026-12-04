# Audio subsystem

The audio helpers intentionally avoid recording microphone streams to persistent storage. `pipewire.py` reads raw PCM from `pw-record` and verifies that any generated Kokoro WAV is written under the configured, actual `tmpfs` mount.

## Local wake-word model contract

`wakeword.py` scores a rolling waveform, not isolated 80 ms chunks. The model configured by `assistant.wake_word.model_path` must be a local, phrase-specific ONNX classifier whose input is mono float32 waveform normalized to `[-1, 1]`, with a fixed input length equal to `assistant.wake_word.window_samples` (default: 16000 samples / one second at 16 kHz). Its first output must contain a detection score. The YAML `text` is the event label; it does not change or retrain the model. Select the matching threshold/model offline and validate it against real samples before deployment.

Example wake config values live in `config/assistant.yaml`; `frame_samples` controls the 16 kHz PCM step (default 1280 samples), while `window_samples` must match the ONNX model's fixed waveform input.

## Kokoro

Install Kokoro's model and voice data locally at the configured paths (`models/tts/kokoro-v1.0.onnx` and `models/tts/voices-v1.0.bin`). No model downloader is invoked at runtime. `python -m audio.kokoro` currently accepts text via stdin and plays through `pw-play`; it is not yet a Hub-facing TTS API.

Install runtime dependencies with `.venv/bin/pip install -r audio/requirements.txt`. Run audio processes in a PipeWire user session with valid `XDG_RUNTIME_DIR`, and mount `/tmp/assistant_audio` using `deploy/fstab.example` before use.
