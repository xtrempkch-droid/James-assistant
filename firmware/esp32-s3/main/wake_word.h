// Deteccao de wake word local, sem enviar audio ao Hub.
//
// v1.0 usa WakeNet9 "Hi ESP" pelo AFE do esp-sr. O modelo e' fixo: trocar por
// uma palavra custom exige treinar o WakeNet, fora do escopo desta versao.
//
// Enquanto a deteccao esta ativa, esta e' a unica consumidora do I2S RX. A
// state machine chama wake_word_stop() antes de capturar um turno, para nao
// haver dois leitores no mesmo stream.
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

// Chamada quando a palavra e' detectada. Roda na task do wake word: nao
// bloqueie nem aloque memoria nela. Publique um evento e saia.
typedef void (*wake_word_cb_t)(void *user_data);

// Carrega o modelo e cria a task de deteccao (sem iniciar a captura).
// ESP_ERR_NOT_FOUND se o modelo do esp-sr nao estiver na particao do app.
esp_err_t wake_word_init(wake_word_cb_t cb, void *user_data);

// Habilita o I2S RX e comeca a alimentar o AFE.
esp_err_t wake_word_start(void);

// Para a deteccao e desabilita o I2S RX, liberando o microfone para a captura
// do turno.
esp_err_t wake_word_stop(void);

// Caminho manual, para teste sem microfone: injeta PCM 16-bit mono 16 kHz.
// Pode ser chamado sem wake_word_start (o AFE aceita feed avulso), mas nao
// enquanto a task automatica estiver rodando.
esp_err_t wake_word_feed(const int16_t *samples, size_t count);

#ifdef __cplusplus
}
#endif
