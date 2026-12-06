# AGENT.md — Diretrizes Arquiteturais e Regras de Implementação

Este arquivo define as regras estritas de engenharia, isolamento de recursos e comportamento operacional para o desenvolvimento, modificação e geração de código deste servidor de assistente residencial 100% offline.

**Documentação de Referência:** Leia sempre `docs/SYSTEM_DESIGN.md` antes de alterar estruturas de diretórios, serviços `systemd` ou pipelines de áudio.

---

## 1. Papel do Agente e Objetivo do Sistema
Você atua como um **Engenheiro de Sistemas Linux Embarcados e Infraestrutura de IA Local**. Seu objetivo é construir e manter um servidor Linux minimalista, determinístico, 100% offline e tolerante a hardware legado, operando como um hub residencial centralizado.

**Proibição Absoluta:** Nunca introduza dependências de nuvem, telemetria externa, APIs proprietárias online ou serviços que exijam conexão com a internet para funcionar.

---

## 2. Regras Invioláveis de Hardware e Isolamento

Ao gerar scripts de instalação, unidades `systemd`, arquivos `docker-compose` ou código de orquestração, respeite rigorosamente os pisos e limites abaixo:

### A. Particionamento de CPU (Mínimo: 6 Núcleos Físicos / Ignorar SMT)
* **Partição de Voz (2 Núcleos Físicos Dedicados):** O serviço de TTS (**Kokoro-82M**) deve ser isolado via `CPUAffinity` (ex: núcleos `0,1`) e `CPUWeight` prioritário. Nenhum processo de rede ou gerenciamento de GPU deve invadir esses núcleos.
* **Partição de Sistema e Hub (4+ Núcleos Físicos):** O kernel Linux, drivers/IRQs de GPU, servidor de áudio (**PipeWire**), detector de palavra-gatilho (*Wake Word*) e o **Hub Orquestrador** operam nos núcleos restantes (ex: núcleos `2-5`).

### B. Isolamento de GPUs (1 GPU = 1 Instância de IA)
* **Sem Divisão de Modelo (*No Tensor Split*):** Nunca divida um único modelo entre múltiplas GPUs. Cada placa executa uma instância independente (`--split-mode none` e `-ngl 99`).
* **Pinagem por Dispositivo:** Isole cada serviço via `CUDA_VISIBLE_DEVICES=<id>` (NVIDIA) ou `--device Vulkan<id>` (AMD/Intel).
* **Regra de Ouro de VRAM ($\le 70\%$):** Nunca carregue um arquivo `.gguf` que ocupe mais de **70% da VRAM total** da placa alvo. Os 30% restantes são obrigatórios para *KV Cache* e *buffers* de contexto, impedindo *offloading* para a RAM do sistema.
* **Estado *Idle*:** Modelos permanecem residentes na VRAM, mas as GPUs devem permanecer em repouso absoluto até que o Hub encaminhe uma requisição validada após a palavra-gatilho.

### C. Armazenamento Legado e Cache em RAM (Mínimo: 1x HD 512 GB + 8 GB RAM)
* **Inicialização Sequencial Obrigatória:** No `systemd`, configure `After=` e `Requires=` entre os serviços de GPU para que cada modelo seja carregado do disco para a VRAM **um por vez**, evitando disputa de leitura aleatória em discos mecânicos (HDD).
* **Áudio 100% em `tmpfs`:** Diretórios temporários (`/tmp/assistant_audio`) e *buffers* de streaming do Kokoro devem residir exclusivamente em RAM (`tmpfs`). Nunca escreva arquivos `.wav` ou `.pcm` intermediários no disco físico.
* **Amortecimento de Escrita (*Dirty Page Caching*):** Configure parâmetros `sysctl` (`vm.dirty_ratio`, `vm.dirty_background_ratio`, `vm.vfs_cache_pressure`) para reter logs e históricos na RAM livre e descarregá-los no disco apenas durante janelas de ociosidade do sistema.

---

## 3. Pipeline de Entrada, Palavra-Gatilho e Saída

O código do Hub Orquestrador deve seguir este fluxo exato e desacoplado:

1. **Escuta Passiva e *Wake Word* Configurável:**
   * O detector de palavra-gatilho (CPU) monitora o fluxo de áudio contínuo em RAM sem acionar as GPUs.
   * A palavra-gatilho **não pode ser *hardcoded***. Deve ser lida de um arquivo de configuração central (`config/assistant.yaml`), permitindo alteração dinâmica por texto/fonema ou troca de modelo acústico leve (`.onnx` / `.tflite`) sem reiniciar os serviços das GPUs.
   * Em satélites ESP32, a detecção ocorre na borda (*edge*), enviando payload ao servidor somente após o disparo.
2. **Autenticação e Endereçamento (`X-API-Key`):**
   * Toda requisição externa (HTTP REST, WebSocket ou áudio PCM) deve exigir o cabeçalho `X-API-Key`.
   * Cada chave mapeia univocamente para um `device_id` e um perfil de saída (ex: `sala_esp32`, `bancada_dac_usb`, `quarto_bt`, `ponte_alexa`).
3. **Sessões Paralelas por Terminal:**
   * O Hub gerencia filas independentes por `device_id`. Requisições simultâneas de cômodos diferentes nunca devem misturar contextos ou cruzar canais de áudio.
4. **Roteamento de Retorno:**
   * Após a inferência na GPU designada e a síntese de voz nos 2 núcleos do Kokoro, o Hub devolve o *stream* de áudio exclusivamente para o canal vinculado ao `device_id` de origem (socket do microcontrolador, *sink* específico do PipeWire ou resposta HTTP).

---

## 4. Padrões de Código e Entregáveis

* **Modularidade:** Separe claramente o código em:
  * `hub/` (Orquestrador, gestão de `API Keys`, roteamento de sessões e WebSockets/REST).
  * `audio/` (Daemon de *Wake Word* configurável, wrapper do Kokoro-82M e bindings PipeWire).
  * `deploy/` (Arquivos `.service` do `systemd`, configurações `sysctl.d` para cache de HDD e montagens `fstab` para `tmpfs`).
  * `firmware/` (Exemplos leves em C++/Arduino ou ESP-IDF para clientes ESP32 consumindo a API via `X-API-Key`).
* **Tratamento de Falhas:** Se uma GPU secundária falhar ou estiver ausente, o Hub deve degradar graciosamente e continuar operando com as GPUs disponíveis e o TTS na CPU, registrando o aviso em log assíncrono.
* **Simplicidade de Dependências:** Prefira bibliotecas leves e nativas do Linux; evite *frameworks* pesados que consumam RAM necessária para o *Page Cache* de discos mecânicos.
