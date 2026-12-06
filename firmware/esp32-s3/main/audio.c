#include "audio.h"

#include <stdlib.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/stream_buffer.h"

#include "driver/i2s_std.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "esp_check.h"

static const char *TAG = "audio";

// Pinos do INMP441 (RX).
#define PIN_MIC_BCLK GPIO_NUM_4
#define PIN_MIC_WS   GPIO_NUM_5
#define PIN_MIC_DIN  GPIO_NUM_6

// Pinos do MAX98357A (TX).
#define PIN_AMP_BCLK GPIO_NUM_15
#define PIN_AMP_WS   GPIO_NUM_16
#define PIN_AMP_DOUT GPIO_NUM_17

// Perifericos separados: taxas diferentes, e o S3 tem dois I2S.
#define I2S_RX_PORT I2S_NUM_0
#define I2S_TX_PORT I2S_NUM_1

// 32 KB de stream buffer = 1 s de audio. Folga suficiente para a task de
// leitura nao perder amostras quando o scheduler atrasa.
#define RX_STREAM_BYTES 32768
// Bloco por leitura do DMA. 1024 bytes = 32 ms a 16 kHz.
#define RX_DMA_CHUNK    1024

static i2s_chan_handle_t s_rx_chan;
static i2s_chan_handle_t s_tx_chan;
static StreamBufferHandle_t s_rx_stream;
static TaskHandle_t s_rx_task;

static volatile bool s_initialized;
static volatile bool s_capturing;
static volatile bool s_mic_muted;
static uint32_t s_tx_rate = AUDIO_SAMPLE_RATE_OUT;

// Task que bombeia I2S RX -> stream buffer. Fica rodando sempre; quando o
// canal esta desligado, i2s_channel_read devolve erro e ela dorme.
static void rx_pump_task(void *arg)
{
    (void)arg;
    uint8_t *chunk = malloc(RX_DMA_CHUNK);
    if (chunk == NULL) {
        ESP_LOGE(TAG, "sem memoria para o buffer de RX");
        vTaskDelete(NULL);
        return;
    }

    while (1) {
        if (!s_capturing || s_mic_muted) {
            vTaskDelay(pdMS_TO_TICKS(10));
            continue;
        }

        size_t got = 0;
        esp_err_t err = i2s_channel_read(s_rx_chan, chunk, RX_DMA_CHUNK, &got,
                                         pdMS_TO_TICKS(100));
        if (err == ESP_ERR_TIMEOUT || got == 0) {
            continue;
        }
        if (err != ESP_OK) {
            // Canal desligado no meio (stop_capture concorrente): nao e' erro.
            ESP_LOGD(TAG, "i2s_channel_read: %s", esp_err_to_name(err));
            vTaskDelay(pdMS_TO_TICKS(5));
            continue;
        }

        // Se o consumidor nao esta drenando, descarta em vez de bloquear:
        // bloquear aqui atrasaria a leitura do DMA e perderia amostras depois.
        if (xStreamBufferSpacesAvailable(s_rx_stream) < got) {
            ESP_LOGW(TAG, "stream buffer cheio; descartando %u bytes", (unsigned)got);
            continue;
        }
        xStreamBufferSend(s_rx_stream, chunk, got, 0);
    }
}

static esp_err_t init_rx(void)
{
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_RX_PORT, I2S_ROLE_MASTER);
    // Auto clear: o DMA nao retem lixo de leitura anterior entre start/stop.
    chan_cfg.auto_clear = true;

    esp_err_t err = i2s_new_channel(&chan_cfg, NULL, &s_rx_chan);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_new_channel RX: %s", esp_err_to_name(err));
        return err;
    }

    i2s_std_config_t std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE_IN),
        // PHILIPS mono: o INMP441 entrega um canal por WS.
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,
                                                        I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = PIN_MIC_BCLK,
            .ws = PIN_MIC_WS,
            .dout = I2S_GPIO_UNUSED,
            .din = PIN_MIC_DIN,
            .invert_flags = {
                .mclk_inv = false,
                .bclk_inv = false,
                .ws_inv = false,
            },
        },
    };
    // PLL_160M: fonte de clock com divisores inteiros para 16 kHz exato.
    std_cfg.clk_cfg.clk_src = I2S_CLK_SRC_PLL_160M;

    err = i2s_channel_init_std_mode(s_rx_chan, &std_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_channel_init_std_mode RX: %s", esp_err_to_name(err));
        return err;
    }
    return ESP_OK;
}

static esp_err_t init_tx(void)
{
    i2s_chan_config_t chan_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_TX_PORT, I2S_ROLE_MASTER);
    chan_cfg.auto_clear = true;

    esp_err_t err = i2s_new_channel(&chan_cfg, &s_tx_chan, NULL);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_new_channel TX: %s", esp_err_to_name(err));
        return err;
    }

    i2s_std_config_t std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE_OUT),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,
                                                        I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = PIN_AMP_BCLK,
            .ws = PIN_AMP_WS,
            .dout = PIN_AMP_DOUT,
            .din = I2S_GPIO_UNUSED,
            .invert_flags = {
                .mclk_inv = false,
                .bclk_inv = false,
                .ws_inv = false,
            },
        },
    };
    std_cfg.clk_cfg.clk_src = I2S_CLK_SRC_PLL_160M;

    err = i2s_channel_init_std_mode(s_tx_chan, &std_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_channel_init_std_mode TX: %s", esp_err_to_name(err));
        return err;
    }

    // TX fica ligado o tempo todo: habilitar/desabilitar por playback faz o
    // MAX98357A estalar na caixa.
    err = i2s_channel_enable(s_tx_chan);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_channel_enable TX: %s", esp_err_to_name(err));
        return err;
    }
    return ESP_OK;
}

esp_err_t audio_init(void)
{
    if (s_initialized) {
        return ESP_OK;
    }

    esp_err_t err = init_rx();
    if (err != ESP_OK) {
        return err;
    }
    err = init_tx();
    if (err != ESP_OK) {
        return err;
    }

    s_rx_stream = xStreamBufferCreate(RX_STREAM_BYTES, 1);
    if (s_rx_stream == NULL) {
        ESP_LOGE(TAG, "xStreamBufferCreate falhou");
        return ESP_ERR_NO_MEM;
    }

    // Prioridade 6: acima da task de estado (5), para nao perder DMA.
    BaseType_t ok = xTaskCreate(rx_pump_task, "i2s_rx", 3072, NULL, 6, &s_rx_task);
    if (ok != pdPASS) {
        ESP_LOGE(TAG, "xTaskCreate(i2s_rx) falhou");
        return ESP_ERR_NO_MEM;
    }

    s_initialized = true;
    ESP_LOGI(TAG, "I2S pronto: RX %d Hz (mic), TX %u Hz (amp)",
             AUDIO_SAMPLE_RATE_IN, (unsigned)s_tx_rate);
    return ESP_OK;
}

esp_err_t audio_start_capture(void)
{
    if (!s_initialized) {
        return ESP_ERR_INVALID_STATE;
    }
    if (s_capturing) {
        return ESP_OK;
    }
    // Zera o que sobrou do turno anterior: sem isso o inicio do audio novo
    // viria com o fim do antigo.
    xStreamBufferReset(s_rx_stream);
    esp_err_t err = i2s_channel_enable(s_rx_chan);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "habilitar RX: %s", esp_err_to_name(err));
        return err;
    }
    s_capturing = true;
    ESP_LOGD(TAG, "captura iniciada");
    return ESP_OK;
}

esp_err_t audio_stop_capture(void)
{
    if (!s_initialized || !s_capturing) {
        return ESP_OK;
    }
    s_capturing = false;
    esp_err_t err = i2s_channel_disable(s_rx_chan);
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "desabilitar RX: %s", esp_err_to_name(err));
    }
    ESP_LOGD(TAG, "captura parada");
    return err;
}

size_t audio_read_capture(uint8_t *buf, size_t max_bytes, TickType_t timeout)
{
    if (!s_initialized || buf == NULL || max_bytes == 0) {
        return 0;
    }
    // timeout 0 e' valido: leitura nao bloqueante para drenar o resto.
    return xStreamBufferReceive(s_rx_stream, buf, max_bytes, timeout);
}

esp_err_t audio_play_pcm(const uint8_t *pcm, size_t bytes)
{
    if (!s_initialized || pcm == NULL || bytes == 0) {
        return ESP_ERR_INVALID_ARG;
    }

    // Uma escrita grande so' e' aceita ate o tamanho do DMA interno; quebrar em
    // blocos evita ESP_ERR_INVALID_ARG em WAVs de varios segundos.
    const size_t block = 4096;
    size_t sent = 0;
    while (sent < bytes) {
        size_t chunk = bytes - sent;
        if (chunk > block) {
            chunk = block;
        }
        size_t written = 0;
        esp_err_t err = i2s_channel_write(s_tx_chan, pcm + sent, chunk, &written,
                                          pdMS_TO_TICKS(30000));
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "i2s_channel_write: %s (%u/%u bytes)",
                     esp_err_to_name(err), (unsigned)sent, (unsigned)bytes);
            return err;
        }
        if (written == 0) {
            ESP_LOGW(TAG, "escrita de 0 bytes; abortando playback");
            return ESP_FAIL;
        }
        sent += written;
    }
    return ESP_OK;
}

esp_err_t audio_set_playback_rate(uint32_t rate_hz)
{
    if (!s_initialized) {
        return ESP_ERR_INVALID_STATE;
    }
    if (rate_hz < 8000 || rate_hz > 96000) {
        ESP_LOGW(TAG, "taxa %u Hz fora da faixa plausivel; ignorando",
                 (unsigned)rate_hz);
        return ESP_ERR_INVALID_ARG;
    }
    if (rate_hz == s_tx_rate) {
        return ESP_OK;
    }

    // Reconfigura o clock com o canal desabilitado; o driver nao aceita
    // reconfig em tempo real com o canal ativo.
    esp_err_t err = i2s_channel_disable(s_tx_chan);
    if (err != ESP_OK) {
        return err;
    }
    i2s_std_clk_config_t clk = I2S_STD_CLK_DEFAULT_CONFIG(rate_hz);
    clk.clk_src = I2S_CLK_SRC_PLL_160M;
    err = i2s_channel_reconfig_std_clock(s_tx_chan, &clk);
    if (err == ESP_OK) {
        err = i2s_channel_enable(s_tx_chan);
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "mudanca para %u Hz falhou: %s", (unsigned)rate_hz,
                 esp_err_to_name(err));
        return err;
    }
    s_tx_rate = rate_hz;
    ESP_LOGI(TAG, "playback reprogramado para %u Hz", (unsigned)rate_hz);
    return ESP_OK;
}

void audio_mute_mic(bool mute)
{
    // Nao mexe no canal: a task de RX ve' a flag e para de bombear. Desabilitar
    // o canal I2S durante o playback faria o INMP441 reiniciar e perder o
    // primeiro bloco na proxima captura.
    s_mic_muted = mute;
    ESP_LOGD(TAG, "microfone %s", mute ? "silenciado" : "ativo");
}
