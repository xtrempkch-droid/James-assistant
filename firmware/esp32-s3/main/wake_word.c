// Deteccao de wake word via AFE do esp-sr.
//
// Escrito contra a API do esp-sr 1.9.x (a versao que o component manager
// resolve para IDF 5.1). Nesta versao:
//   - o handle e' `const esp_afe_sr_iface_t *` (ESP_AFE_SR_HANDLE e' const);
//   - create_from_config recebe afe_config_t* nao-const;
//   - o fetch e' `fetch(afe)` sem timeout e BLOQUEIA ate' haver um frame;
//   - afe_config_t nao tem `audio_format`; o formato vem de pcm_config;
//   - os modelos vivem numa particao flash rotulada "model".
// Se o esp-sr for atualizado para 2.x, este e' o unico arquivo a revisar.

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
// ESP_WN_PREFIX mora aqui, nao em model_path.h.
#include "esp_wn_models.h"
#include "model_path.h"

static const char *TAG = "wake";

// 4 KB: feed/fetch do AFE alocam pouco na pilha, mas o esp-sr usa VLA em
// alguns caminhos internos.
#define WW_TASK_STACK 4096
// Prioridade abaixo do I2S (6) e acima da state machine (5): o DMA nao pode
// esperar, e a deteccao e' o que acorda o sistema.
#define WW_TASK_PRIO 5

static const esp_afe_sr_iface_t *s_afe;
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

    const size_t feed_bytes = (size_t)s_feed_samples * sizeof(int16_t);
    int16_t *feed = heap_caps_malloc(feed_bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (feed == NULL) {
        // get_feed_chunksize costuma dar ~512 amostras (32 ms), entao 1 a 2 KB
        // cabem no heap interno mesmo sem PSRAM.
        feed = malloc(feed_bytes);
    }
    if (feed == NULL) {
        ESP_LOGE(TAG, "sem memoria para o buffer de feed (%d amostras)", s_feed_samples);
        vTaskDelete(NULL);
        return;
    }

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

        // fetch bloqueia ate' haver um frame processado. Roda nesta task, que
        // e' dedicada justamente para isso.
        afe_fetch_result_t *res = s_afe->fetch(s_afe_data);
        if (res == NULL) {
            continue;
        }
        if (res->ret_value != 0) {
            ESP_LOGW(TAG, "fetch retornou %d", res->ret_value);
            continue;
        }

        // WAKENET_DETECTED = 1 (a palavra foi detectada).
        // WAKENET_CHANNEL_VERIFIED = -1 (canal confirmado, sem nova deteccao).
        if (res->wakeup_state == WAKENET_DETECTED) {
            ESP_LOGI(TAG, "wake word detectada (indice %d, modelo %d)",
                     res->wake_word_index, res->wakenet_model_index);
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
        // Sem a particao "model" gravada nao ha' wake word. O satelite
        // continua funcionando pelo botao BOOT.
        ESP_LOGE(TAG, "esp_srmodel_init falhou: particao 'model' ausente ou vazia");
        return ESP_ERR_NOT_FOUND;
    }

    char *wn_name = esp_srmodel_filter(s_models, ESP_WN_PREFIX, NULL);
    if (wn_name == NULL) {
        ESP_LOGE(TAG, "nenhum modelo WakeNet na particao; habilite ESP-SR -> Wake Word Engine");
        return ESP_ERR_NOT_FOUND;
    }
    ESP_LOGI(TAG, "modelo de wake word: %s", wn_name);

    s_afe = &ESP_AFE_SR_HANDLE;

    afe_config_t cfg = AFE_CONFIG_DEFAULT();
    cfg.wakenet_model_name = wn_name;
    cfg.wakenet_mode = DET_MODE_90;   // 90% de deteccao: bom para "Hi ESP"

    // Sem AEC na v1: zero canais de referencia. O default do AFE e' 2 canais
    // (1 mic + 1 ref) porque assume AEC ligado; manter isso com aec_init=false
    // faria o feed esperar amostras que nunca chegam.
    cfg.pcm_config.total_ch_num = 1;
    cfg.pcm_config.mic_num = 1;
    cfg.pcm_config.ref_num = 0;
    cfg.pcm_config.sample_rate = AUDIO_SAMPLE_RATE_IN;

    cfg.aec_init = false;
    cfg.se_init = false;      // supressao de eco: nao faz sentido sem AEC
    cfg.vad_init = false;     // VAD e' feito por energia em main.c
    cfg.wakenet_init = true;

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
        afe_fetch_result_t *res = s_afe->fetch(s_afe_data);
        if (res != NULL && res->wakeup_state == WAKENET_DETECTED) {
            if (s_cb != NULL) {
                s_cb(s_cb_arg);
            }
        }
        offset += (size_t)s_feed_samples;
    }
    return ESP_OK;
}
