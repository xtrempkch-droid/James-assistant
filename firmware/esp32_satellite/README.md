# ESP32-S3 satellite example

This example posts raw 16 kHz mono signed-16 PCM to `/v1/audio/interact` with `X-API-Key`, then plays the returned WAV stream over I2S after the Hub implements this endpoint.

The sample keeps PCM capture bounded in PSRAM/RAM and does not write audio to flash. It requires ESP-SR/WakeNet assets provisioned locally and an I2S microphone plus DAC. Replace the example config and pins in `satellite_config.h.example`, and use only a trusted network or TLS for API-key transport.
