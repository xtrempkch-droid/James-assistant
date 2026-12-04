# Audio subsystem

The audio helpers intentionally avoid recording microphone streams to persistent storage. `pipewire.py` reads raw PCM from `pw-record` and verifies that any generated Kokoro WAV is written under the configured, actual `tmpfs` mount.

## Local wake-word model contract

`wakeword.py` scores a rolling waveform, not isolated 80 ms chunks. The configured local ONNX model must accept mono float32 waveform normalized to `[-1, 1]`, with fixed input length equal to `assistant.wake_word.window_samples` (default 16000 samples / one second at 16 kHz). Its first output must contain a detection score. The YAML `text` is only an event label: the model itself must be trained for the chosen wake phrase. Validate threshold/model against samples offline.

## Kokoro service

Install Kokoro's model and voice data locally at the configured paths (`models/tts/kokoro-v1.0.onnx`, `models/tts/voices-v1.0.bin`). No downloader is invoked at runtime. `python -m audio.kokoro` starts a loopback-only `POST /synthesize` JSON endpoint (`{"text":"..."}`), returning a WAV body with `X-Audio-Sample-Rate`. Generated WAV files are created only within verified `/tmp/assistant_audio` tmpfs and removed after reading the response.

Install runtime dependencies with `.venv/bin/pip install -r audio/requirements.txt`. Run audio processes in a PipeWire user session with valid `XDG_RUNTIME_DIR` for capture/playback helpers; Kokoro synthesis itself does not need PipeWire. Mount `/tmp/assistant_audio` using `deploy/fstab.example` before use.

The current Hub does not call the TTS endpoint or return audio; the service is available for a future integration and can be tested locally with curl.
