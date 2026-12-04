# James Assistant (`james-assistant`)

Servidor residencial local e modular, projetado para operar offline no Linux. O Hub disponibiliza a API autenticada para texto. O serviço de TTS local está disponível separadamente; o fluxo completo de áudio com ESP32 ainda depende de integração adicional.

## Arquitetura

- Uma instância independente por GPU, sem dividir um modelo entre placas; mantenha cada artefato dentro do limite de VRAM descrito em `docs/ARCHITECTURE.md`.
- Kokoro-82M isolado em dois núcleos físicos da CPU; Hub, GPU workers e detecção local usam os núcleos de sistema configurados.
- Wake word configurável em `config/assistant.yaml`. O detector Linux exige um modelo ONNX local compatível com `audio/README.md`.
- Buffers temporários de áudio ficam em `/tmp/assistant_audio`, montado como `tmpfs`.
- API do Hub autenticada por `X-API-Key`, com filas independentes por terminal e inferência direcionada ao endpoint local configurado.

## Estrutura

```text
james-assistant/
├── AGENTS.md
├── config/assistant.yaml
├── docs/ARCHITECTURE.md
├── hub/                    # API HTTP de texto existente
├── audio/                  # Wake-word ONNX, Kokoro e utilitários PipeWire
├── firmware/esp32_satellite/
├── deploy/                 # systemd, sysctl, fstab e launcher de GPU
└── models/                 # Diretórios para modelos locais (pesos não versionados)
```

## Instalação básica

Execute a partir da raiz do checkout:

```sh
python3 -m venv .venv
.venv/bin/pip install -r hub/requirements.txt -r audio/requirements.txt
```

Antes de iniciar o Hub, substitua todos os valores `REPLACE_WITH_RANDOM_SECRET_*` em `config/assistant.yaml` por chaves aleatórias únicas (mínimo 24 caracteres). Não use as chaves de exemplo.

Instale os modelos localmente, sem baixar pesos durante a execução:

- `models/wakeword/wakeword.onnx`: classificador ONNX de uma frase wake word, entrada waveform mono float32 normalizada na janela configurada e score de detecção na saída.
- `models/tts/kokoro-v1.0.onnx` e `models/tts/voices-v1.0.bin`: arquivos locais compatíveis com kokoro-onnx.
- Modelos GGUF LLM locais nos caminhos configurados.

Configure o ponto de áudio RAM conforme `deploy/fstab.example` antes de iniciar TTS. Verifique com `findmnt -T /tmp/assistant_audio`; o tipo precisa ser `tmpfs`.

```sh
sudo install -d -o james -g james /tmp/assistant_audio
sudo mount /tmp/assistant_audio
```

Os processos de captura/reprodução PipeWire precisam de uma sessão de usuário acessível (`XDG_RUNTIME_DIR` válido). Adapte as unidades systemd à configuração PipeWire do host.

## Hub de texto

```sh
JAMES_CONFIG=config/assistant.yaml .venv/bin/python -m hub.main
```

```sh
curl -X POST http://127.0.0.1:8000/v1/interact \
  -H 'X-API-Key: SUA_CHAVE_DO_TERMINAL' \
  -H 'Content-Type: application/json' \
  -d '{"text":"Olá, James"}'
```

O Hub aceita JSON com texto em `POST /v1/interact` e retorna JSON com texto inferido. Ele **não** aceita PCM nem devolve áudio. `GET /healthz` também exige chave.

## Kokoro TTS local

Depois de instalar pesos locais e montar tmpfs:

```sh
JAMES_CONFIG=config/assistant.yaml .venv/bin/python -m audio.kokoro
curl -X POST http://127.0.0.1:8090/synthesize \
  -H 'Content-Type: application/json' -d '{"text":"Olá"}' --output /tmp/assistant_audio/test.wav
```

O endpoint TTS é loopback-only e atualmente não é chamado pelo Hub. A saída do curl acima deve ser mantida em tmpfs; limpe-a após o teste.

## ESP32-S3 — estado da integração

O firmware em `firmware/esp32_satellite/` requer `POST /v1/audio/interact`, ainda não implementado no Hub. O exemplo não funciona ponta a ponta contra o servidor atual. Consulte o README do firmware antes de compilar; a configuração ESP-SR/WakeNet depende da versão local do componente/modelo.

## Documentação

- [Diretrizes de contribuição](AGENTS.md)
- [Especificação do sistema](docs/ARCHITECTURE.md)
- [Hub HTTP](hub/README.md)
- [Áudio local](audio/README.md)
- [Satélite ESP32-S3](firmware/esp32_satellite/README.md)
