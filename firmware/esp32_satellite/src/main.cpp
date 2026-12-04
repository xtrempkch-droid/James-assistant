#include <Arduino.h>
#include <HTTPClient.h>
#include <WiFi.h>
#include <driver/i2s.h>
#include <esp_wn_iface.h>
#include <esp_wn_models.h>
#include <esp_srmodel.h>
#include <cstring>
#include "satellite_config.h"

// ESP32-S3 satellite example: local WakeNet detection -> authenticated PCM
// upload -> stream PCM response to I2S speaker. No audio is written to flash.
namespace {
constexpr i2s_port_t kI2sPort = I2S_NUM_0;
constexpr uint32_t kSampleRate = 16000;
constexpr size_t kFrameSamples = 480;  // WakeNet frame size at 16 kHz.
constexpr uint32_t kUtteranceSeconds = 5;
constexpr size_t kMaxPcmBytes = kSampleRate * kUtteranceSeconds * sizeof(int16_t);
constexpr uint32_t kHttpTimeoutMs = 30000;

const esp_wn_iface_t *wakeNet = nullptr;
model_iface_data_t *wakeNetData = nullptr;

bool startI2s() {
  i2s_config_t config{};
  config.mode = static_cast<i2s_mode_t>(I2S_MODE_MASTER | I2S_MODE_RX | I2S_MODE_TX);
  config.sample_rate = kSampleRate;
  config.bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT;
  config.channel_format = I2S_CHANNEL_FMT_ONLY_LEFT;
  config.communication_format = I2S_COMM_FORMAT_STAND_I2S;
  config.intr_alloc_flags = ESP_INTR_FLAG_LEVEL1;
  config.dma_buf_count = 8;
  config.dma_buf_len = kFrameSamples;
  config.use_apll = false;
  config.tx_desc_auto_clear = true;
  config.fixed_mclk = 0;
  if (i2s_driver_install(kI2sPort, &config, 0, nullptr) != ESP_OK) return false;

  i2s_pin_config_t pins{};
  pins.bck_io_num = I2S_BCLK_PIN;
  pins.ws_io_num = I2S_WS_PIN;
  pins.data_out_num = I2S_DOUT_PIN;
  pins.data_in_num = I2S_DIN_PIN;
  return i2s_set_pin(kI2sPort, &pins) == ESP_OK;
}

bool readFrame(int16_t *samples) {
  size_t bytesRead = 0;
  return i2s_read(kI2sPort, samples, kFrameSamples * sizeof(int16_t), &bytesRead,
                  portMAX_DELAY) == ESP_OK && bytesRead == kFrameSamples * sizeof(int16_t);
}

bool wakeDetected() {
  int16_t samples[kFrameSamples];
  if (!readFrame(samples)) return false;
  return wakeNet->detect(wakeNetData, samples) == WAKENET_DETECTED;
}

// Record a short bounded PCM utterance to RAM only. WakeNet's triggering frame
// is not sent; the user speaks the command after the wake sound/short pause.
size_t captureUtterance(uint8_t *pcm, size_t capacity) {
  const size_t target = min(capacity, kMaxPcmBytes);
  size_t written = 0;
  while (written + kFrameSamples * sizeof(int16_t) <= target) {
    size_t bytesRead = 0;
    if (i2s_read(kI2sPort, pcm + written, kFrameSamples * sizeof(int16_t),
                 &bytesRead, pdMS_TO_TICKS(1000)) != ESP_OK || bytesRead == 0) break;
    written += bytesRead;
  }
  return written;
}

bool postPcmAndPlay(const uint8_t *pcm, size_t length) {
  WiFiClient client;
  HTTPClient http;
  http.setTimeout(kHttpTimeoutMs);
  if (!http.begin(client, HUB_AUDIO_URL)) return false;
  http.addHeader("X-API-Key", HUB_API_KEY);
  http.addHeader("Content-Type", "audio/pcm;rate=16000;channels=1;format=s16le");
  http.addHeader("Accept", "audio/pcm;rate=16000;channels=1;format=s16le");

  // Endpoint contract: POST raw 16 kHz mono signed-16 PCM and return the
  // response as the same raw PCM format (not JSON/base64, and no WAV header).
  const int status = http.POST(const_cast<uint8_t *>(pcm), length);
  if (status != HTTP_CODE_OK) {
    Serial.printf("Hub HTTP error: %d\n", status);
    http.end();
    return false;
  }
  const String responseType = http.header("Content-Type");
  if (!responseType.startsWith("audio/pcm")) {
    Serial.println("Hub response must be raw audio/pcm");
    http.end();
    return false;
  }

  WiFiClient *stream = http.getStreamPtr();
  uint8_t buffer[1024];
  int remaining = http.getSize(); // -1 when chunked/unknown length.
  uint32_t lastData = millis();
  while (http.connected() && (remaining > 0 || remaining == -1)) {
    const int available = stream->available();
    if (available > 0) {
      const size_t wanted = min(static_cast<size_t>(available), sizeof(buffer));
      const int count = stream->readBytes(buffer, wanted);
      if (count > 0) {
        size_t played = 0;
        if (i2s_write(kI2sPort, buffer, count, &played, portMAX_DELAY) != ESP_OK || played != count) {
          http.end();
          return false;
        }
        if (remaining > 0) remaining -= count;
        lastData = millis();
      }
    } else {
      if (millis() - lastData > kHttpTimeoutMs) break;
      delay(2);
    }
  }
  http.end();
  return remaining == 0 || remaining == -1;
}

bool initWakeNet() {
  srmodel_list_t *models = esp_srmodel_init("model");
  if (!models) {
    Serial.println("No ESP-SR models in the model partition");
    return false;
  }
  // Use a WakeNet model available in the ESP-SR model partition. Replace with
  // your locally installed model name if the selected ESP-SR release differs.
  const char *modelName = esp_srmodel_filter(models, ESP_WN_PREFIX, nullptr);
  if (!modelName) return false;
  wakeNet = esp_wn_handle_from_name(modelName);
  if (!wakeNet) return false;
  wakeNetData = wakeNet->create(modelName, DET_MODE_90);
  return wakeNetData != nullptr;
}
} // namespace

void setup() {
  Serial.begin(115200);
  if (!startI2s() || !initWakeNet()) {
    Serial.println("Audio/WakeNet initialization failed; check pin and ESP-SR model config");
    while (true) delay(1000);
  }
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  while (WiFi.status() != WL_CONNECTED) delay(250);
  Serial.println("Satellite ready; local wake-word detector is active");
}

void loop() {
  if (WiFi.status() != WL_CONNECTED) {
    WiFi.reconnect();
    delay(500);
    return;
  }
  if (!wakeDetected()) return;

  Serial.println("Wake word detected locally; recording command");
  auto *pcm = static_cast<uint8_t *>(heap_caps_malloc(kMaxPcmBytes, MALLOC_CAP_8BIT));
  if (!pcm) {
    Serial.println("Not enough RAM for bounded PCM capture");
    return;
  }
  const size_t length = captureUtterance(pcm, kMaxPcmBytes);
  if (length > 0) postPcmAndPlay(pcm, length);
  heap_caps_free(pcm);
}
