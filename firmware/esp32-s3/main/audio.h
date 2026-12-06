// I2S do satelite: RX do INMP441 a 16 kHz, TX para o MAX98357A a 24 kHz.
//
// Os dois barramentos vivem em perifericos I2S distintos porque as taxas sao
// diferentes: o contrato do Hub pede 16 kHz na entrada, e o Kokoro devolve
// WAV a 24 kHz. Um unico periferico nao atende as duas ao mesmo tempo.
//
// O acumulador de captura (30 s de PCM) fica em main.c, em PSRAM: quem sabe
// quando a captura terminou e' a state machine, nao o driver. Aqui existe
// apenas um stream buffer pequeno entre a task de I2S e quem consome.
#pragma once

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "freertos/FreeRTOS.h"
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

#define AUDIO_SAMPLE_RATE_IN  16000
#define AUDIO_SAMPLE_RATE_OUT 24000
#define AUDIO_BITS            16
#define AUDIO_CHANNELS        1
#define AUDIO_MAX_CAPTURE_SECONDS 30

// 30 s * 16000 amostras/s * 2 bytes = 960000 bytes. Quem aloca isso em PSRAM
// e' main.c; a constante evita que cada arquivo recalcule.
#define AUDIO_MAX_CAPTURE_BYTES \
    (AUDIO_MAX_CAPTURE_SECONDS * AUDIO_SAMPLE_RATE_IN * (AUDIO_BITS / 8) * AUDIO_CHANNELS)

// Cria os dois canais I2S e a task que alimenta o stream buffer de RX.
// Idempotente: chamar duas vezes devolve ESP_OK sem recriar nada.
esp_err_t audio_init(void);

// Habilita o I2S RX e zera o stream buffer. Idempotente.
esp_err_t audio_start_capture(void);

// Desabilita o I2S RX. O que ja estava no stream buffer continua legivel.
esp_err_t audio_stop_capture(void);

// Le ate max_bytes do stream buffer de RX.
// Devolve o numero de bytes lidos (0 se o timeout expirou).
// Nao bloqueia alem de timeout.
size_t audio_read_capture(uint8_t *buf, size_t max_bytes, TickType_t timeout);

// Toca PCM cru no I2S TX e bloqueia ate o DMA consumir tudo.
// `pcm` deve estar no sample rate configurado (24 kHz por padrao).
esp_err_t audio_play_pcm(const uint8_t *pcm, size_t bytes);

// Reprograma o clock do I2S TX em runtime. Usado quando o WAV recebido do Hub
// declara uma taxa diferente da esperada (o Kokoro pode mudar de voz/config).
esp_err_t audio_set_playback_rate(uint32_t rate_hz);

// Liga/desliga o microfone mantendo o canal configurado. Desligar durante o
// playback evita que o satelite capture a propria resposta (nao ha AEC na v1).
void audio_mute_mic(bool mute);

#ifdef __cplusplus
}
#endif
