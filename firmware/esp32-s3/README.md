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

Duas etapas, e as duas importam:

**1. Wake word** - `idf.py menuconfig` -> **Component config -> ESP-SR ->
Wake Word Engine**, habilitar WakeNet9 "Hi ESP". Não há default embutido: os
modelos ocupam flash e precisam ser escolhidos explicitamente. Se nenhum for
selecionado, `wake_word_init()` falha com `ESP_ERR_NOT_FOUND` e o satélite
continua funcionando **só pelo botão BOOT** (o log avisa).

**2. Credenciais** - `idf.py menuconfig` -> **James-assistant satellite**:

- Wi-Fi SSID e senha
- Hub URL (`http://192.168.1.50:8080`)
- API Key (a do device em `/config/devices.json`)
- device_id (`sala`, `quarto`, ...)

O que o menuconfig grava é o **default de compilação**: vai para o binário, não
para a NVS. Na primeira vez que o firmware sobe, `config_load()` (em
`main/config.c`) preenche os campos a partir desses defaults. Depois disso, o
valor em NVS vence — e como a v1 não traz ferramenta de provisionamento, na
prática mudar credencial significa `menuconfig` + reflash. `idf.py erase-flash`
apaga a NVS e volta tudo ao default compilado.

A API Key precisa corresponder ao `device_id` escolhido: o Hub deriva o device
da chave, então uma chave de `sala` com `device_id` `quarto` faz o satélite
aparecer como `sala`.

## Flash

```bash
idf.py -p /dev/ttyUSB0 flash monitor
```

Em placas com USB nativo (S3 com dois conectores), a porta pode ser
`/dev/ttyACM0`. `monitor` sai com `Ctrl+]`.

## Partições

`partitions.csv` reserva 2 MB de FAT em `data,fat` rotulado `storage`, montada
em `/storage` por `main/chime.c`. É onde ficam `confirm.wav` e `greeting.wav`,
buscados do Hub no boot (`GET /v1/chime`, `GET /v1/greeting`) e regravados
apenas quando o conteúdo muda. Sem essa partição o satélite funciona, mas
busca o chime na rede a cada boot.

## Limitações

- Sem OTA: atualização é por USB. Os ~9,7 MB livres da flash estão reservados
  para OTA na v1.1.
- Wake word fixo na v1 (WakeNet "Hi ESP"). Trocar de palavra exige recompilar e
  reflashar; palavra custom exige treinar o modelo.
- Sem AEC na v1. O microfone fica **desligado** durante qualquer playback, e a
  ordem é estritamente sequencial: saudação termina, só então a captura abre.
  Isso custa 1 a 1,5 s por turno, mas evita o VAD encerrar a captura no primeiro
  bloco por ouvir a própria voz. AEC real entra na v1.1.
- O áudio de resposta chega em WAV completo, normalmente a 24 kHz (Kokoro). O
  parser lê a taxa declarada no header e reprograma o I2S de saída
  (`audio_set_playback_rate`), então uma voz futura em outra taxa continua
  tocando na velocidade certa.
- O cliente HTTP é HTTP puro. TLS exigiria certificado e mais 40 KB de RAM por
  conexão: fica para a v1.1, atrás de um reverse proxy.
