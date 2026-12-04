# James Assistant (`james-assistant`)

Servidor residencial local e modular, projetado para operar offline no Linux. O Hub atual fornece a API autenticada para texto; os exemplos de áudio/ESP32 documentam explicitamente as integrações que ainda dependem de endpoints adicionais.

## Arquitetura

- Uma instância independente por GPU, sem dividir um modelo entre placas; mantenha cada artefato dentro do limite de VRAM descrito em `docs/ARCHITECTURE.md`.
- Kokoro-82M isolado em dois núcleos físicos da CPU; Hub e detecção local usam os núcleos de sistema configurados.
- Wake word configurável no `config/assistant.yaml`. O detector Linux exige um modelo ONNX local, específico para a frase desejada.
- Buffers temporários de áudio devem permanecer em `/tmp/assistant_audio` montado como `tmpfs`.
- API do Hub com autenticação `X-API-Key`, filas independentes por terminal e inferência via endpoint local.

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

Execute a partir da raiz do checkout. O slug atual do repositório no GitHub ainda pode diferir do nome canônico do projeto.

```sh
python3 -m venv .venv
.venv/bin/pip install -r hub/requirements.txt -r audio/requirements.txt
```

Antes de iniciar o Hub, substitua todos os valores `REPLACE_WITH_RANDOM_SECRET_*` em `config/assistant.yaml` por chaves aleatórias únicas (mínimo 24 caracteres). Não use as chaves de exemplo em produção.

Instale os modelos localmente, sem baixar pesos durante a execução:

- `models/wakeword/wakeword.onnx`: classificador ONNX de uma frase wake word, com entrada waveform mono float32 normalizada em uma janela configurada e score de detecção na saída.
- `models/tts/kokoro-v1.0.onnx` e `models/tts/voices-v1.0.bin`: arquivos locais compatíveis com kokoro-onnx.
- Modelos de LLM/STT adequados ao backend local configurado.

Configure o ponto de áudio RAM conforme `deploy/fstab.example` antes de iniciar os serviços TTS. Verifique com `findmnt -T /tmp/assistant_audio`; o tipo precisa ser `tmpfs`.

```sh
sudo install -d -o james -g james /tmp/assistant_audio
sudo mount /tmp/assistant_audio
```

O serviço de áudio precisa ser executado em uma sessão de usuário com PipeWire acessível (`XDG_RUNTIME_DIR` válido). A configuração fornecida de serviços systemd é um ponto de partida e deve corresponder ao modo como PipeWire é executado no host.

## Hub de texto

```sh
JAMES_CONFIG=config/assistant.yaml .venv/bin/python -m hub.main
```

Requisição autenticada:

```sh
curl -X POST http://127.0.0.1:8000/v1/interact \
  -H 'X-API-Key: SUA_CHAVE_DO_TERMINAL' \
  -H 'Content-Type: application/json' \
  -d '{"text":"Olá, James"}'
```

O Hub atualmente aceita JSON com texto em `POST /v1/interact` e responde com JSON contendo o texto inferido. Ele **não** aceita PCM nem devolve áudio. `GET /healthz` também é autenticado.

## Áudio e satélite ESP32-S3 — estado de integração

`audio/wakeword.py` e `audio/kokoro.py` são processos de exemplo separados: o detector publica um evento de wake word no log; o TTS atualmente lê texto de stdin. Eles ainda não formam um pipeline Hub→TTS automatizado.

O firmware em `firmware/esp32_satellite/` é um exemplo de protocolo e depende de um endpoint de áudio que ainda não existe no Hub: `POST /v1/audio/interact` com PCM e resposta PCM. Portanto, o firmware não funciona ponta a ponta contra o Hub atual. Consulte o README do firmware antes de compilar; a configuração do ESP-SR/WakeNet depende da versão local do componente e do modelo provisionado.

## Documentação

- [Diretrizes de contribuição e arquitetura](AGENTS.md)
- [Especificação do sistema](docs/ARCHITECTURE.md)
- [Hub HTTP](hub/README.md)
- [Áudio local](audio/README.md)
- [Satélite ESP32-S3](firmware/esp32_satellite/README.md)
