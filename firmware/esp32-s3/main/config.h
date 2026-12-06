// Configuracao do satelite: Wi-Fi, Hub, API key e device_id.
//
// A fonte de verdade e' a NVS. Os valores de Kconfig (CONFIG_JAMES_*) servem
// apenas como default quando a NVS esta vazia, o que acontece no primeiro boot
// depois de um erase-flash.
#pragma once

#include <stdbool.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

// Tamanhos batem com os limites de Kconfig.projbuild. Strings sempre NUL.
typedef struct {
    char wifi_ssid[64];
    char wifi_password[128];
    char hub_url[256];      // sem barra no fim, com esquema (http://)
    char api_key[128];
    char device_id[32];
} james_config_t;

// Inicializa o namespace NVS usado pelo modulo. Chame uma vez no boot, antes
// de config_load. Nao apaga nada: se a particao nvs estiver corrompida, o IDF
// devolve o erro e o caller decide (main.c faz erase + retry).
esp_err_t config_init(void);

// Le a config. Preenche com Kconfig o que nao estiver em NVS.
// Devolve ESP_OK mesmo quando o resultado esta incompleto: use
// config_is_complete para julgar. ESP_ERR_NVS_* apenas se a leitura falhar.
esp_err_t config_load(james_config_t *out);

// Grava a config inteira em NVS. Usado por ferramenta de provisionamento;
// o firmware normal nunca chama (ver README sobre erase-flash).
esp_err_t config_save(const james_config_t *cfg);

// true quando ssid, api_key e device_id estao preenchidos e hub_url comeca
// com http:// ou https://. Nao valida conectividade.
bool config_is_complete(const james_config_t *cfg);

// Primeira pista para o operador: descreve o que falta, sem citar a api key.
// Escreve em out um texto curto tipo "faltando: api_key, device_id".
void config_describe_missing(const james_config_t *cfg, char *out, size_t out_len);

#ifdef __cplusplus
}
#endif
