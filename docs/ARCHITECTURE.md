# System Design Specification (GDS) — Servidor de Assistente Residencial Multi-GPU 100% Offline

## 1. Visão Geral e Filosofia do Projeto
Este documento define a arquitetura técnica de um servidor Linux minimalista, 100% offline e de baixo custo, projetado para operar como um cérebro residencial centralizado. O sistema foi desenhado para democratizar a automação por voz e IA local, permitindo o reaproveitamento de hardware acessível e escalabilidade horizontal sem depender de serviços em nuvem.

### Pilares Arquiteturais
1. **Isolamento Estrei­to por Dispositivo (1 GPU = 1 Instância de IA):** Elimina filas globais e concorrência de VRAM. Cada placa de vídeo hospeda exclusivamente um modelo de IA residente na memória, entrando em estado de baixo consumo (*idle*) quando ociosa.
2. **Desacoplamento de Voz (TTS na CPU):** A síntese de voz (Kokoro-82M) é isolada em núcleos físicos dedicados da CPU, garantindo áudio fluido sem roubar VRAM das GPUs.
3. **Topologia Distribuída de Entrada/Saída (Hub de Terminais):** Múltiplos pontos da casa (microcontroladores ESP32, DACs USB, Bluetooth e pontes locais) comunicam-se com o servidor central via API autenticada por chave (`API Key`).
4. **Resiliência de Armazenamento:** Suporte nativo a hardware legado (HDs mecânicos) através de carregamento sequencial e *caching* agressivo em RAM.

---

## 2. Especificações de Hardware (Mínimo vs. Recomendado)

A arquitetura prioriza o aproveitamento de peças existentes, estabelecendo pisos claros de estabilidade para evitar gargalos de concorrência.

| Componente | Mínimo Funcional | Mínimo Recomendado | Papel na Arquitetura |
| :--- | :--- | :--- | :--- |
| **CPU** | **6 núcleos físicos (6c/6t)** | 6c/12t ou superior (ex: Xeon E5 v3/v4 ou Ryzen 5+) | **2 núcleos físicos** isolados para o TTS (Kokoro); **4 núcleos** para kernel Linux, interrupções de GPUs e Hub de rede. |
| **GPU** | **1x GPU com 4 GB VRAM** (ex: RX 560, GTX 1050 Ti) | **Múltiplas GPUs de 4 GB a 8 GB+** (ex: GTX 1060 6GB, 1660 Super, RX 580 8GB, Tesla P4) | Hospeda os modelos de IA (LLM, STT/Whisper, Visão) 100% residentes na VRAM. |
| **Memória RAM** | **8 GB DDR3/DDR4** | **16 GB+** (obrigatório para 3 ou mais GPUs) | Sistema operacional, runtime do TTS, buffers de áudio em `tmpfs` e *Page Cache* de disco. Velocidade/largura de banda não são gargalos críticos. |
| **Armazenamento** | **1x HD Mecânico 512 GB** | **1x SSD SATA 512 GB** (Ideal: discos separados para SO e modelos) | Armazenamento do sistema enxuto e repositório de modelos `.gguf`. |

> **Nota sobre Contagem de Núcleos:** O mínimo de **6 núcleos físicos** ignora *threads* lógicas (SMT/Hyper-Threading) para garantir que o motor de síntese de voz não dispute unidades de ponto flutuante (FPU) com interrupções de driver das GPUs.

---

## 3. Dimensionamento de VRAM e Regra de Ouro

Como a inferência ocorre integralmente nas placas de vídeo, o modelo e seu contexto (*KV Cache*) nunca devem transbordar para a RAM do sistema (*offloading*), sob pena de perda severa de desempenho.

* **Regra de Ouro:** O tamanho do arquivo do modelo quantizado (`.gguf`) deve ocupar **no máximo 70% da VRAM total** da placa designada. Os 30% restantes são reservados para o *KV Cache* e *buffers* do backend (CUDA ou Vulkan).

### Escalonamento por Capacidade da Placa
* **Nível 1 — 4 GB VRAM (Mínimo):** Comporta modelos de até **~2,8 GB** (ex: modelos de 1B a 3B em `Q4_K_M` / `Q5_K_M`). Ideal para roteadores de intenção rápida ou STT (Faster-Whisper).
* **Nível 2 — 6 GB VRAM (Intermediário):** Comporta modelos de até **~4,2 GB** (ex: modelos de 3B a 4B em `Q6_K`/`Q8_0` com contexto longo).
* **Nível 3 — 8 GB VRAM (Avançado):** Comporta modelos de até **~5,6 GB** (ex: modelos de 7B a 8B em `Q4_K_M`) para raciocínio complexo.

---

## 4. Gerenciamento de Armazenamento e Cache Inteligente em RAM

Para viabilizar o uso de **HDs mecânicos de 512 GB** sem comprometer a responsividade do assistente:

1. **Inicialização Sequencial:** No *boot*, os serviços de IA carregam seus modelos na VRAM **um por vez**. Isso evita a disputa de leitura aleatória da agulha do disco mecânico.
2. **I/O Zero-Disco em Operação:** O diretório temporário (`/tmp`) e os *buffers* de áudio sintetizado pelo Kokoro são montados em **`tmpfs` (RAM)**. Nenhuma leitura ou gravação de áudio ocorre no disco durante o diálogo.
3. **Amortecimento de Escrita (*Dirty Page Caching*):** Logs, métricas e históricos de conversa são retidos temporariamente na RAM livre e descarregados de forma assíncrona para o HD mecânico exclusivamente durante as janelas de ociosidade (enquanto o usuário fala ou enquanto o áudio está sendo reproduzido).
4. **Pré-carregamento (*Page Cache*):** Em setups com 16 GB+ de RAM, modelos alternativos permanecem mapeados no cache de leitura do kernel para trocas rápidas sem depender da taxa de transferência do disco.

---

## 5. Arquitetura de Software e Isolamento de Recursos

```text
[Satélites / Terminais]          [Servidor Central Linux (Minimal)]
 ┌───────────────────┐
 │ ESP32 (Wi-Fi/Eth) │──┐
 ├───────────────────┤  │   ┌──────────────────────────────────────────┐
 │ DAC USB / P2      │──┼──▶│      HUB ORQUESTRADOR (4 Cores CPU)      │
 ├───────────────────┤  │   │  • Autenticação via X-API-Key            │
 │ Bluetooth Audio   │──┤   │  • Roteamento de Sessão por device_id    │
 ├───────────────────┤  │   │  • Gerenciamento PipeWire / Sockets      │
 │ Ponte Alexa/HTTP  │──┘   └──────┬───────────────┬──────────────┬────┘
 └───────────────────┘             │               │              │
                                   ▼               ▼              ▼
                          ┌──────────────┐ ┌──────────────┐ ┌──────────────┐
                          │   GPU 0      │ │   GPU 1      │ │   CPU        │
                          │ (Isolada)    │ │ (Isolada)    │ │ (2 Cores)    │
                          │ LLM Principal│ │ STT / Visão  │ │ Kokoro TTS   │
                          └──────────────┘ └──────────────┘ └──────────────┘
