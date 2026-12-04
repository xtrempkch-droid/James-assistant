
# James Assistant (`james-assistant`)

Servidor de assistente residencial **100% offline**, minimalista e modular para Linux, projetado para rodar como um cérebro centralizado distribuído pela casa — reaproveitando hardware acessível e sem depender de nuvem ou telemetria externa.

## Visão Geral da Arquitetura

O **James Assistant** separa rigorosamente o processamento matemático de IA da síntese de voz e da comunicação com os cômodos:

* **1 GPU = 1 Instância de IA:** Cada placa de vídeo hospeda um único modelo residente na VRAM (via `llama.cpp` com backend CUDA ou Vulkan), eliminando concorrência de memória e permanecendo em repouso (*idle*) até ser acionada.
* **Voz Isolada na CPU:** O motor de TTS (**Kokoro-82M**) roda fixado em **2 núcleos físicos dedicados** da CPU, garantindo áudio fluido sem consumir VRAM das GPUs.
* **Palavra-Gatilho (*Wake Word*) Configurável:** Escuta passiva em RAM na CPU (ou na borda em microcontroladores ESP32) com nome de ativação facilmente alterável em arquivo de configuração.
* **Hub Orquestrador Multi-Terminal:** Centraliza entradas e saídas de múltiplos cômodos (ESP32 via Wi-Fi/Cabo, DACs USB, Bluetooth e pontes locais) autenticados por chave de API (`X-API-Key`).
* **Tolerante a Discos Mecânicos (HDD):** Carregamento sequencial de modelos no *boot*, buffers de áudio 100% em RAM (`tmpfs`) e *dirty page caching* agressivo para evitar engasgos de I/O.

---

## Requisitos de Hardware

| Componente | Mínimo Funcional | Mínimo Recomendado | Observação |
| :--- | :--- | :--- | :--- |
| **CPU** | **6 núcleos físicos (6c/6t)** | 6c/12t ou superior | 2 núcleos físicos isolados para o Kokoro-82M + 4 núcleos para Linux, drivers/IRQs e Hub. Threads lógicas (SMT) não substituem núcleos físicos. |
| **GPU** | **1x GPU com 4 GB VRAM** | Múltiplas GPUs (4 GB a 8 GB+) | Suporta placas NVIDIA (CUDA) e AMD/Intel (Vulkan) na mesma máquina. |
| **Memória RAM** | **8 GB DDR3/DDR4** | **16 GB+** (para 3+ GPUs) | Usada pelo sistema, buffers `tmpfs` de áudio e cache de disco. |
| **Armazenamento** | **1x HD Mecânico 512 GB** | **1x SSD SATA 512 GB (ou NVME)** | Ideal: discos separados para SO e repositório de modelos `.gguf`. |

### Regra de Ouro para Modelos (`.gguf`)
O arquivo do modelo quantizado deve ocupar **no máximo 70% da VRAM total** da placa designada, reservando 30% para o *KV Cache* e buffers do backend:
* **GPU 4 GB VRAM:** Modelos até **~2,8 GB** (1B–3B em `Q4_K_M` / `Q5_K_M` ou Whisper/STT).
* **GPU 6 GB VRAM:** Modelos até **~4,2 GB** (3B–4B em `Q6_K` / `Q8_0`).
* **GPU 8 GB VRAM:** Modelos até **~5,6 GB** (7B–8B em `Q4_K_M`).

---

## Estrutura do Repositório

```text
james-assistant/
├── AGENT.md                  # Diretrizes arquiteturais e regras de isolamento para agentes/devs
├── README.md                 # Guia de instalação e uso
├── config/
│   └── assistant.yaml        # Palavra-gatilho, mapeamento de GPUs e chaves X-API-Key
├── docs/
│   └── SYSTEM_DESIGN.md      # Especificação técnica completa (GDS)
├── hub/                      # Orquestrador central, filas por device_id e API REST/WebSocket
├── audio/                    # Daemon de Wake Word, wrapper Kokoro-82M e roteamento PipeWire
├── deploy/                   # Unidades systemd, regras sysctl (cache HDD) e fstab (tmpfs)
└── firmware/                 # Exemplos leves para clientes ESP32-S3 (Wi-Fi/Ethernet)

```

---

## Instalação Rápida (Linux Minimal)

### 1. Clonar o Repositório

```bash
git clone [https://github.com/xtrempkch-droid/james-assistant.git](https://github.com/xtrempkch-droid/james-assistant.git)
cd james-assistant

```

### 2. Configurar Áudio em RAM (`tmpfs`) e Cache de Disco

Aplique o perfil de otimização para evitar escrita de áudio temporário no disco e amortecer logs em HDs mecânicos:

```bash
sudo cp deploy/sysctl-james-cache.conf /etc/sysctl.d/99-james-cache.conf
sudo sysctl --system

# Criar ponto de montagem tmpfs para buffers de voz do Kokoro e Wake Word
sudo mkdir -p /tmp/james_audio
sudo mount -t tmpfs -o size=512M,mode=1777 tmpfs /tmp/james_audio

```

*(Para tornar permanente após reboot, adicione a entrada correspondente de `deploy/fstab.example` ao seu `/etc/fstab`.)*

### 3. Configurar Palavra-Gatilho, GPUs e Chaves de API

Edite o arquivo `config/assistant.yaml` para definir o nome de ativação do assistente, o mapa das suas placas de vídeo e os terminais autorizados:

```yaml
assistant:
  name: "James"
  wake_word: "james"              # Alterável livremente (texto/fonema ou modelo .onnx em models/wakeword/)
  audio_tmp_dir: "/tmp/james_audio"

cpu_isolation:
  tts_cores: "0,1"                # 2 núcleos físicos exclusivos para Kokoro-82M
  system_cores: "2-5"             # Núcleos restantes para Hub, Wake Word e drivers

gpus:
  - id: 0
    backend: "vulkan"             # "cuda" ou "vulkan"
    role: "llm_main"
    model_path: "models/llm/modelo-3b-q4_k_m.gguf"
    port: 8081
  - id: 1
    backend: "cuda"
    role: "stt"
    model_path: "models/stt/whisper-small.bin"
    port: 8082

terminals:
  - device_id: "bancada_local"
    api_key: "james-key-bancada-01"
    io_type: "pipewire"           # DAC USB / P2 / Bluetooth local
  - device_id: "sala_esp32"
    api_key: "james-key-sala-02"
    io_type: "websocket"          # Microcontrolador via Wi-Fi ou Cabo Ethernet

```

### 4. Instalar e Iniciar os Serviços (`systemd`)

Os serviços sobem em **ordem sequencial** para não sobrecarregar o disco durante o carregamento dos modelos na VRAM:

```bash
sudo cp deploy/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now james-tts.service
sudo systemctl enable --now james-gpu@0.service
sudo systemctl enable --now james-hub.service

```

---

## Conectando Satélites e Microcontroladores

Qualquer dispositivo na rede local pode enviar texto ou áudio PCM para o Hub utilizando apenas o cabeçalho `X-API-Key` vinculado ao seu `device_id`. O servidor devolve o *stream* de áudio sintetizado pelo Kokoro diretamente para o terminal de origem.

### Exemplo de Requisição via HTTP (`curl` / ESP32)

```bash
curl -X POST http://<IP_DO_SERVIDOR>:8000/v1/interact \
  -H "Content-Type: application/json" \
  -H "X-API-Key: james-key-sala-02" \
  -d '{"text": "Qual a temperatura atual da sala?"}' \
  --output resposta.wav

```

---

## Documentação Adicional

* **[Especificação Técnica Completa (`docs/SYSTEM_DESIGN.md`)](https://www.google.com/search?q=docs/SYSTEM_DESIGN.md):** Detalhes sobre particionamento de CPU, dimensionamento de VRAM, *dirty page caching* e topologia do Hub.
* **[Diretrizes de Desenvolvimento (`AGENT.md`)](AGENT.md):** Regras de arquitetura para contribuidores e assistentes de código.

## Licença

Este projeto é distribuído sob licença open-source. Consulte o arquivo `LICENSE` para mais detalhes.

```
