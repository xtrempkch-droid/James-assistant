# ESP32-S3 satellite example

This example listens continuously with Espressif ESP-SR WakeNet on the ESP32-S3, buffers at most five seconds of 16 kHz mono signed-16 PCM in RAM after the wake event, uploads it with `X-API-Key`, and plays the returned PCM stream over I2S. It never writes microphone data to flash.

## Hardware and setup

- ESP32-S3 with PSRAM recommended, an I2S microphone, and an I2S DAC/amplifier (shared I2S clock/data pins as appropriate).
- Install ESP-SR and one WakeNet model locally using the supported ESP-IDF/PlatformIO component workflow. The sample discovers a WakeNet model from the local `model` partition; adapt the model selection call if your ESP-SR release uses a different model registry API.
- Copy `src/satellite_config.h.example` to `src/satellite_config.h`, set Wi-Fi credentials, a unique device API key, Hub LAN address, and board-specific I2S pins. Do not commit the copied file.
- Build with a PlatformIO environment configured for ESP-SR. ESP-SR/model assets are not fetched at runtime; provision them offline.

## Hub protocol prerequisite

The existing Hub currently exposes `POST /v1/interact` for JSON text input and does **not** implement raw PCM input or an audio response endpoint. This firmware targets the following additional Hub contract at `/v1/audio/interact`:

- Require `X-API-Key` and map it to the terminal/device ID.
- Accept raw `audio/pcm;rate=16000;channels=1;format=s16le` request bytes.
- Run local STT, conversation/inference, and TTS; return a raw `audio/pcm;rate=16000;channels=1;format=s16le` response stream with HTTP 200.
- Keep audio processing local/offline and bound request length/time; do not persist audio to disk.

Until that endpoint is implemented on the Hub, the firmware can detect wake word and capture PCM, but an upload will receive an error. The current text endpoint cannot accept this body format. Do not send API keys over an untrusted network; use a trusted isolated LAN or add TLS with a locally managed certificate.

WakeNet detects the configured edge model; the wake phrase is determined by the installed model, not the server YAML. The command audio is captured immediately after detection for a fixed bounded duration. Adapt this to voice activity detection for production use.

## PCM response handling

The example expects raw PCM rather than a WAV stream, so it can play chunks directly without buffering a complete response or parsing a container header. It checks the response content type and handles fixed-length or chunked HTTP responses. The configured sample rate/format must match the codec and Hub's TTS output.
