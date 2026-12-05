# James Assistant (`james-assistant`)

Servidor residencial local e modular, 100% offline, com Hub autenticado, filas por terminal, GPU workers sequenciais, Kokoro em CPU dedicada e suporte planejado/presente para texto e PCM conforme os READMEs.

## Estrutura

- `AGENTS.md` e `docs/SYSTEM_DESIGN.md`: regras operacionais.
- `docs/ARCHITECTURE.md`: especificação técnica canônica.
- `hub/`: Hub HTTP, configuração de exemplo e testes.
- `audio/`: wake-word, Kokoro e utilitários PipeWire.
- `firmware/esp32_satellite/`: satélite ESP32-S3.
- `deploy/`: systemd, sysctl, fstab, GPU sequencing, cpuset and readiness scripts.

## GPU roles

Use exactly these roles:

- `llm_main`: LLM principal.
- `llm_secondary`: modelo secundário opcional; absence is allowed for degradation.
- `stt`: transcription model for the PCM pipeline.

An example may omit `llm_secondary` or `stt` on hardware that does not provide it. A GPU entry's role must match `config/assistant.yaml` and the Hub route. GPU 0 may be absent at boot without blocking Hub startup.

## CPU isolation

Keep `CPUAffinity` for 0,1 and 2-5. This is service preference, not global isolation. Effective isolation requires the provided slices and host boot configuration: install `james-tts.slice` and `james-system.slice`, place TTS in 0,1 and system/Hub/WakeWord in 2-5, and reserve or isolate those CPUs in the kernel boot configuration (for example `isolcpus` or an equivalent cpuset partition) before using production hardware. Reconfigure slices for the host's actual physical CPU topology.

## Sequential GPU startup

Run `sudo deploy/generate-gpu-sequence.sh N` to generate drop-ins for GPU instances 0 through N-1 in `/etc/systemd/system`. Each instance >0 requires/after-wants the previous instance. The generic unit waits for `/health`; the server must expose that endpoint. After generation run `systemctl daemon-reload` and start the desired instances explicitly.

## Audio

Mount `/tmp/assistant_audio` with `deploy/fstab.example`; temporary WAV/PCM files must never be written to the physical HDD. Hub health distinguishes degraded operation, while GPU-dependent requests report unavailable roles rather than terminating the process.
