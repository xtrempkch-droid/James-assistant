// Deteccao de wake word via AFE do esp-sr.
//
// ATENCAO A QUEM FOR COMPILAR: esta e' a unica parte do firmware que depende de
// uma API que mudou entre versoes do esp-sr. O codigo abaixo usa a superficie
// do esp-sr >= 1.2 (create_from_config / feed / fetch_with_delay), que e' a
// documentada para ESP-IDF 5.1. Se o componente resolveu para uma 1.0.x, o
// build falha aqui e so' aqui: confira a versao em
// managed_components/espressif__esp-sr/ antes de procurar erro em outro lugar.

#include "wake_word.h"
#include "audio.h"

#include <stdlib.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "esp_log.h"
#include "esp_heap_caps.h"

#include "esp_afe_sr_iface.h"
#include "esp_afe_sr_models.h"
#include "model_path.h"

static const char *TAG = "wake";

// 4 KB: a task chama feed/fetch do AFE, que alocam pouco na pilha, mas o
// esp-sr usa caminhos com VLA internos em algumas configs.
#define WW_TASK_STACK 4096
// Prioridade abaixo do I2S (6) e acima da state machine (5): o DMA nao pode
// esperar, e a deteccao e' o que acorda o sistema.
#define WW_TASK_PRIO 5

static esp_afe_sr_iface_t *s_afe;
static esp_afe_sr_data_t *s_afe_data;
static srmodel_list_t *s_models;
static TaskHandle_t s_task;
static wake_word_cb_t s_cb;
static void *s_cb_arg;
static volatile bool s_running;
static int s_feed_samples;

static void detect_task(void *arg)
{
    (void)arg;

    int16_t *feed = heap_caps_malloc((size_t)s_feed_samples * sizeof(int16_t),
                                     MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (feed == NULL) {
        // Sem PSRAM cabe no interno? get_feed_chunksize costuma dar 512
        // amostras (32 ms), entao 1 KB cai no heap normal sem problema.
        feed = malloc((size_t)s_feed_samples * sizeof(int16_t));
    }
    if (feed == NULL) {
        ESP_LOGE(TAG, "sem memoria para o buffer de feed (%d amostras)", s_feed_samples);
        vTaskDelete(NULL);
        return;
    }

    const size_t feed_bytes = (size_t)s_feed_samples * sizeof(int16_t);
    ESP_LOGI(TAG, "deteccao ativa (bloco de %d amostras)", s_feed_samples);

    while (1) {
        if (!s_running) {
            vTaskDelay(pdMS_TO_TICKS(20));
            continue;
        }

        // Le exatamente um bloco de feed: o AFE nao aceita tamanho arbitrario.
        size_t filled = 0;
        while (filled < feed_bytes && s_running) {
            size_t got = audio_read_capture((uint8_t *)feed + filled,
                                            feed_bytes - filled,
                                            pdMS_TO_TICKS(200));
            if (got == 0) {
                break;  // sem audio: volta ao topo e checa s_running
            }
            filled += got;
        }
        if (filled < feed_bytes) {
            continue;
        }

        s_afe->feed(s_afe_data, feed);

        // delay 0: nao bloqueia; se nao ha resultado pronto, volta a ler.
        afe_fetch_result_t *res = s_afe->fetch_with_delay(s_afe_data, 0);
        if (res != NULL && res->wakeup_state == WAKENET_DETECTED) {
            ESP_LOGI(TAG, "wake word detectada (indice %d)",
                     res->wake_word_index);
            if (s_cb != NULL) {
                // Roda na task de deteccao: o callback apenas publica evento.
                s_cb(s_cb_arg);
            }
        }
    }
}

esp_err_t wake_word_init(wake_word_cb_t cb, void *user_data)
{
    if (s_task != NULL) {
        s_cb = cb;
        s_cb_arg = user_data;
        return ESP_OK;
    }

    s_models = esp_srmodel_init("model");
    if (s_models == NULL) {
        ESP_LOGE(TAG, "esp_srmodel_init falhou: modelos do esp-sr ausentes na flash");
        return ESP_ERR_NOT_FOUND;
    }

    char *wn_name = esp_srmodel_filter(s_models, ESP_WN_PREFIX, NULL);
    if (wn_name == NULL) {
        ESP_LOGE(TAG, "nenhum modelo WakeNet na particao; confira CONFIG_ESP_SR_MODEL_*");
        return ESP_ERR_NOT_FOUND;
    }
    ESP_LOGI(TAG, "modelo de wake word: %s", wn_name);

    s_afe = &ESP_AFE_SR_HANDLE;

    afe_config_t cfg = AFE_CONFIG_DEFAULT();
    cfg.wakenet_model_name = wn_name;
    cfg.wakenet_mode = DET_MODE_90;   // 90% de deteccao: bom para "Hi ESP"
    cfg.audio_format = "MR";          // mono, sem referencia
    cfg.pcm_config.total_ch_num = 1;
    cfg.pcm_config.mic_num = 1;
    // Sem AEC na v1: zero canais de referencia. Ligar AEC exige um segundo
    // microfone ou o loopback do proprio playback, que esta fora do escopo.
    cfg.pcm_config.ref_num = 0;
    cfg.aec_init = false;
    cfg.vad_init = false;             // VAD e' feito por energia em main.c
    cfg.se_init = false;

    s_afe_data = s_afe->create_from_config(&cfg);
    if (s_afe_data == NULL) {
        ESP_LOGE(TAG, "AFE create_from_config falhou");
        return ESP_FAIL;
    }

    s_feed_samples = s_afe->get_feed_chunksize(s_afe_data);
    if (s_feed_samples <= 0) {
        ESP_LOGE(TAG, "get_feed_chunksize devolveu %d", s_feed_samples);
        return ESP_FAIL;
    }

    s_cb = cb;
    s_cb_arg = user_data;

    if (xTaskCreate(detect_task, "wake", WW_TASK_STACK, NULL, WW_TASK_PRIO,
                    &s_task) != pdPASS) {
        ESP_LOGE(TAG, "xTaskCreate(wake) falhou");
        s_task = NULL;
        return ESP_ERR_NO_MEM;
    }

    ESP_LOGI(TAG, "wake word pronta (%d Hz, 1 canal)", AUDIO_SAMPLE_RATE_IN);
    return ESP_OK;
}

esp_err_t wake_word_start(void)
{
    if (s_task == NULL || s_afe_data == NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    if (s_running) {
        return ESP_OK;
    }
    esp_err_t err = audio_start_capture();
    if (err != ESP_OK) {
        return err;
    }
    s_running = true;
    ESP_LOGD(TAG, "deteccao iniciada");
    return ESP_OK;
}

esp_err_t wake_word_stop(void)
{
    if (s_task == NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    if (!s_running) {
        return ESP_OK;
    }
    s_running = false;

    // Espera a task sair do loop de leitura antes de desligar o canal: senao
    // o i2s_channel_read pendente falha e polui o log a cada turno.
    vTaskDelay(pdMS_TO_TICKS(30));
    esp_err_t err = audio_stop_capture();
    ESP_LOGD(TAG, "deteccao parada");
    return err;
}

esp_err_t wake_word_feed(const int16_t *samples, size_t count)
{
    if (s_afe_data == NULL) {
        return ESP_ERR_INVALID_STATE;
    }
    if (samples == NULL || count == 0) {
        return ESP_ERR_INVALID_ARG;
    }
    if (s_running) {
        // Duas fontes alimentando o mesmo AFE produziriam deteccao falsa.
        return ESP_ERR_INVALID_STATE;
    }

    // Consome em blocos do tamanho que o AFE espera.
    size_t offset = 0;
    while (offset + (size_t)s_feed_samples <= count) {
        s_afe->feed(s_afe_data, (int16_t *)(samples + offset));
        afe_fetch_result_t *res = s_afe->fetch_with_delay(s_afe_data, 0);
        if (res != NULL && res->wakeup_state == WAKENET_DETECTED) {
            if (s_cb != NULL) {
                s_cb(s_cb_arg);
            }
        }
        offset += (size_t)s_feed_samples;
    }
    return ESP_OK;
}
