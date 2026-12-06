#include "config.h"

#include <string.h>
#include <stdio.h>

#include "sdkconfig.h"
#include "esp_log.h"
#include "nvs.h"
#include "nvs_flash.h"

static const char *TAG = "config";
static const char *NVS_NAMESPACE = "james";

// Chaves de NVS. Curtas de proposito: o nome compoe o espaco da particao.
static const char *KEY_SSID = "wifi_ssid";
static const char *KEY_PASS = "wifi_pass";
static const char *KEY_URL = "hub_url";
static const char *KEY_APIKEY = "api_key";
static const char *KEY_DEVID = "device_id";

// Copia com truncamento seguro: garante NUL e nao escreve alem de dst_size.
static void copy_str(char *dst, size_t dst_size, const char *src)
{
    if (dst_size == 0) {
        return;
    }
    if (src == NULL) {
        dst[0] = '\0';
        return;
    }
    size_t len = strlen(src);
    if (len >= dst_size) {
        len = dst_size - 1;
    }
    memcpy(dst, src, len);
    dst[len] = '\0';
}

esp_err_t config_init(void)
{
    // Abre e fecha: so' confirma que o namespace pode ser criado. A particao
    // precisa ter sido inicializada com nvs_flash_init() antes (main.c faz).
    nvs_handle_t handle;
    esp_err_t err = nvs_open(NVS_NAMESPACE, NVS_READWRITE, &handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "nvs_open falhou: %s", esp_err_to_name(err));
        return err;
    }
    nvs_close(handle);
    return ESP_OK;
}

// Le uma chave string. Ausente nao e' erro: mantem o default ja em dst.
static void load_str(nvs_handle_t handle, const char *key, char *dst, size_t dst_size)
{
    size_t len = dst_size;
    esp_err_t err = nvs_get_str(handle, key, dst, &len);
    if (err == ESP_ERR_NVS_NOT_FOUND) {
        ESP_LOGD(TAG, "NVS sem '%s'; usando default de compilacao", key);
        return;
    }
    if (err == ESP_ERR_NVS_INVALID_LENGTH) {
        // Valor gravado maior que o campo: descarta em vez de truncar, porque
        // truncar uma URL ou uma chave geraria erro silencioso depois.
        ESP_LOGW(TAG, "'%s' em NVS e' maior que o campo (%u bytes); mantendo default",
                 key, (unsigned)dst_size);
        return;
    }
    if (err != ESP_OK) {
        ESP_LOGW(TAG, "leitura de '%s' falhou: %s", key, esp_err_to_name(err));
    }
}

esp_err_t config_load(james_config_t *out)
{
    if (out == NULL) {
        return ESP_ERR_INVALID_ARG;
    }

    memset(out, 0, sizeof(*out));

    // Defaults de compilacao. config_is_complete decide se servem.
    copy_str(out->wifi_ssid, sizeof(out->wifi_ssid), CONFIG_JAMES_WIFI_SSID);
    copy_str(out->wifi_password, sizeof(out->wifi_password), CONFIG_JAMES_WIFI_PASSWORD);
    copy_str(out->hub_url, sizeof(out->hub_url), CONFIG_JAMES_HUB_URL);
    copy_str(out->api_key, sizeof(out->api_key), CONFIG_JAMES_API_KEY);
    copy_str(out->device_id, sizeof(out->device_id), CONFIG_JAMES_DEVICE_ID);

    nvs_handle_t handle;
    esp_err_t err = nvs_open(NVS_NAMESPACE, NVS_READONLY, &handle);
    if (err == ESP_ERR_NVS_NOT_FOUND) {
        // Namespace ainda nao existe: primeiro boot. Defaults bastam.
        ESP_LOGI(TAG, "NVS vazia; usando defaults de compilacao");
        return ESP_OK;
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "nvs_open (leitura) falhou: %s", esp_err_to_name(err));
        return err;
    }

    load_str(handle, KEY_SSID, out->wifi_ssid, sizeof(out->wifi_ssid));
    load_str(handle, KEY_PASS, out->wifi_password, sizeof(out->wifi_password));
    load_str(handle, KEY_URL, out->hub_url, sizeof(out->hub_url));
    load_str(handle, KEY_APIKEY, out->api_key, sizeof(out->api_key));
    load_str(handle, KEY_DEVID, out->device_id, sizeof(out->device_id));
    nvs_close(handle);

    // Log sem segredo: SSID, URL e device sao operacionais; a senha e a chave
    // nunca aparecem, nem em DEBUG.
    ESP_LOGI(TAG, "config: ssid='%s' hub='%s' device='%s' api_key=%s",
             out->wifi_ssid, out->hub_url, out->device_id,
             out->api_key[0] ? "definida" : "AUSENTE");
    return ESP_OK;
}

esp_err_t config_save(const james_config_t *cfg)
{
    if (cfg == NULL) {
        return ESP_ERR_INVALID_ARG;
    }

    nvs_handle_t handle;
    esp_err_t err = nvs_open(NVS_NAMESPACE, NVS_READWRITE, &handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "nvs_open (escrita) falhou: %s", esp_err_to_name(err));
        return err;
    }

    // Grava todas as chaves e so' faz commit no fim: ou tudo entra, ou nada.
    err = nvs_set_str(handle, KEY_SSID, cfg->wifi_ssid);
    if (err == ESP_OK) {
        err = nvs_set_str(handle, KEY_PASS, cfg->wifi_password);
    }
    if (err == ESP_OK) {
        err = nvs_set_str(handle, KEY_URL, cfg->hub_url);
    }
    if (err == ESP_OK) {
        err = nvs_set_str(handle, KEY_APIKEY, cfg->api_key);
    }
    if (err == ESP_OK) {
        err = nvs_set_str(handle, KEY_DEVID, cfg->device_id);
    }
    if (err == ESP_OK) {
        err = nvs_commit(handle);
    }
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "gravacao da config falhou: %s", esp_err_to_name(err));
    } else {
        ESP_LOGI(TAG, "config gravada em NVS");
    }
    nvs_close(handle);
    return err;
}

static bool has_scheme(const char *url)
{
    return strncmp(url, "http://", 7) == 0 || strncmp(url, "https://", 8) == 0;
}

bool config_is_complete(const james_config_t *cfg)
{
    if (cfg == NULL) {
        return false;
    }
    // device_id nao entra no protocolo, mas sem ele a saudacao sai errada,
    // entao conta como obrigatorio.
    return cfg->wifi_ssid[0] != '\0' &&
           cfg->hub_url[0] != '\0' &&
           has_scheme(cfg->hub_url) &&
           cfg->api_key[0] != '\0' &&
           cfg->device_id[0] != '\0';
}

void config_describe_missing(const james_config_t *cfg, char *out, size_t out_len)
{
    if (out == NULL || out_len == 0) {
        return;
    }
    out[0] = '\0';
    if (cfg == NULL) {
        snprintf(out, out_len, "config nula");
        return;
    }

    // Monta a lista separada por ", " sem estourar o buffer.
    size_t used = 0;
    const char *items[5] = {0};
    int count = 0;

    if (cfg->wifi_ssid[0] == '\0') {
        items[count++] = "wifi_ssid";
    }
    if (cfg->hub_url[0] == '\0' || !has_scheme(cfg->hub_url)) {
        items[count++] = "hub_url";
    }
    if (cfg->api_key[0] == '\0') {
        items[count++] = "api_key";
    }
    if (cfg->device_id[0] == '\0') {
        items[count++] = "device_id";
    }
    if (count == 0) {
        snprintf(out, out_len, "ok");
        return;
    }

    used = (size_t)snprintf(out, out_len, "faltando: ");
    for (int i = 0; i < count; i++) {
        if (used >= out_len) {
            break;
        }
        int written = snprintf(out + used, out_len - used, "%s%s",
                               i ? ", " : "", items[i]);
        if (written < 0) {
            break;
        }
        used += (size_t)written;
    }
}
