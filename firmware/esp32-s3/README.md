# Satélite ESP32-S3

Implementação de referência do terminal de voz: wake word local, captura I2S,
HTTP para o Hub e reprodução pelo amplificador I2S.

O contrato de rede está em [`../shared/protocol.md`](../shared/protocol.md).

## Hardware

| Item | Modelo | Preço aprox. |
|---|---|---|
| Módulo ESP32-S3 | ESP32-S3-WROOM-1 N16R8 (16 MB flash, 8 MB PSRAM) | US$ 5 |
| Microfone I2S | INMP441 (ou ICS-43434) | US$ 2 |
| Amplificador I2S | MAX98357A | US$ 3 |
| Speaker | 4 ohm, 3 W | US$ 2 |
| Botões, protoboard, fios | - | US$ 3 |

Total: ~US$ 15. A PSRAM do N16R8 não é opcional: sem ela o buffer de áudio
não convive com a stack Wi-Fi.

## Pinout

| Sinal | GPIO | Liga em |
|---|---|---|
| I2S mic BCLK | GPIO4 | INMP441 `SCK` |
| I2S mic WS | GPIO5 | INMP441 `WS` |
| I2S mic DIN | GPIO6 | INMP441 `SD` |
| I2S amp BCLK | GPIO15 | MAX98357A `BCLK` |
| I2S amp WS | GPIO16 | MAX98357A `LRC` |
| I2S amp DOUT | GPIO17 | MAX98357A `DIN` |
| Botão boot | GPIO0 | built-in (strapping) |

Alimentação: 3V3 para os dois módulos I2S, GND comum. O MAX98357A pede
alimentação de 5 V para entregar os 3 W; a 3V3 sai bem mais baixo.

Mic e amp em barramentos I2S separados (dois periféricos I2S do ESP32-S3),
porque a taxa difere: microfone a 16 kHz, saída a 24 kHz.

## Build

```bash
. $IDF_PATH/export.sh
idf.py set-target esp32s3
idf.py build
```

## Configuração

```bash
idf.py menuconfig
```

Em **James-assistant satellite**:

- Wi-Fi SSID e senha
- Hub URL (`http://192.168.1.50:8080`)
- API Key (a do device em `/config/devices.json`)
- device_id (`sala`, `quarto`, ...)

Os valores vão para NVS e sobrevivem a reflash de aplicação. `idf.py erase-flash`
limpa tudo, inclusive a configuração.

A API Key precisa corresponder ao `device_id` escolhido: o Hub deriva o device
da chave, então uma chave de `sala` com `device_id` `quarto` faz o satélite
aparecer como `sala`.

## Flash

```bash
idf.py -p /dev/ttyUSB0 flash monitor
```

Em placas com USB nativo (S3 com dois conectores), a porta pode ser
`/dev/ttyACM0`. `monitor` sai com `Ctrl+]`.

## Limitações

- Sem OTA: atualização é por USB.
- Wake word fixo na v1 (WakeNet "Hi ESP" ou modelo custom na flash). Trocar
  exige recompilar e reflashar.
- Sem AEC na v1: o satélite ouve a própria resposta. O firmware espera o fim
  do áudio de saída antes de rearmar a captura, o que reduz o eco mas não
  elimina. AEC real entra na v1.1.
- O áudio de resposta chega em 24 kHz (Kokoro); o player precisa reamostrar
  para a taxa do I2S de saída ou configurar o periférico em 24 kHz.
