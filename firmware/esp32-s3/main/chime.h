// Chime e saudacao: busca no Hub, guarda na particao FAT e toca sob demanda.
//
// Guardar em flash importa porque a saudacao tem 1 a 1.5 s de audio e o Hub
// pode estar ocupado (429/503) justamente quando o usuario chega em casa. Com
// o cache local, o satelite cumprimenta mesmo sem resposta do Hub.
//
// O parser de WAV vive aqui porque e' o unico modulo que precisa entender o
// container: o Hub devolve WAV completo (RIFF), nao PCM cru.
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

// Monta a particao FAT "storage" em /storage. Idempotente.
esp_err_t chime_init(void);

// Busca chime e saudacao no Hub e atualiza o cache. Falha de rede em um dos
// dois nao impede o outro. ESP_OK se ao menos um arquivo existe apos a chamada.
esp_err_t chime_refresh(const char *device_id);

// true se o arquivo existe no cache.
bool chime_have(const char *name);

// Toca o WAV do cache. Nome sem extensao: "confirm" ou "greeting".
// ESP_ERR_NOT_FOUND se nao esta em cache.
esp_err_t chime_play_cached(const char *name);

// Interpreta o header RIFF e devolve taxa de amostragem, offset e tamanho do
// bloco "data". Aceita apenas PCM 16-bit mono: o contrato do Hub garante isso,
// e aceitar mais formatos so' esconderia um bug do lado do servidor.
esp_err_t chime_wav_parse(const uint8_t *wav, size_t len, uint32_t *rate_hz,
                          size_t *data_off, size_t *data_len);

// Parse + reprograma a taxa do I2S + toca. Bloqueia ate' o fim do audio.
// Usado para a saudacao, para a resposta do Hub e para o chime.
esp_err_t chime_play_wav(const uint8_t *wav, size_t len);

#ifdef __cplusplus
}
#endif
