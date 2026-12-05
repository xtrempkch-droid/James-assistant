# Arquitetura e operação do James Assistant

Este documento resume o alinhamento entre `AGENTS.md` e `docs/ARCHITECTURE.md`.

- CPU: TTS em CPUs físicas 0,1; Hub/WakeWord/sistema em CPUs físicas restantes. `CPUAffinity` alone is preference; effective isolation requires `james-tts.slice`, `james-system.slice` and host boot/cpuset configuration.
- GPU: one independent instance per GPU, 70%/30% VRAM rule, sequential startup and degraded Hub startup. Roles are `llm_main`, `llm_secondary`, and `stt`.
- Storage: tmpfs for temporary PCM/WAV and dirty-page tuning for HDD cache.
- Hub: X-API-Key maps to a unique terminal/device queue. Text and PCM routes remain isolated by terminal.
- ESP32: local WakeNet detection, bounded RAM PCM capture and `/v1/audio/interact`; the server implementation must be compiled and paired with STT/TTS services before production use.

For GPU N>1, generate drop-ins with `deploy/generate-gpu-sequence.sh N`, then run `systemctl daemon-reload`. GPU 0's absence must not block Hub startup: the unit uses `Wants=` and `After=`, with runtime health reporting and degraded requests.
