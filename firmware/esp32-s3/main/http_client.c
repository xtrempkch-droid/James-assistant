#include "http_client.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

#include "esp_log.h"
#include "esp_http_client.h"
#include "esp_heap_caps.h"

#include "cJSON.h"
#include "mbedtls/base64.h"

static const char *TAG = "http";

// O Hub recusa body acima de 10 MB (413). 30 s de PCM a 16 kHz da' 960 KB, que
// em base64 vira ~1.28 MB, entao 2 MB de folga cobre qualquer turno valido.
#define JAMES_MAX_REQUEST   (2 * 1024 * 1024)
// Resposta com audio: WAV de 24 kHz, ate uns 30 s, mais base64. 8 MB cobre com
// margem e ainda cabe em PSRAM ao lado do buffer de captura.
#define JAMES_MAX_RESPONSE  (8 * 1024 * 1024)

#define BASE_URL_MAX 128
#define API_KEY_MAX  128

static char s_base_url[BASE_URL_MAX];
static char s_api_key[API_KEY_MAX];
static int s_timeout_ms = 20000;

// Aloca preferindo PSRAM. Os buffers daqui passam facil de 64 KB, e o heap
// interno do S3 (512 KB) nao aguenta concorrer com o Wi-Fi e o esp-sr.
static void *psram_malloc(size_t n)
{
    void *p = heap_caps_malloc(n, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (p == NULL) {
        p = malloc(n);
    }
    return p;
}

esp_err_t james_http_init(const char *base_url, const char *api_key, int timeout_s)
{
    if (base_url == NULL || base_url[0] == '\0') {
        return ESP_ERR_INVALID_ARG;
    }
    if (api_key == NULL || api_key[0] == '\0') {
        return ESP_ERR_INVALID_ARG;
    }
    if (strlen(base_url) >= sizeof(s_base_url) || strlen(api_key) >= sizeof(s_api_key)) {
        ESP_LOGE(TAG, "base_url ou api_key longos demais");
        return ESP_ERR_INVALID_ARG;
    }
    // Guarda sem barra final para concatenar caminho com um unico "/".
    size_t n = strlen(base_url);
    while (n > 0 && base_url[n - 1] == '/') {
        n--;
    }
    if (n == 0 || n >= sizeof(s_base_url)) {
        return ESP_ERR_INVALID_ARG;
    }
    memcpy(s_base_url, base_url, n);
    s_base_url[n] = '\0';

    strcpy(s_api_key, api_key);
    s_timeout_ms = (timeout_s > 0 ? timeout_s : 20) * 1000;

    // Loga o destino, nunca a chave.
    ESP_LOGI(TAG, "Hub: %s (timeout %d s)", s_base_url, s_timeout_ms / 1000);
    return ESP_OK;
}

// Escapa o necessario para uma string JSON. Bytes >= 0x20 passam crus: o Hub
// recebe UTF-8 e JSON aceita UTF-8 literal.
static char *json_escape_into(char *dst, const char *s)
{
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        switch (*p) {
        case '"':  *dst++ = '\\'; *dst++ = '"';  break;
        case '\\': *dst++ = '\\'; *dst++ = '\\'; break;
        case '\n': *dst++ = '\\'; *dst++ = 'n';  break;
        case '\r': *dst++ = '\\'; *dst++ = 'r';  break;
        case '\t': *dst++ = '\\'; *dst++ = 't';  break;
        default:
            if (*p < 0x20) {
                static const char hex[] = "0123456789abcdef";
                *dst++ = '\\'; *dst++ = 'u'; *dst++ = '0'; *dst++ = '0';
                *dst++ = hex[(*p >> 4) & 0x0F];
                *dst++ = hex[*p & 0x0F];
            } else {
                *dst++ = (char)*p;
            }
            break;
        }
    }
    return dst;
}

// Monta o corpo de /v1/ask. `b64` e `text` sao mutuamente exclusivos.
//
// Construido a mao, e nao com cJSON, de proposito: cJSON_AddStringToObject
// copia a string (strdup), e o base64 do audio tem 1.28 MB. Duplicar isso
// custaria mais 1.28 MB de PSRAM por turno sem nenhum ganho.
static char *build_ask_body(const char *b64, const char *text,
                            const char *response_mode, const char *model,
                            size_t *out_len)
{
    static const char prefix[] = "{\"input_mode\":\"";
    static const char mid_audio[] = "\",\"input_audio_b64\":\"";
    static const char mid_text[] = "\",\"input_text\":\"";
    static const char mid_mode[] = "\",\"response_mode\":\"";
    static const char mid_model[] = "\",\"model\":\"";
    static const char mid_ttl[] = "\",\"window_ttl_s\":60}";

    const bool is_audio = (b64 != NULL);
    const char *payload = is_audio ? b64 : text;
    if (payload == NULL) {
        return NULL;
    }

    // base64 ja' e' seguro para JSON (alfabeto A-Za-z0-9+/=); so' o texto
    // precisa de escape. Pior caso de escape e' 6x (\u00XX), o que evita uma
    // segunda passada sobre o texto so' para medir.
    const size_t payload_len = is_audio ? strlen(payload) : strlen(payload) * 6;

    size_t need = sizeof(prefix) + 6 /* "audio" / "text" */
                + (is_audio ? sizeof(mid_audio) : sizeof(mid_text)) + payload_len
                + sizeof(mid_mode) + strlen(response_mode)
                + (model != NULL ? sizeof(mid_model) + strlen(model) : 0)
                + sizeof(mid_ttl) + 1;

    if (need > JAMES_MAX_REQUEST) {
        ESP_LOGE(TAG, "corpo de %u bytes excede o limite local de %d",
                 (unsigned)need, JAMES_MAX_REQUEST);
        return NULL;
    }

    char *body = psram_malloc(need);
    if (body == NULL) {
        ESP_LOGE(TAG, "sem memoria para o corpo da requisicao (%u bytes)",
                 (unsigned)need);
        return NULL;
    }

    char *p = body;
    p += sprintf(p, "%s%s%s", prefix, is_audio ? "audio" : "text",
                 is_audio ? mid_audio : mid_text);
    if (is_audio) {
        memcpy(p, payload, payload_len);
        p += payload_len;
    } else {
        p = json_escape_into(p, payload);
    }
    p += sprintf(p, "%s%s", mid_mode, response_mode);
    if (model != NULL) {
        // Nome de modelo vem da config e e' sempre ASCII simples, mas escapar
        // aqui custa 10 bytes e evita JSON invalido se alguem editar o NVS.
        memcpy(p, mid_model, sizeof(mid_model) - 1);
        p += sizeof(mid_model) - 1;
        p = json_escape_into(p, model);
    }
    memcpy(p, mid_ttl, sizeof(mid_ttl) - 1);
    p += sizeof(mid_ttl) - 1;
    *p = '\0';

    *out_len = (size_t)(p - body);
    return body;
}

// Le a resposta inteira em buffer proprio e reporta o status HTTP.
// Devolve ESP_OK e o corpo mesmo em status de erro: as mensagens 4xx/5xx do
// Hub sao JSON util. `out_status` sai preenchido mesmo quando o retorno e'
// erro de leitura, porque o codigo HTTP ja' foi recebido.
//
// O fetch_headers acontece aqui de proposito: esp_http_client_get_status_code
// so' e' valido depois dele, e chamar fetch_headers duas vezes corromperia a
// leitura. Logo, quem precisa do status tem que vir por este caminho.
static esp_err_t read_body(esp_http_client_handle_t c, int *out_status,
                           uint8_t **out, size_t *out_len)
{
    *out = NULL;
    *out_len = 0;
    *out_status = 0;

    int declared = esp_http_client_fetch_headers(c);
    *out_status = esp_http_client_get_status_code(c);
    size_t cap = (declared > 0) ? (size_t)declared + 1 : 2048;
    if (cap > JAMES_MAX_RESPONSE) {
        ESP_LOGE(TAG, "resposta de %d bytes excede o limite local", declared);
        return ESP_ERR_INVALID_SIZE;
    }

    uint8_t *buf = psram_malloc(cap);
    if (buf == NULL) {
        return ESP_ERR_NO_MEM;
    }
    size_t used = 0;

    while (1) {
        if (used == cap) {
            if (cap >= JAMES_MAX_RESPONSE) {
                ESP_LOGE(TAG, "resposta maior que %d bytes; truncando",
                         JAMES_MAX_RESPONSE);
                break;
            }
            size_t next = cap * 2;
            if (next > JAMES_MAX_RESPONSE) {
                next = JAMES_MAX_RESPONSE;
            }
            uint8_t *grown = psram_malloc(next);
            if (grown == NULL) {
                free(buf);
                return ESP_ERR_NO_MEM;
            }
            memcpy(grown, buf, used);
            free(buf);
            buf = grown;
            cap = next;
        }

        int r = esp_http_client_read(c, (char *)buf + used, (int)(cap - used));
        if (r < 0) {
            ESP_LOGE(TAG, "leitura do corpo falhou (%d)", r);
            free(buf);
            return ESP_FAIL;
        }
        if (r == 0) {
            break;
        }
        used += (size_t)r;
    }

    *out = buf;
    *out_len = used;
    return ESP_OK;
}

// Decodifica response_audio_b64 em `out->audio`. Valor invalido vira aviso, nao
// erro: o texto da resposta ainda e' util.
static void decode_audio(cJSON *root, james_response_t *out)
{
    cJSON *b64 = cJSON_GetObjectItemCaseSensitive(root, "response_audio_b64");
    if (!cJSON_IsString(b64) || b64->valuestring == NULL) {
        return;
    }

    const size_t in_len = strlen(b64->valuestring);
    if (in_len == 0) {
        return;
    }

    const size_t cap = (in_len / 4) * 3 + 4;
    uint8_t *wav = psram_malloc(cap);
    if (wav == NULL) {
        ESP_LOGW(TAG, "sem memoria para decodificar %u bytes de audio",
                 (unsigned)cap);
        return;
    }

    size_t written = 0;
    int rc = mbedtls_base64_decode(wav, cap, &written,
                                   (const unsigned char *)b64->valuestring, in_len);
    if (rc != 0) {
        ESP_LOGW(TAG, "base64 do audio invalido (rc %d)", rc);
        free(wav);
        return;
    }
    out->audio = wav;
    out->audio_len = written;
}

// Copia um campo string do JSON, truncando no tamanho do destino.
static void copy_str(cJSON *root, const char *key, char *dst, size_t dst_size)
{
    cJSON *item = cJSON_GetObjectItemCaseSensitive(root, key);
    if (cJSON_IsString(item) && item->valuestring != NULL) {
        strncpy(dst, item->valuestring, dst_size - 1);
        dst[dst_size - 1] = '\0';
    }
}

// Copia um campo numerico do JSON.
static void copy_int(cJSON *root, const char *key, int *dst)
{
    cJSON *item = cJSON_GetObjectItemCaseSensitive(root, key);
    if (cJSON_IsNumber(item)) {
        *dst = item->valueint;
    }
}

// Preenche a struct a partir do corpo da resposta. `status` ja' conhecido.
// Trata sucesso e erro no mesmo caminho: o Hub manda {"ok":false,...} com
// codigo HTTP de erro, e os campos de erro sao uteis nos dois casos.
static void parse_ask_response(int status, const uint8_t *body, size_t len,
                               james_response_t *out)
{
    out->status = status;

    if (body == NULL || len == 0) {
        out->ok = (status >= 200 && status < 300);
        return;
    }

    cJSON *root = cJSON_ParseWithLength((const char *)body, len);
    if (root == NULL) {
        ESP_LOGW(TAG, "resposta nao e' JSON (%u bytes, status %d)",
                 (unsigned)len, status);
        return;
    }

    out->ok = cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(root, "ok"))
              && status >= 200 && status < 300;

    if (!out->ok) {
        copy_str(root, "error", out->error, sizeof(out->error));
        copy_str(root, "detail", out->detail, sizeof(out->detail));
        // api.py manda retry_after_s no corpo alem do header Retry-After. O
        // header nao e' legivel por esp_http_client fora do callback de evento,
        // e o corpo sempre traz o campo, entao lemos dele.
        copy_int(root, "retry_after_s", &out->retry_after_s);
        cJSON_Delete(root);
        return;
    }

    copy_str(root, "window_id", out->window_id, sizeof(out->window_id));
    copy_str(root, "model", out->model, sizeof(out->model));
    copy_str(root, "response_text", out->text, sizeof(out->text));
    copy_int(root, "turn_num", &out->turn_num);
    copy_int(root, "latency_ms", &out->latency_ms);

    decode_audio(root, out);
    cJSON_Delete(root);
}

// POST com corpo de tamanho conhecido. Escreve o corpo em blocos porque
// esp_http_client_write aceita escrita parcial.
static esp_err_t post_body(const char *path, const char *body, size_t body_len,
                           int *out_status, uint8_t **out_buf, size_t *out_len)
{
    char url[BASE_URL_MAX + 64];
    int n = snprintf(url, sizeof(url), "%s%s", s_base_url, path);
    if (n < 0 || (size_t)n >= sizeof(url)) {
        return ESP_ERR_INVALID_SIZE;
    }

    esp_http_client_config_t cfg = {
        .url = url,
        .method = HTTP_METHOD_POST,
        .timeout_ms = s_timeout_ms,
        .buffer_size = 4096,
        .buffer_size_tx = 2048,
    };

    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    if (c == NULL) {
        return ESP_ERR_NO_MEM;
    }

    esp_http_client_set_header(c, "Content-Type", "application/json");
    esp_http_client_set_header(c, "X-API-Key", s_api_key);

    esp_err_t err = esp_http_client_open(c, (int)body_len);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "POST %s: open falhou (%s)", path, esp_err_to_name(err));
        esp_http_client_cleanup(c);
        return err;
    }

    size_t sent = 0;
    while (sent < body_len) {
        int w = esp_http_client_write(c, body + sent, (int)(body_len - sent));
        if (w <= 0) {
            ESP_LOGE(TAG, "POST %s: write falhou (%d) em %u/%u",
                     path, w, (unsigned)sent, (unsigned)body_len);
            esp_http_client_cleanup(c);
            return ESP_FAIL;
        }
        sent += (size_t)w;
    }

    err = read_body(c, out_status, out_buf, out_len);
    esp_http_client_close(c);
    esp_http_client_cleanup(c);
    return err;
}

// GET simples. 204 nao tem corpo e devolve *out_buf == NULL.
static esp_err_t get_path(const char *path, bool auth,
                          int *out_status, uint8_t **out_buf, size_t *out_len)
{
    char url[BASE_URL_MAX + 96];
    int n = snprintf(url, sizeof(url), "%s%s", s_base_url, path);
    if (n < 0 || (size_t)n >= sizeof(url)) {
        return ESP_ERR_INVALID_SIZE;
    }

    esp_http_client_config_t cfg = {
        .url = url,
        .method = HTTP_METHOD_GET,
        .timeout_ms = s_timeout_ms,
        .buffer_size = 4096,
    };

    esp_http_client_handle_t c = esp_http_client_init(&cfg);
    if (c == NULL) {
        return ESP_ERR_NO_MEM;
    }
    if (auth) {
        esp_http_client_set_header(c, "X-API-Key", s_api_key);
    }

    esp_err_t err = esp_http_client_open(c, 0);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "GET %s: open falhou (%s)", path, esp_err_to_name(err));
        esp_http_client_cleanup(c);
        return err;
    }

    err = read_body(c, out_status, out_buf, out_len);
    esp_http_client_close(c);
    esp_http_client_cleanup(c);
    if (err != ESP_OK) {
        return err;
    }

    // 204 nao tem corpo. read_body ja' devolveu um buffer vazio; descarta para
    // que os chamadores distingam "sem audio" de "audio de 0 bytes".
    if (*out_status == 204) {
        free(*out_buf);
        *out_buf = NULL;
        *out_len = 0;
    }
    return ESP_OK;
}

static esp_err_t ask_common(const char *b64, const char *text,
                            const char *response_mode, const char *model,
                            james_response_t *out)
{
    if (out == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    memset(out, 0, sizeof(*out));

    if (s_base_url[0] == '\0') {
        return ESP_ERR_INVALID_STATE;
    }
    if (response_mode == NULL || response_mode[0] == '\0') {
        response_mode = "audio_stream";
    }

    size_t body_len = 0;
    char *body = build_ask_body(b64, text, response_mode, model, &body_len);
    if (body == NULL) {
        return ESP_ERR_INVALID_ARG;
    }

    int status = 0;
    uint8_t *resp = NULL;
    size_t resp_len = 0;

    esp_err_t err = post_body("/v1/ask", body, body_len, &status, &resp, &resp_len);
    free(body);

    if (err != ESP_OK) {
        out->status = status;
        return err;
    }

    // Status 4xx/5xx chega aqui como resultado legitimo, nao como falha de
    // transporte: o corpo JSON de erro e' o que main.c precisa para decidir.
    parse_ask_response(status, resp, resp_len, out);
    free(resp);

    ESP_LOGI(TAG, "ask: status %d, turno %d, %d ms, %u bytes de audio",
             status, out->turn_num, out->latency_ms, (unsigned)out->audio_len);
    return ESP_OK;
}

esp_err_t james_ask_audio(const uint8_t *pcm, size_t pcm_len,
                          const char *response_mode,
                          const char *model, james_response_t *out)
{
    if (pcm == NULL || pcm_len == 0) {
        return ESP_ERR_INVALID_ARG;
    }

    // base64 de n bytes ocupa 4*ceil(n/3). O terminador NUL vai junto.
    const size_t b64_cap = 4 * ((pcm_len + 2) / 3) + 1;
    char *b64 = psram_malloc(b64_cap);
    if (b64 == NULL) {
        ESP_LOGE(TAG, "sem memoria para base64 de %u bytes", (unsigned)b64_cap);
        return ESP_ERR_NO_MEM;
    }

    size_t b64_len = 0;
    int rc = mbedtls_base64_encode((unsigned char *)b64, b64_cap, &b64_len,
                                   pcm, pcm_len);
    if (rc != 0) {
        ESP_LOGE(TAG, "base64 do audio de entrada falhou (rc %d)", rc);
        free(b64);
        return ESP_FAIL;
    }
    b64[b64_len] = '\0';

    esp_err_t err = ask_common(b64, NULL, response_mode, model, out);
    free(b64);
    return err;
}

esp_err_t james_ask_text(const char *text, const char *response_mode,
                         const char *model, james_response_t *out)
{
    if (text == NULL || text[0] == '\0') {
        return ESP_ERR_INVALID_ARG;
    }
    return ask_common(NULL, text, response_mode, model, out);
}

void james_response_free(james_response_t *r)
{
    if (r == NULL) {
        return;
    }
    if (r->audio != NULL) {
        free(r->audio);
    }
    memset(r, 0, sizeof(*r));
}

esp_err_t james_fetch_chime(uint8_t **wav, size_t *len)
{
    if (wav == NULL || len == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    *wav = NULL;
    *len = 0;
    if (s_base_url[0] == '\0') {
        return ESP_ERR_INVALID_STATE;
    }

    int status = 0;
    esp_err_t err = get_path("/v1/chime", false, &status, wav, len);
    if (err != ESP_OK) {
        return err;
    }
    if (status == 204) {
        ESP_LOGI(TAG, "chime: nenhum configurado no Hub");
        return ESP_OK;
    }
    if (status != 200) {
        ESP_LOGW(TAG, "chime: status %d", status);
        free(*wav);
        *wav = NULL;
        *len = 0;
        return ESP_FAIL;
    }
    ESP_LOGI(TAG, "chime: %u bytes", (unsigned)*len);
    return ESP_OK;
}

esp_err_t james_fetch_greeting(const char *device_id, uint8_t **wav, size_t *len)
{
    if (device_id == NULL || device_id[0] == '\0') {
        // O Hub responde 400 sem device_id; falhar aqui evita uma ida a rede.
        return ESP_ERR_INVALID_ARG;
    }
    if (wav == NULL || len == NULL) {
        return ESP_ERR_INVALID_ARG;
    }
    *wav = NULL;
    *len = 0;
    if (s_base_url[0] == '\0') {
        return ESP_ERR_INVALID_STATE;
    }

    char path[96];
    int n = snprintf(path, sizeof(path), "/v1/greeting?device_id=%s", device_id);
    if (n < 0 || (size_t)n >= sizeof(path)) {
        return ESP_ERR_INVALID_SIZE;
    }

    int status = 0;
    esp_err_t err = get_path(path, false, &status, wav, len);
    if (err != ESP_OK) {
        return err;
    }
    if (status == 204) {
        ESP_LOGI(TAG, "greeting: nenhuma em cache no Hub");
        return ESP_OK;
    }
    if (status != 200) {
        ESP_LOGW(TAG, "greeting: status %d", status);
        free(*wav);
        *wav = NULL;
        *len = 0;
        return ESP_FAIL;
    }
    ESP_LOGI(TAG, "greeting: %u bytes", (unsigned)*len);
    return ESP_OK;
}
