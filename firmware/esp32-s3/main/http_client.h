// Cliente HTTP/1.1 do satelite contra o Hub.
//
// Sem TLS na v1: a rede e' local e confiavel. Se o Hub estiver atras de um
// reverse proxy com TLS, isso e' v1.1 e exige mbedtls configurado aqui.
//
// Regra desta camada: nenhuma funcao loga a API key nem o conteudo de audio.
// Audio so' aparece em log como tamanho em bytes.
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

// Texto de resposta acima disso e' truncado. O satelite nao le' a resposta em
// voz alta por este campo: ele toca `audio`. O texto serve para log e para o
// modo `response_mode = "text"`.
#define JAMES_TEXT_MAX 1024

typedef struct {
    bool ok;
    int status;              // codigo HTTP; 0 se nem chegou a responder
    char error[64];          // campo "error" do JSON de erro do Hub
    char detail[192];        // campo "detail"
    int retry_after_s;       // de Retry-After / retry_after_s em 429; 0 se ausente
    char window_id[40];
    int turn_num;
    int latency_ms;
    char model[48];
    char text[JAMES_TEXT_MAX];   // response_text, truncado em JAMES_TEXT_MAX-1
    uint8_t *audio;              // WAV completo (RIFF) ja' decodificado
    size_t audio_len;
} james_response_t;

// Guarda base_url, api_key e timeout. Nao abre conexao.
// base_url e' "http://192.168.1.10:8080", sem barra final.
// ESP_ERR_INVALID_ARG se base_url ou api_key forem vazios.
esp_err_t james_http_init(const char *base_url, const char *api_key, int timeout_s);

// Envia um turno de audio. `pcm` e' PCM 16-bit LE mono 16 kHz cru; o base64 e'
// feito aqui. `response_mode` aceita "audio_stream", "audio" ou "text".
// O chamador libera o resultado com james_response_free().
esp_err_t james_ask_audio(const uint8_t *pcm, size_t pcm_len,
                          const char *response_mode,
                          const char *model,          // NULL = o Hub escolhe
                          james_response_t *out);

// Envia um turno de texto (modo dev, sem microfone).
esp_err_t james_ask_text(const char *text, const char *response_mode,
                         const char *model, james_response_t *out);

// Zera a struct e libera audio. Seguro chamar duas vezes.
void james_response_free(james_response_t *r);

// GET /v1/chime. 200 -> *wav malloc'd, *len. 204 -> ESP_OK com *wav == NULL.
// 401/5xx -> esp_err_t de erro. Nao autenticado por contrato.
esp_err_t james_fetch_chime(uint8_t **wav, size_t *len);

// GET /v1/greeting?device_id=X. Mesmas regras do chime.
// device_id vazio devolve ESP_ERR_INVALID_ARG: o Hub responde 400 sem ele.
esp_err_t james_fetch_greeting(const char *device_id, uint8_t **wav, size_t *len);

#ifdef __cplusplus
}
#endif
