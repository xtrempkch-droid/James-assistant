# Firmware dos satélites do James-assistant

Código que roda nos terminais de voz (ESP32-S3, RP2350) e conversa com o Hub
por HTTP na rede local. O contrato de rede é [`shared/protocol.md`](shared/protocol.md);
este documento trata de hardware e build.

## Placas

| Placa | SRAM | Wi-Fi | Wake word local | Status |
|---|---|---|---|---|
| **ESP32-S3** (WROOM-1 N16R8) | 512 KB + 8 MB PSRAM | integrado | sim (WakeNet) | implementação de referência |
| **RP2350** (Pico 2 W) | 520 KB | CYW43439 | não na v1 | esqueleto |
| **RP2040** (Pico W) | 264 KB | CYW43439 | não | **não suportado** |

O RP2040 fica de fora porque 264 KB de SRAM não cabem ao mesmo tempo: stack
Wi-Fi + TLS + buffer de áudio de 10 s (320 KB só de PCM 16 kHz mono) + o
detector de wake word. Não é uma limitação de desempenho, é de memória.

## Pré-requisitos de hardware

**ESP32-S3**

- Módulo com PSRAM: `ESP32-S3-WROOM-1 N16R8` (16 MB flash, 8 MB PSRAM). Sem
  PSRAM o buffer de áudio não cabe junto com o Wi-Fi.
- Microfone I2S: INMP441 ou ICS-43434 (digital, não precisa de ADC).
- Amplificador I2S: MAX98357A (classe D, já com DAC).
- Speaker 4 ohm 3 W.
- Botão de boot/reset (o `GPIO0` já existe na placa de desenvolvimento).

**RP2350 (Pico 2 W)**

- Pico 2 W (RP2350 + CYW43439 integrado).
- Mesmo microfone I2S e mesmo amplificador. O RP2350 tem PIO suficiente para
  gerar os dois barramentos I2S em software.

## Como compilar

**ESP32-S3** (ESP-IDF v5.x):

```bash
cd firmware/esp32-s3
. $IDF_PATH/export.sh
idf.py set-target esp32s3
idf.py build
idf.py -p /dev/ttyUSB0 flash monitor
```

**RP2350** (Pico SDK 2.x):

```bash
cd firmware/rp2350
cmake -B build
cmake --build build
# Copie build/*.uf2 para a placa em modo BOOTSEL (arraste no explorador).
```

## Como configurar

A configuração fica em NVS (ESP32) ou num bloco reservado da flash (RP2350),
gravada na primeira execução. Quatro valores:

| Campo | Exemplo | De onde vem |
|---|---|---|
| Wi-Fi SSID / senha | `casa` / `...` | sua rede |
| Hub URL | `http://192.168.1.50:8080` | IP do Hub na rede local |
| API Key | `kQ3...` | `api_key` do device em `/config/devices.json` |
| device_id | `sala` | `device_id` do mesmo registro |

No ESP32-S3, os três primeiros ficam em `idf.py menuconfig` → "James-assistant
satellite"; o `device_id` vem do MAC se não for definido. A chave é a mesma do
`devices.json` no servidor: o Hub deriva o `device_id` dela, então os dois
precisam apontar para o mesmo device.

Sem `X-API-Key` válida o Hub responde 401 e o satélite não sai disso.

## Limitações conhecidas

- **ESP32-S3:** sem OTA na v1; atualização é por USB (`idf.py flash`).
- **ESP32-S3:** wake word fixo na v1 (WakeNet "Hi ESP" ou modelo custom
  gravado na flash). Trocar exige recompilar.
- **ESP32-S3:** sem AEC na v1. O satélite pode ouvir a própria resposta; a
  captura começa depois do fim do áudio de resposta para reduzir eco. AEC
  real entra na v1.1.
- **RP2350:** sem wake word local na v1; acorda por botão. A detecção de
  palavra-chave continua possível no servidor, mas gasta banda e energia.
- **RP2350:** o Wi-Fi via CYW43439 adiciona 50-100 ms de latência por
  requisição comparado ao ESP32-S3.

## Ver também

- [`shared/protocol.md`](shared/protocol.md) - contrato HTTP (fonte da verdade).
- [`esp32-s3/README.md`](esp32-s3/README.md) - pinout e build do ESP32-S3.
