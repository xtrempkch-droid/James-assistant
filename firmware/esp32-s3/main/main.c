// Ponto de entrada do satelite: maquina de estados do turno de voz.
//
// O ciclo e' sempre o mesmo: acorda (wake word ou botao), cumprimenta, escuta,
// pergunta ao Hub, toca a resposta, volta a dormir. Nada aqui e' reentrante:
// uma unica task conduz o estado, e os eventos (wake, botao) so' levantam
// flags. Isso e' o que permite raciocinar sobre o sistema sem lock nenhum.
//
// Sem AEC na v1. O microfone fica desligado durante qualquer playback. A ordem
// e' deliberadamente sequencial: saudacao termina, so' entao a captura abre.

#include <stdio.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/event_groups.h"

#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_task_wdt.h"
#include "esp_heap_caps.h"
#include "esp_attr.h"
#include "nvs_flash.h"
// Gerado pelo build a partir do sdkconfig: define CONFIG_JAMES_*.
#include "sdkconfig.h"
#include "driver/gpio.h"

#include "audio.h"
#include "chime.h"
#include "config.h"
#include "http_client.h"
#include "wake_word.h"
#include "wifi.h"

static const char *TAG = "main";

// Placa de referencia (ver README): BOOT e' entrada, GPIO2 e' o LED.
#define PIN_BUTTON GPIO_NUM_0
#define PIN_LED    GPIO_NUM_2

// Tempo total de espera pelo Wi-Fi no boot. Nao e' por tentativa.
#define WIFI_TIMEOUT_S 30

// Watchdog de 60 s: maior que o pior caso legitimo (30 s de captura + alguns
// segundos de playback). Abaixo disso o proprio firmware estaria saudavel.
#define TWDT_TIMEOUT_S 60

// --- VAD por energia -------------------------------------------------------
// Bloco de 100 ms: a 16 kHz, 1600 amostras de 16 bits.
#define VAD_CHUNK_MS     100
#define VAD_CHUNK_BYTES  (AUDIO_SAMPLE_RATE_IN / 10 * (AUDIO_BITS / 8))
// RMS abaixo disso e' silencio. Valor empirico para o INMP441 com ganho padrao;
// se o satelite nunca encerrar a captura, suba; se cortar a fala, desca.
#define VAD_RMS_SILENCE  500
// 2 s de silencio encerram o turno. Curto demais corta pausas de fala; longo
// demais deixa o usuario esperando.
#define VAD_SILENCE_MS   2000
// Ignora ruido de fundo antes da fala: o turno nao pode acabar nos primeiros
// 400 ms so' porque a sala estava quieta.
#define VAD_MIN_SPEECH_MS 400
// Teto absoluto, igual ao buffer alocado.
#define CAPTURE_MAX_MS   (AUDIO_MAX_CAPTURE_SECONDS * 1000)

// --- LED -------------------------------------------------------------------
typedef enum {
    LED_OFF = 0,
    LED_SOLID,
    LED_BLINK_SLOW,   // conectando
    LED_BLINK_FAST,   // pensando
    LED_BLINK_ERROR,  // erro recuperavel
} led_mode_t;

// --- Estados ---------------------------------------------------------------
typedef enum {
    ST_BOOT = 0,
    ST_WIFI_CONNECTING,
    ST_FETCHING_CHIME,
    ST_FETCHING_GREETING,
    ST_IDLE,
    ST_PLAYING_CHIME,
    ST_PLAYING_GREETING,
    ST_LISTENING,
    ST_THINKING,
    ST_PLAYING_RESPONSE,
    ST_ERROR_RECOVER,
    ST_FATAL,
} app_state_t;

static const char *const STATE_NAMES[] = {
    "BOOT", "WIFI_CONNECTING", "FETCHING_CHIME", "FETCHING_GREETING", "IDLE",
    "PLAYING_CHIME", "PLAYING_GREETING", "LISTENING", "THINKING",
    "PLAYING_RESPONSE", "ERROR_RECOVER", "FATAL",
};

static james_config_t s_cfg;
static uint8_t *s_capture;          // AUDIO_MAX_CAPTURE_BYTES, em PSRAM
static volatile led_mode_t s_led_mode;
static volatile uint32_t s_btn_count;
static volatile bool s_wake_flag;
static uint32_t s_btn_seen;
static int64_t s_btn_last_ms;
static int s_auth_failures;

// Handoff entre estados. A task de estado e' unica, entao variavel estatica e'
// mais simples (e mais honesta) que um campo em struct de contexto.
static size_t s_capture_bytes;
static james_response_t s_pending;
static bool s_wake_usable;
static bool s_wake_armed;
static uint32_t s_recover_delay_ms;

static int64_t now_ms(void)
{
    return esp_timer_get_time() / 1000;
}

// --- LED -------------------------------------------------------------------

static void led_task(void *arg)
{
    (void)arg;
    gpio_reset_pin(PIN_LED);
    gpio_set_direction(PIN_LED, GPIO_MODE_OUTPUT);

    int phase = 0;
    for (;;) {
        led_mode_t mode = s_led_mode;
        int level = 0;

        switch (mode) {
        case LED_SOLID:
            level = 1;
            break;
        case LED_BLINK_SLOW:
            // 500 ms ligado / 500 ms desligado
            level = (phase % 10) < 5;
            break;
        case LED_BLINK_FAST:
            // 100 ms ligado / 100 ms desligado
            level = (phase % 2) == 0;
            break;
        case LED_BLINK_ERROR:
            // 3 piscadas rapidas e pausa
            level = (phase % 12) < 3;
            break;
        case LED_OFF:
        default:
            level = 0;
            break;
        }

        gpio_set_level(PIN_LED, level);
        phase = (phase + 1) % 120;
        vTaskDelay(pdMS_TO_TICKS(100));
    }
}

static void led_set(led_mode_t mode)
{
    s_led_mode = mode;
}

// --- Botao -----------------------------------------------------------------
// O ISR so' incrementa um contador: nenhuma chamada de FreeRTOS, nenhuma
// alocacao, nada que dependa de contexto. O debounce fica na task.

static void IRAM_ATTR button_isr(void *arg)
{
    (void)arg;
    s_btn_count++;
}

// Consome um clique, se houver um novo. Descarta repique em menos de 300 ms.
static bool button_take_press(void)
{
    uint32_t count = s_btn_count;
    if (count == s_btn_seen) {
        return false;
    }
    s_btn_seen = count;

    int64_t t = now_ms();
    if (t - s_btn_last_ms < 300) {
        return false;
    }
    s_btn_last_ms = t;
    return true;
}

static void button_init(void)
{
    gpio_config_t cfg = {
        .pin_bit_mask = (1ULL << PIN_BUTTON),
        .mode = GPIO_MODE_INPUT,
        .pull_up_en = GPIO_PULLUP_ONLY,
        // BOOT ja' tem pull-up externo na placa; o interno so' reforca.
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_NEGEDGE,   // aperto = borda de descida
    };
    gpio_config(&cfg);

    esp_err_t err = gpio_install_isr_service(0);
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGW(TAG, "isr service: %s", esp_err_to_name(err));
        return;
    }
    gpio_isr_handler_add(PIN_BUTTON, button_isr, NULL);
    s_btn_seen = s_btn_count;
    // Sem isso, um clique nos primeiros 300 ms de vida seria descartado pelo
    // debounce, porque s_btn_last_ms comeca em 0 e o relogio tambem.
    s_btn_last_ms = -1000;
}

// --- Wake word -------------------------------------------------------------
// Chamada na task do wake word: so' levanta a flag.

static void on_wake_word(void *user_data)
{
    (void)user_data;
    s_wake_flag = true;
}

// --- Captura ---------------------------------------------------------------

static uint32_t rms_of(const uint8_t *pcm, size_t bytes)
{
    const int16_t *s = (const int16_t *)pcm;
    size_t n = bytes / sizeof(int16_t);
    if (n == 0) {
        return 0;
    }
    // int32 estoura: 1600 amostras * 32767^2 passa de 1.7e12.
    int64_t acc = 0;
    for (size_t i = 0; i < n; i++) {
        int32_t v = s[i];
        acc += (int64_t)v * v;
    }
    int64_t mean = acc / (int64_t)n;
    // Raiz aproximada por busca binaria: evita math.h e sqrt em ponto flutuante
    // dentro do loop de captura, que roda a cada 100 ms.
    uint32_t lo = 0;
    uint32_t hi = 32768;
    while (lo + 1 < hi) {
        uint32_t mid = (lo + hi) / 2;
        if ((int64_t)mid * mid <= mean) {
            lo = mid;
        } else {
            hi = mid;
        }
    }
    return lo;
}

// Captura ate' silencio, teto de tempo ou segundo clique. Devolve bytes.
static size_t capture_turn(void)
{
    audio_start_capture();

    size_t total = 0;
    uint32_t elapsed_ms = 0;
    uint32_t silence_ms = 0;
    bool spoke = false;

    while (elapsed_ms < CAPTURE_MAX_MS
           && total + VAD_CHUNK_BYTES <= AUDIO_MAX_CAPTURE_BYTES) {
        esp_task_wdt_reset();

        size_t got = audio_read_capture(s_capture + total, VAD_CHUNK_BYTES,
                                        pdMS_TO_TICKS(VAD_CHUNK_MS * 2));
        if (got == 0) {
            // Stream buffer vazio: nao conta como silencio, senao uma pausa do
            // driver encerraria o turno.
            vTaskDelay(pdMS_TO_TICKS(10));
            continue;
        }

        total += got;
        uint32_t chunk_ms = (uint32_t)(got * 1000 / (AUDIO_SAMPLE_RATE_IN * 2));
        elapsed_ms += chunk_ms;

        uint32_t rms = rms_of(s_capture + total - got, got);
        if (rms >= VAD_RMS_SILENCE) {
            spoke = true;
            silence_ms = 0;
        } else {
            silence_ms += chunk_ms;
        }

        // Push-to-talk: o segundo clique encerra na hora.
        if (button_take_press()) {
            ESP_LOGI(TAG, "captura encerrada pelo botao");
            break;
        }

        if (spoke && elapsed_ms >= VAD_MIN_SPEECH_MS
            && silence_ms >= VAD_SILENCE_MS) {
            ESP_LOGI(TAG, "silencio de %u ms; fim do turno", (unsigned)silence_ms);
            break;
        }

        if (!spoke && elapsed_ms >= VAD_MIN_SPEECH_MS + VAD_SILENCE_MS) {
            ESP_LOGI(TAG, "nenhuma fala detectada; descartando turno");
            total = 0;
            break;
        }
    }

    audio_stop_capture();

    // 16-bit mono: bytes impares nao formam amostra completa.
    total &= ~(size_t)1;
    ESP_LOGI(TAG, "capturado %u bytes (%u ms)", (unsigned)total,
             (unsigned)(total * 1000 / (AUDIO_SAMPLE_RATE_IN * 2)));
    s_capture_bytes = total;
    return total;
}

// --- Playback --------------------------------------------------------------

// Desliga o mic antes e religa depois: sem isso o AFE processaria a propria
// voz do satelite e o proximo turno comecaria com eco no buffer.
static void play_locked(const char *name_or_null, const uint8_t *wav, size_t len)
{
    audio_mute_mic(true);
    esp_err_t err;
    if (wav != NULL) {
        err = chime_play_wav(wav, len);
        if (err != ESP_OK) {
            ESP_LOGW(TAG, "playback falhou: %s", esp_err_to_name(err));
        }
    } else if (name_or_null != NULL) {
        err = chime_play_cached(name_or_null);
        if (err == ESP_ERR_NOT_FOUND) {
            ESP_LOGW(TAG, "%s nao esta no cache; seguindo sem audio",
                     name_or_null);
        } else if (err != ESP_OK) {
            ESP_LOGW(TAG, "playback de %s falhou: %s", name_or_null,
                     esp_err_to_name(err));
        }
    }
    // Deixa o DMA esvaziar antes de abrir o microfone: o MAX98357A ainda tem
    // amostras na fila quando i2s_channel_write retorna.
    vTaskDelay(pdMS_TO_TICKS(120));
    audio_mute_mic(false);
    esp_task_wdt_reset();
}

// --- Tratamento de erro do /v1/ask ----------------------------------------

// Devolve o proximo estado. Segue a tabela de erros do protocol.md.
// O tempo de espera vai para s_recover_delay_ms, que ST_ERROR_RECOVER consome:
// esperar aqui dentro manteria o LED congelado no modo "pensando".
static app_state_t handle_ask_error(const james_response_t *resp, esp_err_t err)
{
    if (err != ESP_OK) {
        // Falha de transporte: mesmo tratamento do 503.
        ESP_LOGW(TAG, "sem resposta do Hub (%s); tentando de novo em 5 s",
                 esp_err_to_name(err));
        s_recover_delay_ms = 5000;
        return ST_ERROR_RECOVER;
    }

    switch (resp->status) {
    case 401:
        s_auth_failures++;
        ESP_LOGE(TAG, "chave recusada: %s %s", resp->error, resp->detail);
        // Backoff 5, 10, 30 s. Insistir em loop apertado com chave errada so'
        // enche o log do Hub; corrigir exige regravar a NVS e reiniciar.
        s_recover_delay_ms = (s_auth_failures == 1) ? 5000
                           : (s_auth_failures == 2) ? 10000 : 30000;
        return ST_ERROR_RECOVER;

    case 403:
        ESP_LOGE(TAG, "device desabilitado no Hub: %s %s",
                 resp->error, resp->detail);
        return ST_FATAL;

    case 409:
        // Janela ja' aberta. A proxima tentativa cai na mesma janela, que e'
        // exatamente o desejado: o contexto do dialogo continua.
        ESP_LOGW(TAG, "janela ja' aberta (%s); repetindo", resp->detail);
        s_recover_delay_ms = 200;
        return ST_ERROR_RECOVER;

    case 413:
        ESP_LOGE(TAG, "audio grande demais (%s); encurtando o proximo turno",
                 resp->detail);
        s_recover_delay_ms = 500;
        return ST_ERROR_RECOVER;

    case 429: {
        int wait_s = resp->retry_after_s > 0 ? resp->retry_after_s : 3;
        ESP_LOGW(TAG, "fila cheia; esperando %d s", wait_s);
        // Nao ha som de "ocupado" dedicado na v1: o chime serve de aviso.
        play_locked("confirm", NULL, 0);
        s_recover_delay_ms = (uint32_t)wait_s * 1000;
        return ST_ERROR_RECOVER;
    }

    case 400:
        ESP_LOGE(TAG, "corpo recusado (%s %s); o audio nao e' re-tentado",
                 resp->error, resp->detail);
        s_recover_delay_ms = 500;
        return ST_ERROR_RECOVER;

    default:
        ESP_LOGW(TAG, "status %d (%s %s); tentando de novo em 5 s",
                 resp->status, resp->error, resp->detail);
        s_recover_delay_ms = 5000;
        return ST_ERROR_RECOVER;
    }
}

// --- Maquina de estados ----------------------------------------------------

static void state_task(void *arg)
{
    (void)arg;
    app_state_t st = ST_BOOT;
    app_state_t next = ST_BOOT;

    esp_task_wdt_add(NULL);

    for (;;) {
        esp_task_wdt_reset();
        if (st != next) {
            ESP_LOGI(TAG, "%s -> %s", STATE_NAMES[st], STATE_NAMES[next]);
            st = next;
        }

        switch (st) {
        case ST_BOOT:
            led_set(LED_SOLID);
            next = ST_WIFI_CONNECTING;
            break;

        case ST_WIFI_CONNECTING:
            // Chega aqui do boot ou de uma queda de rede no ocio. Nos dois
            // casos o wake word nao pode continuar lendo o I2S.
            if (s_wake_armed) {
                wake_word_stop();
                s_wake_armed = false;
            }
            led_set(LED_BLINK_SLOW);
            ESP_LOGI(TAG, "conectando no Wi-Fi '%s'", s_cfg.wifi_ssid);
            if (wifi_connect_blocking(s_cfg.wifi_ssid, s_cfg.wifi_password,
                                      WIFI_TIMEOUT_S) != ESP_OK) {
                // Sem rede o satelite e' um peso de papel: insiste para sempre,
                // com o LED lento sinalizando o motivo.
                ESP_LOGE(TAG, "Wi-Fi indisponivel; nova tentativa em 10 s");
                vTaskDelay(pdMS_TO_TICKS(10000));
                next = ST_WIFI_CONNECTING;
                break;
            }
            next = ST_FETCHING_CHIME;
            break;

        case ST_FETCHING_CHIME:
            led_set(LED_BLINK_SLOW);
            // Busca chime e saudacao de uma vez (duas requisicoes GET).
            chime_refresh(s_cfg.device_id);
            next = ST_PLAYING_CHIME;
            break;

        case ST_PLAYING_CHIME:
            // So' o chime no boot. A saudacao nao e' anuncio de ligado: ela
            // pertence ao turno, e toca-la aqui faria o satelite cumprimentar
            // sozinho no meio da sala.
            led_set(LED_OFF);
            play_locked("confirm", NULL, 0);
            next = ST_IDLE;
            break;

        case ST_FETCHING_GREETING:
            // So' chega aqui quando o cache nao tem saudacao: o Hub respondeu
            // 204 no boot. Vale tentar de novo, o cache do servidor pode ter
            // sido populado depois.
            led_set(LED_BLINK_SLOW);
            chime_refresh(s_cfg.device_id);
            next = ST_PLAYING_GREETING;
            break;

        case ST_PLAYING_GREETING:
            led_set(LED_OFF);
            play_locked("greeting", NULL, 0);
            next = ST_LISTENING;
            break;

        case ST_IDLE: {
            led_set(LED_OFF);
            s_wake_flag = false;

            // Arma a deteccao uma vez. Depois de cada turno ela e' desarmada e
            // rearmada aqui, porque a captura precisa do I2S so' para ela.
            if (s_wake_usable && !s_wake_armed) {
                if (wake_word_start() == ESP_OK) {
                    s_wake_armed = true;
                } else {
                    ESP_LOGW(TAG, "wake word nao rearmou; so' o botao");
                }
            }

            // Espera ate' 200 ms por um evento. O timeout existe para checar
            // Wi-Fi e watchdog: sem ele a task ficaria parada por horas sem
            // perceber uma queda de rede.
            bool triggered = false;
            for (int i = 0; i < 20; i++) {
                if (s_wake_flag) {
                    ESP_LOGI(TAG, "turno iniciado pelo wake word");
                    triggered = true;
                    break;
                }
                if (button_take_press()) {
                    ESP_LOGI(TAG, "turno iniciado pelo botao");
                    triggered = true;
                    break;
                }
                esp_task_wdt_reset();
                vTaskDelay(pdMS_TO_TICKS(10));
            }

            if (!triggered) {
                // Checa a rede no ocio. Sem isto o satelite so' descobriria a
                // queda no proximo turno, depois de ja' ter falhado o POST.
                if (!wifi_is_connected()) {
                    ESP_LOGW(TAG, "rede caiu; reconectando");
                    next = ST_WIFI_CONNECTING;
                    break;
                }
                // Nada aconteceu: continua ocioso. Sem isso o satelite
                // comecaria a escutar sozinho 5 vezes por segundo.
                next = ST_IDLE;
                break;
            }

            // Libera o I2S RX antes de qualquer playback: dois leitores no
            // mesmo stream dividiriam o audio e a captura sairia picotada.
            if (s_wake_armed) {
                wake_word_stop();
                s_wake_armed = false;
            }

            // protocol.md passo 3: a saudacao pertence ao turno. Se ainda nao
            // estiver em cache (Hub respondeu 204 no boot), busca primeiro.
            next = chime_have("greeting") ? ST_PLAYING_GREETING
                                          : ST_FETCHING_GREETING;
            break;
        }

        case ST_LISTENING:
            led_set(LED_SOLID);
            if (capture_turn() == 0) {
                next = ST_IDLE;
                break;
            }
            next = ST_THINKING;
            break;

        case ST_THINKING: {
            led_set(LED_BLINK_FAST);

            james_response_free(&s_pending);

            // response_mode "audio_stream" e' o nome do GDS; o Hub aceita o
            // alias e devolve WAV completo em response_audio_b64.
            esp_err_t err = james_ask_audio(s_capture, s_capture_bytes,
                                            "audio_stream", NULL, &s_pending);
            if (err != ESP_OK || !s_pending.ok) {
                next = handle_ask_error(&s_pending, err);
                james_response_free(&s_pending);
                break;
            }

            ESP_LOGI(TAG, "resposta: %s",
                     s_pending.text[0] ? s_pending.text : "(sem texto)");
            next = ST_PLAYING_RESPONSE;
            break;
        }

        case ST_PLAYING_RESPONSE:
            led_set(LED_OFF);
            if (s_pending.audio != NULL && s_pending.audio_len > 0) {
                play_locked(NULL, s_pending.audio, s_pending.audio_len);
            } else {
                // Modo texto ou Hub sem TTS: nao ha o que tocar.
                ESP_LOGW(TAG, "resposta sem audio");
            }
            james_response_free(&s_pending);
            s_auth_failures = 0;
            next = ST_IDLE;
            break;

        case ST_ERROR_RECOVER:
            led_set(LED_BLINK_ERROR);
            // Espera em fatias de 100 ms para o LED piscar e o watchdog bater.
            {
                uint32_t remaining = s_recover_delay_ms;
                while (remaining > 0) {
                    esp_task_wdt_reset();
                    uint32_t step = remaining > 100 ? 100 : remaining;
                    vTaskDelay(pdMS_TO_TICKS(step));
                    remaining -= step;
                }
                s_recover_delay_ms = 0;
            }
            next = ST_IDLE;
            break;

        case ST_FATAL:
            // 403: o device foi desabilitado no Hub. Nao adianta re-tentar:
            // precisa de reconfiguracao no servidor. LED fixo para o operador
            // achar o satelite, e nada de reiniciar em loop.
            led_set(LED_SOLID);
            ESP_LOGE(TAG, "estado fatal: reconfigurar o device no Hub");
            for (;;) {
                esp_task_wdt_reset();
                vTaskDelay(pdMS_TO_TICKS(1000));
            }
            break;

        default:
            next = ST_IDLE;
            break;
        }
    }
}

// Inicializa a particao NVS. config_init() so' abre o namespace: sem esta
// chamada, nvs_open() falha com ESP_ERR_NVS_NOT_INITIALIZED numa placa virgem.
//
// ESP_ERR_NVS_NO_FREE_PAGES e ESP_ERR_NVS_NEW_VERSION_FOUND vem daqui, nao do
// nvs_open(): acontecem em flash virgem ou apos downgrade de versao do IDF.
// Apagar e reinicializar no mesmo boot evita um reboot extra no campo.
static esp_err_t init_nvs(void)
{
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_LOGW(TAG, "NVS precisa ser apagada (%s); apagando e recriando",
                 esp_err_to_name(err));
        esp_err_t e2 = nvs_flash_erase();
        if (e2 != ESP_OK) {
            ESP_LOGE(TAG, "nvs_flash_erase: %s", esp_err_to_name(e2));
            return e2;
        }
        err = nvs_flash_init();
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "nvs_flash_init: %s", esp_err_to_name(err));
    }
    return err;
}

// Falha fatal: pisca o LED e para. Sem mensagem propria porque o motivo ja'
// foi logado com ESP_LOGE no ponto de chamada, com o nome do subsistema.
static void halt_blink(void)
{
    led_set(LED_BLINK_ERROR);
    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}

void app_main(void)
{
    char missing[128];

    ESP_LOGI(TAG, "James-assistant satellite, device_id a definir");
    led_set(LED_SOLID);

    // A task do LED vem primeiro de proposito: os caminhos fatais abaixo
    // sinalizam o erro pelo LED e travam. Criada no fim, o LED ficaria apagado
    // exatamente quando o operador mais precisa dele.
    if (xTaskCreate(led_task, "led", 2048, NULL, 2, NULL) != pdPASS) {
        ESP_LOGE(TAG, "nao consegui criar a task do LED; seguindo sem LED");
    }

    esp_err_t err = init_nvs();
    if (err != ESP_OK) {
        // Sem NVS nao ha' configuracao: nao adianta seguir.
        halt_blink();
    }

    err = config_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "config_init: %s", esp_err_to_name(err));
    }

    err = config_load(&s_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "config_load: %s", esp_err_to_name(err));
    }

    if (!config_is_complete(&s_cfg)) {
        config_describe_missing(&s_cfg, missing, sizeof(missing));
        ESP_LOGE(TAG, "configuracao incompleta: %s", missing);
        ESP_LOGE(TAG, "rode 'idf.py menuconfig' ou grave a NVS e reinicie");
        // Falha fatal de proposito: sem api_key o satelite so' produz 401.
        halt_blink();
    }

    ESP_LOGI(TAG, "device_id: %s, Hub: %s", s_cfg.device_id, s_cfg.hub_url);

    // Forma do IDF >= 5.1 (struct de config). Na 5.0 a assinatura era
    // esp_task_wdt_init(timeout_s, panic). O idf_component.yml exige >= 5.1.
    esp_task_wdt_config_t wdt_cfg = {
        .timeout_ms = TWDT_TIMEOUT_S * 1000,
        .idle_core_mask = 0,
        .trigger_panic = true,
    };
    esp_err_t wdt_err = esp_task_wdt_init(&wdt_cfg);
    if (wdt_err == ESP_ERR_INVALID_STATE) {
        // Ja' inicializado pelo CONFIG_ESP_TASK_WDT_INIT: so' ajusta o timeout.
        wdt_err = esp_task_wdt_reconfigure(&wdt_cfg);
    }
    if (wdt_err != ESP_OK) {
        ESP_LOGW(TAG, "task wdt: %s", esp_err_to_name(wdt_err));
    }

    // O acumulador de 960 KB vai para PSRAM. Se nao houver PSRAM (modulo sem
    // R8), cai para o heap interno e provavelmente falha: melhor falhar aqui,
    // com mensagem clara, do que no meio do primeiro turno.
    s_capture = heap_caps_malloc(AUDIO_MAX_CAPTURE_BYTES,
                                 MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (s_capture == NULL) {
        ESP_LOGE(TAG, "PSRAM insuficiente: %u bytes para %d s de audio",
                 AUDIO_MAX_CAPTURE_BYTES, AUDIO_MAX_CAPTURE_SECONDS);
        ESP_LOGE(TAG, "confira CONFIG_SPIRAM e o modulo (N16R8), nao N16R2");
        halt_blink();
    }

    if (audio_init() != ESP_OK) {
        ESP_LOGE(TAG, "audio_init falhou");
        halt_blink();
    }

    // Cache e' opcional: sem particao FAT o satelite busca no Hub a cada boot.
    if (chime_init() != ESP_OK) {
        ESP_LOGW(TAG, "sem cache local de chime/saudacao");
    }

    // CONFIG_JAMES_HUB_TIMEOUT_S e' o default de compilacao do Kconfig. 60 s
    // cobre um LLM lento em CPU; abaixo disso o Hub derrubaria turnos validos.
    if (james_http_init(s_cfg.hub_url, s_cfg.api_key,
                        CONFIG_JAMES_HUB_TIMEOUT_S) != ESP_OK) {
        ESP_LOGE(TAG, "configuracao HTTP invalida (hub_url/api_key)");
        halt_blink();
    }

    // Wake word e' opcional: sem modelo o botao ainda abre o turno.
    if (wake_word_init(on_wake_word, NULL) == ESP_OK) {
        s_wake_usable = true;
    } else {
        ESP_LOGW(TAG, "wake word indisponivel; use o botao BOOT");
    }

    button_init();

    // Prioridade 5, pilha 8 KB: a task chama HTTP (mbedtls base64 aloca na
    // pilha) e faz o parse de cJSON, ambos com uso nao trivial.
    if (xTaskCreate(state_task, "state", 8192, NULL, 5, NULL) != pdPASS) {
        ESP_LOGE(TAG, "nao consegui criar a task de estado");
        esp_restart();
    }
}
