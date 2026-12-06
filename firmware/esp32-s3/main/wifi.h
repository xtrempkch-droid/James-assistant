// Conexao Wi-Fi em modo station, bloqueante, com retry.
//
// O satelite nao tem tela nem teclado: se o Wi-Fi nao subir, ele apenas pisca
// o LED e tenta de novo. Por isso a API e' bloqueante e reporta o erro.
#pragma once

#include <stdbool.h>
#include "esp_err.h"

#ifdef __cplusplus
extern "C" {
#endif

// Conecta e so' retorna quando tem IP, ou quando esgota as tentativas.
// timeout_s limita a espera total, nao cada tentativa.
// ESP_OK, ESP_ERR_TIMEOUT (sem IP a tempo) ou ESP_FAIL (nao conseguiu).
esp_err_t wifi_connect_blocking(const char *ssid, const char *password, int timeout_s);

// Estado atual. Vale apos wifi_connect_blocking ter retornado ESP_OK.
bool wifi_is_connected(void);

#ifdef __cplusplus
}
#endif
