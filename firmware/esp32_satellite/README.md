# ESP32-S3 satellite example

This is a hardware-dependent reference sketch, not a verified PlatformIO build. It uses Espressif ESP-SR/WakeNet for local wake detection, captures bounded PCM in RAM, and illustrates authenticated HTTP upload and streamed I2S playback.

## Important: Hub endpoint is not implemented

The existing Hub exposes only `POST /v1/interact` for JSON text input and returns JSON text. It does **not** implement the `/v1/audio/interact` raw-PCM endpoint or PCM response required by `src/main.cpp`. This sketch therefore cannot complete an end-to-end request against the repository Hub. Implement and test that server-side protocol before deployment; do not point this sample at `/v1/interact`.

The assumed future endpoint requires `X-API-Key`, accepts raw 16 kHz mono signed-16 PCM and returns raw PCM with an `audio/pcm` content type and a known `Content-Length`. The sample intentionally rejects chunked/unknown-length responses so it can detect incomplete transfers safely.

## Provisioning and security

- ESP32-S3, I2S microphone, I2S DAC/amplifier; PSRAM is recommended for the five-second capture buffer.
- Install ESP-SR and model assets locally for the chosen ESP-IDF/Arduino integration. Component and model APIs vary by ESP-SR release; verify the model partition, WakeNet model frame size and PlatformIO integration against the installed version.
- Copy `src/satellite_config.h.example` to `src/satellite_config.h`; configure LAN endpoint, unique API key and board-specific pins. Never commit real credentials.
- The example uses plain HTTP, exposing the key to observers on the Wi-Fi network. Use only a trusted isolated network; otherwise add TLS with a locally managed certificate and certificate validation.
- The phrase is embedded in the installed WakeNet model and is not configured by `config/assistant.yaml`. Firmware-side voice-activity/end-of-utterance detection is not implemented; this sketch records a fixed bounded duration.

Do not treat the sample as production-ready until compiled against the selected ESP-SR release, tested with the exact codec pinout, and paired with the server audio endpoint.
