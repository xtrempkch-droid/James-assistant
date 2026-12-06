#include "wifi.h"

#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/event_groups.h"

#include "esp_log.h"
#include "esp_wifi.h"
#include "esp_netif.h"
#include "esp_event.h"

static const char *TAG = "wifi";

#define WIFI_CONNECTED_BIT BIT0
#define WIFI_FAILED_BIT    BIT1

// 5 tentativas: cobre queda momentanea de AP sem travar o boot por minutos.
#define MAX_RETRIES 5
// Backoff 1, 2, 4, 8 s. O ultimo repete; nao cresce sem limite.
#define BACKOFF_MAX_MS 8000

static EventGroupHandle_t s_events;
static bool s_connected;
static bool s_stack_up;
static int s_retry;

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data);

// Registra os handlers uma unica vez: wifi_connect_blocking pode ser chamado
// varias vezes (reconexao), e duplicar handlers vazaria memoria do event loop.
static esp_err_t stack_init_once(void)
{
    if (s_stack_up) {
        return ESP_OK;
    }

    esp_err_t err = esp_netif_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_netif_init: %s", esp_err_to_name(err));
        return err;
    }

    err = esp_event_loop_create_default();
    if (err != ESP_OK && err != ESP_ERR_INVALID_STATE) {
        ESP_LOGE(TAG, "event loop: %s", esp_err_to_name(err));
        return err;
    }

    if (esp_netif_create_default_wifi_sta() == NULL) {
        ESP_LOGE(TAG, "esp_netif_create_default_wifi_sta falhou");
        return ESP_FAIL;
    }

    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    err = esp_wifi_init(&cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "esp_wifi_init: %s", esp_err_to_name(err));
        return err;
    }

    err = esp_event_handler_instance_register(WIFI_EVENT, ESP_EVENT_ANY_ID,
                                              on_event, NULL, NULL);
    if (err == ESP_OK) {
        err = esp_event_handler_instance_register(IP_EVENT, IP_EVENT_STA_GOT_IP,
                                                  on_event, NULL, NULL);
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "registro de handler: %s", esp_err_to_name(err));
        return err;
    }

    s_stack_up = true;
    return ESP_OK;
}

static void on_event(void *arg, esp_event_base_t base, int32_t id, void *data)
{
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();
        return;
    }

    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        s_connected = false;
        if (s_retry < MAX_RETRIES) {
            // Delay dentro do handler de proposito: a task de eventos do Wi-Fi
            // nao serve outra coisa no satelite, e o backoff evita martelar o
            // AP (que costuma banir clientes por excesso de associacao).
            int delay_ms = (1 << s_retry) * 1000;
            if (delay_ms > BACKOFF_MAX_MS) {
                delay_ms = BACKOFF_MAX_MS;
            }
            s_retry++;
            ESP_LOGW(TAG, "desconectado; tentativa %d/%d em %d ms",
                     s_retry, MAX_RETRIES, delay_ms);
            vTaskDelay(pdMS_TO_TICKS(delay_ms));
            esp_wifi_connect();
        } else {
            ESP_LOGE(TAG, "sem conexao apos %d tentativas", MAX_RETRIES);
            xEventGroupSetBits(s_events, WIFI_FAILED_BIT);
        }
        return;
    }

    if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)data;
        // Loga IP e RSSI (uteis para diagnosticar); nunca a senha.
        ESP_LOGI(TAG, "IP obtido: " IPSTR, IP2STR(&ev->ip_info.ip));
        wifi_ap_record_t ap;
        if (esp_wifi_sta_get_ap_info(&ap) == ESP_OK) {
            ESP_LOGI(TAG, "AP: %s canal %d RSSI %d dBm",
                     ap.ssid, ap.primary, ap.rssi);
        }
        s_retry = 0;
        s_connected = true;
        xEventGroupSetBits(s_events, WIFI_CONNECTED_BIT);
    }
}

esp_err_t wifi_connect_blocking(const char *ssid, const char *password, int timeout_s)
{
    if (ssid == NULL || ssid[0] == '\0') {
        return ESP_ERR_INVALID_ARG;
    }

    esp_err_t err = stack_init_once();
    if (err != ESP_OK) {
        return err;
    }

    if (s_events == NULL) {
        s_events = xEventGroupCreate();
        if (s_events == NULL) {
            return ESP_ERR_NO_MEM;
        }
    }
    xEventGroupClearBits(s_events, WIFI_CONNECTED_BIT | WIFI_FAILED_BIT);
    s_retry = 0;
    s_connected = false;

    wifi_config_t wc;
    memset(&wc, 0, sizeof(wc));
    // strncpy + NUL manual: o campo do IDF nao garante terminador.
    strncpy((char *)wc.sta.ssid, ssid, sizeof(wc.sta.ssid) - 1);
    if (password != NULL) {
        strncpy((char *)wc.sta.password, password, sizeof(wc.sta.password) - 1);
    }
    // threshold authmode: aceita WPA2/WPA3 e redes abertas conforme a senha.
    wc.sta.threshold.authmode = (password != NULL && password[0] != '\0')
                                    ? WIFI_AUTH_WPA2_PSK : WIFI_AUTH_OPEN;

    err = esp_wifi_set_mode(WIFI_MODE_STA);
    if (err == ESP_OK) {
        err = esp_wifi_set_config(WIFI_IF_STA, &wc);
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "configuracao do Wi-Fi falhou: %s", esp_err_to_name(err));
        return err;
    }

    err = esp_wifi_start();
    if (err != ESP_OK && err != ESP_ERR_WIFI_CONN) {
        ESP_LOGE(TAG, "esp_wifi_start: %s", esp_err_to_name(err));
        return err;
    }

    ESP_LOGI(TAG, "conectando em '%s' (timeout %d s)", ssid, timeout_s);

    EventBits_t bits = xEventGroupWaitBits(
        s_events, WIFI_CONNECTED_BIT | WIFI_FAILED_BIT,
        pdFALSE, pdFALSE, pdMS_TO_TICKS(timeout_s * 1000));

    if (bits & WIFI_CONNECTED_BIT) {
        return ESP_OK;
    }
    if (bits & WIFI_FAILED_BIT) {
        return ESP_FAIL;
    }
    ESP_LOGE(TAG, "timeout de %d s sem IP", timeout_s);
    return ESP_ERR_TIMEOUT;
}

bool wifi_is_connected(void)
{
    return s_connected;
}
