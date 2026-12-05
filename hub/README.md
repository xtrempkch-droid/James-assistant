# James Assistant Hub HTTP API

The Hub supports authenticated JSON text and bounded raw PCM. `X-API-Key` resolves to `device_id` and selects a dedicated FIFO worker. GPU and TTS endpoints are loopback-only.

## Text

- `POST /v1/interact`
- JSON body: `{"text":"...","gpu_role":"llm_main"}`
- Requires `X-API-Key`

## PCM

- `POST /v1/audio/interact`
- Body: raw signed-16-le mono PCM at 16 kHz
- Header: `Content-Type: audio/pcm;rate=16000;channels=1;format=s16le`
- Header: `X-API-Key`
- Response: WAV and `X-Audio-Sample-Rate`

The PCM path writes only temporary files under the verified `tmpfs` `assistant.audio_tmp_dir`, routes transcription to the `stt` GPU role, inference to `llm_main`, and synthesis to the local TTS endpoint. Temporary files are removed after use. The STT service contract is `POST /transcribe` with `audio/pcm` bytes and JSON `{"text":"..."}`. The TTS contract is `POST /synthesize` with JSON `{"text":"..."}` and a WAV response.

## Degraded health

`GET /healthz` reports status `ok` or `degraded` and the best-effort availability of each configured GPU. Absence of GPU 0 does not prevent the Hub process from starting. GPU-dependent requests return HTTP 502 until their local service is available.
