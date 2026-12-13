# GDS — Servidor de Assistente Residencial Híbrido CPU/GPU

**Versão:** 1.0.0
**Data:** 2026-12-05
**Status:** Aprovado (arquitetura + Apêndice A)
**Projetos-base:** `Assistente-d-casa` (CPU-only, imutável, stdlib) + arquitetura multi-GPU anexada
**Propósito:** Fonte da verdade para geração de código. Qualquer prompt deve derivar deste documento.

---

## 1. Visão Geral e Filosofia

Servidor Linux minimalista, **100% offline**, de baixo custo, que opera como cérebro residencial centralizado. Aceita **perfis** que vão de CPU-only legado até múltiplas GPUs, mantendo uma **única base de código** e uma **única porta de entrada** (o Hub Orquestrador).

### Pilares

1. **Perfis como topologia, não como isolamento.** O perfil declara CPUs, GPUs, wake word, fila e storage. O isolamento de núcleos é consequência do perfil, validado no boot.
2. **1 GPU = 1 instância de IA (exceto perfil experimental).** Cada lane ocupa uma GPU inteira. Sem offload silencioso, sem split-mode fora do perfil experimental.
3. **Hub é a única porta.** Nenhum dispositivo fala direto com `llama-server`. Autenticação por `X-API-Key` vinculada a `device_id`.
4. **Python puro (stdlib) no Hub.** Sem `pip`, sem `venv`. Dependências externas só em binários (`llama-server`, `sherpa-onnx`, `kokoro`), lançados via `systemd`.
5. **Boot sequencial em série.** Modelos carregam um por vez, mesmo com GPUs, para não saturar HD mecânico.
6. **Memória em duas frentes.** Log bruto imutável (append-only) + resumos derivados. Nada de perda silenciosa.
7. **Regra de Ouro de VRAM.** Modelo `.gguf` ≤ 70% da VRAM da placa. 30% para KV cache + buffers. Context budget calculado no boot, nunca escrito à mão.
8. **Imagem imutável + overlay gravável.** SquashFS RO para o sistema; overlay para `/var`, `/models`, `/config`, drivers.

### Escopo

**v1.0 (este documento):** perfis `P0`–`P2` estáveis, `P3`/`P4` experimentais. Wake word híbrido. Reconhecimento de falante desativado (`NoIdentityProvider`). Interface web para model registry e prioridades.

**v1.1 (após teste):** perfil `gpu-fallback` validado. Reconhecimento de falante por embedding. Consolidação diária ativa.

**Experimental (não padrão):** perfil `experimental-offload` (GPU + CPU simultâneo). Split-mode entre GPUs.

---

## 2. Perfis de Hardware

| Perfil | CPU | RAM | GPU | Uso |
|---|---|---|---|---|
| **P0 — cpu-only** | 6c/6t mínimo | 8 GB | — | Herança do `Assistente-d-casa`. LLM na CPU, TTS na CPU. |
| **P1 — gpu-simples** | 6c/6t mínimo | 8 GB | 1× ≥ 4 GB | LLM na GPU, TTS na CPU. Sem fallback. `reject_on_gpu_unavailable: true`. |
| **P2 — multi-gpu** | 6c/6t mínimo | 16 GB | 2–3× ≥ 4 GB | Modelos diferentes por GPU (ou replicado com balanceamento). |
| **P3 — gpu-fallback** *(experimental)* | 8c/8t mínimo | 16 GB | 1× ≥ 4 GB | LLM na GPU + fallback em CPU dedicada. Requer teste. |
| **P4 — experimental-offload** | 8c/8t mínimo | 16 GB | 1× ≥ 4 GB | LLM grande com offload parcial. Só para laboratório. |

### Partição de CPU por perfil

| Perfil | system | hub | tts | llm_cpu |
|---|---|---|---|---|
| P0 | 2 | 2 | 2 | 0 (LLM usa system+hub) |
| P1 | 2 | 2 | 2 | — |
| P2 | 2 | 2 | 2 | — |
| P3 | 2 | 2 | 2 | 2 |
| P4 | 2 | 2 | 2 | 2 |

**Validação no boot:** o Hub recusa iniciar se o perfil declarar mais núcleos do que os disponíveis. Falha explícita, não silenciosa.

Schema do perfil: `doc/schemas/profile.schema.json`.

---

## 3. Schema do Perfil (JSON)

Localização: `/config/profiles/<nome>.json`. Lido no boot; validado contra hardware.

```json
{
  "name": "gpu-simples",
  "cpu": {
    "system_cores": [0, 1],
    "hub_cores":    [2, 3],
    "tts_cores":    [4, 5],
    "llm_cpu_cores": []
  },
  "gpus": [
    { "index": 0, "role": "inference" }
  ],
  "wake_word": {
    "mode": "hybrid",
    "engine": "sherpa-onnx",
    "cpu_cores": [2, 3]
  },
  "storage": {
    "image_type": "squashfs-overlay",
    "tmpfs_mb": 2048,
    "memoria_device": "/dev/sdXN",
    "encrypt_memoria": false
  },
  "reject_on_gpu_unavailable": true
}
```

**Regra:** o perfil **não** declara `context_budget_tokens`, `max_queue` ou `overflow_policy`. Esses são **calculados/derivados** e vivem no model registry (runtime).

---

## 4. Model Registry

Localização: `/config/models.json`. Editável pela interface web (não privilegiada). O Hub lê, valida e roteia. Schema: `doc/schemas/models.schema.json`.

### Schema (resumo; ver arquivo para completo)

```json
{
  "models": [
    {
      "name": "assistente-principal",
      "role": "llm",
      "gpu": 0,
      "port": 8081,
      "model_file": "/models/qwen2.5-7b-q4_k_m.gguf",
      "capabilities": ["chat", "home_control"],
      "context_budget_tokens": "AUTO",
      "cache_type": "fp16",
      "max_queue": 4,
      "queue_ttl_s": 30,
      "overflow_policy": "reject",
      "fallback_model": null,
      "strict_context": false,
      "max_windows_per_gpu": "AUTO",
      "priority": "normal"
    }
  ]
}
```

### Campos `AUTO`

- `context_budget_tokens` — calculado no boot (Seção 6).
- `max_windows_per_gpu` — derivado do budget e do contexto médio por janela.

O Hub **recusa iniciar** um modelo cujo `context_budget_tokens` exceda o valor calculado (proteção contra offload silencioso).

### Política de overflow (por modelo)

- `reject` **(default)** — retorna 429 com `retry_after`. Previsível.
- `fallback` — encaminha para `fallback_model`, se configurado. Aviso no payload.
- `wait` — enfileira com TTL. Bom para STT (não quer perder o áudio).

---

## 5. Hub Orquestrador

### Princípios

- **Python stdlib puro.** Nenhuma dependência de GPU importada no Hub. Detecção via `subprocess`.
- **Não privilegiado.** Roda como usuário `hub`. Escolha de perfil só no boot.
- **Estado declarativo.** Lê `/config/models.json`; não decide topologia.
- **Porta única.** Todo tráfego passa por aqui.

### Endpoints (contrato mínimo v1.0)

| Método | Rota | Auth | Descrição |
|---|---|---|---|
| `POST` | `/v1/ask` | `X-API-Key` | Envia áudio ou texto. Retorna stream de áudio ou erro. |
| `GET` | `/v1/health` | nenhum | Status do Hub (não revela configs internos). |
| `GET` | `/v1/version` | nenhum | Versão do Hub. |
| `POST` | `/v1/forget` | `X-API-Key` | Apaga memória bruta de um período. |
| `GET` | `/admin/*` | login web (cookie) | Interface web: registry, prioridades, métricas. |

### Identificação da imagem na tela de login

`scripts/build-image.sh` grava `/etc/james-build` (campos `build`, `commit`,
`base`, `perfil`) e o mesmo número no `credentials.txt` (linha `Build:`). O
painel lê esse arquivo e mostra, **sem exigir login**:

```
Esta máquina: build 2026-12-13T19:10:22Z · commit ec35350.
Compare com a linha Build: do credentials.txt. Se não bater, a imagem é outra
e as senhas do arquivo não servem aqui.
```

Motivo: o relato recorrente "gravei a imagem e a senha do credentials.txt não
funciona" — em que a senha estava certa, mas a máquina rodava outra imagem. Sem
console, sem SSH e sem senha, a tela de login era o único lugar onde essa
resposta podia aparecer. A linha também aparece na tela de bloqueio por
tentativas e na de senha recusada, que é justamente onde a dúvida surge.

Arquivo ausente (imagem anterior a este recurso) ou ilegível: a linha não é
renderizada, e nada mais muda.

### Parâmetros de `/v1/ask`

- `device_id` — derivado da `X-API-Key`.
- `input_mode` — `"audio"` ou `"text"`.
- `audio_format` — `"pcm_s16le_16k"` (padrão) ou `"opus"`.
- `model` — nome do modelo (default: primeiro `llm` da lista).
- `include_memory` — `true`/`false` (default `false`). Ativa busca no SQLite FTS5.
- `response_mode` — `"audio_stream"` (default) ou `"text"`.
- `window_ttl_s` — tempo máximo de silêncio antes de encerrar janela (default: `60`).

### Códigos de erro

- `200` — sucesso.
- `400` — requisição malformada.
- `401` — API Key inválida.
- `409` — janela já aberta para o device (quando `window_policy: single`).
- `429` — fila cheia. Corpo inclui `retry_after_s`. Corpo amigável: `"estou com muitos pedidos agora, tente em X segundos"`.
- `503` — modelo indisponível (GPU caiu, não carregou, ou perfil rejeitou).

### Contrato de áudio

- **Entrada:** PCM signed 16-bit little-endian, 16 kHz, mono. Opus opcional.
- **Saída:** WAV 24 kHz mono (Kokoro). Stream em chunks de 100–200 ms.
- **Chime:** WAV pré-renderizado, 100 ms, entregue **antes** da saudação.
- **Saudação:** WAV pré-renderizado, 1–1,5 s, entregue após o chime.
- **Resposta:** texto → Kokoro → WAV em `tmpfs` → stream de volta ao device.

---

## 6. Cálculo de Context Budget no Boot

### Fase A — Descoberta

1. Enumera devices via `llama-cli --list-devices` (ou equivalente). Fallback: `nvidia-smi`, `rocm-smi`, `/sys/class/drm/card*/device/mem_info_vram_total`, `xpu-smi`.
2. Lê header GGUF (Python `struct`) para `n_layer`, `n_head_kv`, `n_embd_head_k`, `n_embd_head_v`, `n_ctx_train`.
3. Calcula `bytes_per_token` do modelo.
4. Calcula:

```
budget_total  = vram_total × 0.70
kv_budget     = budget_total − model_size_in_vram
max_tokens    = kv_budget / bytes_per_token
budget_final  = min(max_tokens × 0.85, n_ctx_train)
```

O `× 0.85` reserva **15% para o fechamento da janela** (resumo).

### Fase B — Validação

1. Sobe `llama-server` com `-c <budget_final>`, `-ngl 99`, `--split-mode none`.
2. Consulta `/health` e `/props`.
3. Confirma que contexto efetivo = `budget_final`.
4. Se falhar: **não finge sucesso**. Loga motivo e marca modelo como `unavailable` na interface.

### Caveats (declarados no README/UI)

- **APU/iGPU** (VRAM compartilhada) → bail out com mensagem clara ("use cpu-only ou GPU dedicada").
- **Modo desktop** → compositor pode roubar VRAM entre Fase A e B. Folga de 15% cobre; UI avisa.
- **Multi-GPU com mesmo modelo** → cada lane calcula budget independente.

### Texto gerado na interface web

> *"Sua GPU (X GB) com o modelo `Y` suporta ~N tokens de contexto. Isso dá cerca de M turnos de conversa antes do resumo automático. Ative KV cache `q8_0` para dobrar o contexto com perda mínima."*

Os números vêm de `effective_budget.json` gerado no boot. **Não são escritos à mão.**

---

## 7. Política de Filas

### Por modelo

- Fila FCFS **dentro** da fila de cada modelo.
- **Aging + slot reservado**:
  - `prioridade_efetiva = prioridade_base + (tempo_espera_s / 10)`
  - 1 slot por fila reservado para prioridade `low`, inacessível a `high`/`normal`.
- Implementação: `heapq` da stdlib.

### Entre GPUs (mesmo modelo replicado)

- Balanceamento por **menor fila pendente** entre as GPUs que rodam aquele modelo.
- Se uma GPU tem fila 0 e outra tem 3, novo pedido vai para a de fila 0.

### Transbordo

- `max_queue` e `queue_ttl_s` no registry.
- Acima de `max_queue` → **429** com `retry_after_s`.
- Pedido na fila além de `queue_ttl_s` → descartado, cliente recebe timeout.

### Valores iniciais sugeridos (calibrar por teste — Seção 16)

- `max_queue`: 4 GB → 3; 8 GB → 5; 16 GB+ → 8.
- `queue_ttl_s`: 30 s para LLM, 10 s para STT.
- Fator de aging: 10 s.

---

## 8. Máquina de Estados da Janela

```
FECHADA ──wake──▶ ABERTA ──turno──▶ ABERTA ──silêncio/“tchau”──▶ ENCERRANDO ──resumo──▶ FECHADA
                     │                                              │
                     └─contexto ≥ 85% do budget──▶ SUMARIZANDO ─────┘
```

### Regras

- **1 janela por `(device_id, user_id)`** — v1 com `user_id = "__anon__"`, ou seja, 1 janela por device.
- **Estados ENCERRANDO e SUMARIZANDO consomem GPU.** O resumo é mais um turno na fila (prioridade `low`).
- **Se GPU cheia no fechamento:** resumo é adiado, janela é liberada **na hora**, resumo entra na fila `low`. `strict_context: false` (default) → trunca turnos antigos antes de resumir, garante que cabe.
- **`strict_context: true`** → janela pode ficar presa esperando GPU para resumir. Não recomendado.
- **`max_windows_per_gpu`** = `floor(context_budget_tokens / contexto_médio_por_janela)`. Ex.: budget 12k, contexto médio 2k → 6 janelas. Com margem (85%), 5.

### Troca de falante (quando `IdentityProvider` ativo)

- Reconhecimento detecta segundo falante durante janela aberta → **fork**: nova janela abre para o segundo falante.
- Contexto anterior é compartilhado (herança do log bruto) até o ponto do fork.
- Janela original continua para o primeiro falante.

---

## 9. Memória — Visão Geral

A arquitetura de memória está detalhada no **Apêndice A (Seção 20)**. Resumo:

- `/memoria` é **partição dedicada**, com subdiretórios `raw/`, `windows/`, `daily/`, `weekly/`.
- **Raw é append-only, imutável, JSONL.** Fonte da verdade para reconstrução.
- **`sessions.db` é índice SQLite FTS5, derivado, reconstruível.**
- **Frente 1:** resumo de janela no fechamento. Lossy, intencional.
- **Frente 2:** consolidação diária a partir do raw. Sem perda.
- **Rollups semanais** para manter o índice controlado.
- **Recuperação** via `include_memory: true` + heurística de intenção.
- **Privacidade:** criptografia LUKS opcional, retenção 90 dias default para raw, comando `/v1/forget`.

---

## 10. Wake Word

### Modo híbrido (default)

| Origem | Onde detecta | Engine |
|---|---|---|
| ESP32-S3 (rede) | **Na borda** | Firmware dedicado |
| DAC USB / P2 / Bluetooth | **Na CPU** (núcleos `hub_cores`) | Sherpa-ONNX ou OpenWakeWord |

### Configuração

`/config/wake_word.yaml` — schema em `doc/config/wake_word.example.yaml`.

### Fluxo de ativação

1. Escuta passiva em `tmpfs` (RAM, sem gravação em disco).
2. Wake event → toca chime (100 ms, pré-renderizado) + saudação (1–1,5 s, pré-renderizada).
3. Abre janela, inicia captura de comando.
4. Somente áudio **após** o wake word é enviado ao Hub.

---

## 11. TTS e Áudio

### Kokoro-82M

- Roda nos núcleos `tts_cores` (2 físicos).
- Recebe texto, devolve WAV 24 kHz mono em stream.
- Cache de TTS por `hash(texto + voz + velocidade)`.

### Saudações pré-renderizadas

**~30 variações curadas** em 7 categorias. Conteúdo completo em `doc/config/greetings.yaml`.

| Categoria | Nº | Uso |
|---|---|---|
| `morning` | 5 | 05:00–12:00 |
| `afternoon` | 5 | 12:00–18:00 |
| `evening` | 4 | 18:00–05:00 |
| `generic` | 5 | Fallback / horário ambíguo |
| `return` | 4 | Mesmo device, < 5 min de inatividade |
| `first_today` | 3 | Primeiro turno do dia no device |
| `playful` | 4 | Opcional, ativável por device |

### Cache

- Localização primária: `tmpfs` (~3 MB).
- Localização persistente: `/var/cache/greetings/`.
- No boot: hash do texto+voz+velocidade comparado ao cache; só re-sintetiza o que mudou.
- Boot inicial: ~70 s de síntese (última etapa, só Kokoro, não soma ao tempo crítico).
- Boots subsequentes: ~0 s se config não mudou.

### Anti-repetição

- Hub mantém, por device, as últimas 3 saudações usadas.
- Evita repetir. Se só há 2 na categoria, alterna com `generic`.

### Saudação por texto no chat web

O chat do painel (`/admin/chat`) abre com uma frase do **mesmo** `greetings.yaml`,
na categoria que a seleção acima indicar e com a mesma anti-repetição. Não é
áudio: usa o campo `text` do item, então funciona antes de qualquer pré-render.

- Primeira abertura do dia → frase completa (`first_today`).
- Reabrir minutos depois → categoria `return` ("Pode falar", "Mais alguma coisa?").
- Só aparece na conversa vazia; havendo histórico, a saudação sai de cena.
- `greetings.yaml` ausente ou inválido → a página cai em "Como posso lhe ajudar?".
- Estado próprio do painel: `/var/lib/hub/chat_greeting.json` (o Hub usa outro
  arquivo; os dois são processos distintos).
- `greeting_enabled` do device vale para a saudação **falada**; o chat sempre
  cumprimenta, porque a frase é o estado vazio da tela.

### Chime

- WAV pré-renderizado, 100 ms, ~30 KB.
- **Obrigatório.** Saudação é opcional por device.

### Seleção de saudação

```
se device teve atividade < 5 min → categoria "return"
senão se primeiro turno do dia no device → "first_today"
senão se playful ativo E não houve 2 falhas seguidas → "playful" (50% do tempo)
senão → categoria do horário
```

---

## 12. Reconhecimento de Falante

### v1 — `NoIdentityProvider`

- `user_id = "__anon__"` para todos.
- Schema do `/memoria` já preparado para `(device_id, user_id, window_id, turn_id, speaker_id)`.
- Sem custo de latência.

### Protocolo plugável

```python
class IdentityProvider(Protocol):
    def identify(self, audio_pcm: bytes, device_id: str) -> str | None: ...
```

- `NoIdentityProvider` — default v1.
- `VoiceEmbeddingProvider` — SpeechBrain/Resemblyzer, ~500 ms de latência, roda na CPU (núcleos `hub_cores`).
- `PinProvider` — "sou o João", via STT.
- `DeviceSelectorProvider` — se device tiver tela.

### Comportamento com provider ativo

- Wake word → chime + saudação → embedding → identifica falante.
- `user_id` entra na chave da janela.
- Troca de falante no meio da janela → **fork** (nova janela para o novo falante).

### Preparado para ativar (v1.1)

Custo mascarado por chime + saudação. Latência total estimada: 1,5 → 2,3 s. Aceitável.

---

## 13. Segurança

### API Key

- Gerada por device, estática, configurada localmente.
- Header `X-API-Key` obrigatório em `/v1/ask`.
- `device_id` vinculado à chave no `/config/devices.json`.
- Sem criptografia de transporte (rede local confiável) **ou** TLS self-signed opcional via perfil.

### Interface web

- Autenticação **separada** das API Keys de device.
- Login usuário/senha + cookie de sessão (HMAC assinado, chave em `/etc/hub/secret`).
- **Não privilegiada.** Edita `models.json`, prioridades e configs. **Não** troca perfil de hardware (isso exige reboot).
- Escuta em `localhost:8090` (ou IP local com login). A `:8080` é do Hub e a `:8081-8083` é a faixa dos `llama-server` em `models.json`.

### Hub não é root

- Roda como `hub:hub`.
- `sudoers` restrito apenas a `systemctl restart hub-models.target` se necessário (a definir na implementação).
- Troca de perfil = edição manual + reboot, ou instalador.

---

## 14. Armazenamento e Imagem

### Estratégia

- **SquashFS RO** para sistema base.
- **Overlay gravável** em partição separada para `/var`, `/config`, `/models`, drivers.
- **Partição dedicada** para `/memoria` (ext4 ou btrfs), separada.
- **`tmpfs`** para `/tmp` e buffers de áudio.

### Boot sequencial

1. Kernel + init.
2. Sistema base (SquashFS).
3. Overlay montado.
4. `/memoria` montada (opcionalmente com LUKS).
5. Wake word daemon (CPU).
6. Kokoro (CPU) — síntese de saudações cacheadas.
7. GPUs **uma por vez**: descoberta → validação → `llama-server`.
8. Hub orquestrador.
9. PipeWire.
10. Interface web (se habilitada).

### Update

- SquashFS substituível por A/B (dois slots).
- Overlay preservado.
- Rollback = selecionar slot antigo no bootloader.

---

## 15. Interface Web

### Instalação (primeiro boot)

- Escolha de perfil (P0–P4).
- Configuração de `memoria_device` e opção de criptografia.
- Geração das API Keys iniciais por device.

### Runtime (não privilegiada)

- Edição de `models.json` (adicionar/remover modelos, mudar GPU, overflow policy).
- Prioridade por modelo e por device.
- Configuração de saudação por device (on/off, playful on/off).
- Configuração de wake word (`wake_word.yaml`).
- Métricas (read-only): fila atual, latência p50/p95, taxa de 429, contexto usado por modelo.

### Troca de perfil

- **Somente no boot.** Interface exibe perfil atual; troca exige editar config + reboot.

---

## 16. Pendente de Calibração por Teste

Itens marcados `AUTO` ou com valores iniciais **sugeridos** (não definitivos):

1. `max_queue` por faixa de GPU.
2. `queue_ttl_s` por modelo.
3. Fator de aging.
4. `max_windows_per_gpu` efetivo.
5. Viabilidade do perfil P3 (gpu-fallback).
6. Viabilidade do perfil P4 (experimental-offload).
7. Latência real do `VoiceEmbeddingProvider`.
8. Tempo real de síntese do Kokoro para as saudações.
9. Tempo de consolidação diária por device.
10. Acurácia do FTS5 para perguntas reais.
11. Tempo de rebuild do `sessions.db` com N meses de dados.

---

## 17. Compatibilidade com Projetos-Base

### Herança do `Assistente-d-casa`

- **Mantido:** sistema imutável, Python stdlib no Hub, boot sequencial, `tmpfs` para áudio, perfis de hardware, `isolcpus`/`taskset`, config.yaml do Kokoro.
- **Alterado:** `hardware.json` → `profiles/*.json` (schema novo). Perfis CPU-only continuam válidos no formato novo.
- **Descartado:** nada. P0 é equivalente ao projeto original, re-expresso no schema novo.

### Herança do `James-assistant` (original, descartado)

- Repositório antigo apagado. Recomeço limpo a partir deste GDS. Nenhuma decisão de arquitetura anterior é herdada.

---

## 18. Glossário

- **Perfil:** declaração de topologia (CPU, GPU, storage, wake word) escolhida na instalação. Define o isolamento de núcleos.
- **Model Registry:** lista editável de modelos, GPUs, portas, capacidades, filas e políticas. Lido pelo Hub em runtime.
- **Lane:** instância de inferência (1 GPU + 1 modelo + 1 porta). No modo experimental, pode ocupar N GPUs.
- **Janela de conversa:** do wake word ao encerramento (silêncio ou "tchau"). Tem TTL e limite de VRAM.
- **Context budget:** número de tokens de contexto que cabem na VRAM da GPU com o modelo carregado, calculado no boot.
- **Frente 1:** resumo de janela no fechamento. Lossy.
- **Frente 2:** consolidação diária a partir do log bruto. Sem perda.
- **Raw log:** log bruto append-only em JSONL, imutável, fonte da verdade para a frente 2.
- **Saudação:** frase curta pré-renderizada que mascara latência de embedding/STT/LLM.
- **Chime:** som de 100 ms que confirma wake word. Obrigatório.
- **Aging:** mecanismo que aumenta prioridade de pedidos antigos para evitar inanição.
- **Fact:** tupla `(entity, attribute, value)` com `valid_from/valid_to` e `confidence`, extraída na consolidação diária.
- **`superseded_by`:** encadeamento entre fatos; quando um fato novo substitui um antigo, o antigo aponta para o novo.

### Notas de implementação (pós-v1.0.0)

- **Python 3.9+ com `from __future__ import annotations`.** O projeto foi
  testado em 3.9; features 3.10+ (`match/case`, `dataclass(slots=True)`,
  `X | None` sem o `from __future__`) são proibidas. O `union type` do
  `typing` é o único açúcar usado — `from __future__ import annotations`
  faz a sintaxe 3.10 funcionar em 3.9 apenas em posições de anotação, não
  em runtime (não usar `isinstance(x, A | B)`).
- **Retenção de memória — dois formatos aceitos.** O §A.7 e o §16
  referenciam `retention_days_raw` no topo do `priorities.json`; o arquivo
  versionado `config/priorities.example.json` usa `retention.raw_days`
  aninhado. `scripts/retention.py` aceita **os dois formatos** desde a
  implementação (v1.0.0), porque o exemplo do próprio repo ficaria
  silenciosamente ignorado se só o formato do GDS fosse aceito. O formato
  canônico para novas configs é o do `priorities.example.json`; o do GDS
  fica como compatibilidade. Renomear as chaves do GDS exigiria bump de
  major (§22).

### Compatibilidade de Python

O alvo declarado é Python 3.10+. A implementação da v1.0.0 roda em **Python 3.9+**
com `from __future__ import annotations`, porque o ambiente de referência
(Debian estável) ainda entrega 3.9.

- **Permitido em 3.9:** anotações com `X | Y`, generics de builtin (`dict[str, int]`),
  `str.removeprefix`/`str.removesuffix`.
- **Proibido (exclusivo de 3.10+):** `match`/`case`, `dataclass(slots=True)`,
  uniões `X | Y` fora de anotação, `zip(strict=...)`, `itertools.pairwise`.
- Subir o piso para 3.10 exige atualizar este item e o `README.md` no mesmo commit.

---

## 19. Estrutura do Repositório

```
James-assistant/
├── README.md
├── LICENSE
├── doc/                            ← este documento e schemas
│   ├── README.md
│   ├── GDS.md
│   ├── DECISIONS.md
│   ├── schemas/                    ← contratos executáveis
│   ├── config/                     ← configs de exemplo + greetings
│   └── ...
├── hub/                            ← Python stdlib puro
├── scripts/                        ← executáveis standalone
├── systemd/                        ← units e timers
├── profiles/                       ← P0–P4 como arquivos JSON
├── tests/                          ← unittest da stdlib
└── config/                         ← configs de exemplo para o instalador
```

Detalhamento em `doc/README.md`.

---

## 20. Apêndice A — Schemas de Memória

### A.1 Princípios

1. **Raw é a fonte da verdade.** `sessions.db` é índice derivado, **reconstruível** a partir de `raw/`.
2. **Nenhum dado é apagado silenciosamente.** Truncamento no resumo de janela é intencional e registrado em `truncated_turns`.
3. **Toda referência é explícita.** Resumos citam `window_id` e `raw_refs`.
4. **Reconstrução sempre possível.** Se `sessions.db` corromper, `DELETE` + rebuild no boot.
5. **Retenção por diretório.** `raw/` tem TTL; `windows/`, `daily/`, `weekly/` são permanentes.

### A.2 Layout de `/memoria`

```
/memoria
├── raw/                  # append-only, imutável
│   └── YYYY/MM/DD/
│       ├── device_sala.jsonl
│       └── device_quarto.jsonl
├── windows/              # resumos de janela
│   └── YYYY/MM/DD/window_<id>.json
├── daily/                # consolidação diária
│   └── YYYY/MM/DD/summary_<device>_<user>.json
├── weekly/               # rollup semanal
│   └── YYYY-Www/summary_<device>_<user>.json
└── sessions.db           # SQLite FTS5, derivado
```

### A.3 DDL do `sessions.db`

Ver `doc/schemas/sessions.sql`. Resumo das tabelas:
- `devices`, `windows`, `daily_summaries`, `weekly_summaries`, `facts`, `maintenance_log`.
- `search_index` (FTS5 unificada).

### A.4 Formatos JSON

- Resumo de janela: `doc/schemas/window_summary.schema.json`.
- Resumo diário: `doc/schemas/daily_summary.schema.json`.
- Rollup semanal: `doc/schemas/weekly_summary.schema.json`.

### A.5 Resolução de conflito de fatos

Quando `(entity, attribute)` recebe novo `value`:
1. Fecha o fato antigo: `valid_to_ts = novo valid_from_ts`, `superseded_by = novo fact_id`.
2. Insere o novo com `valid_from_ts` do dia.
3. Leitura: `WHERE valid_to_ts IS NULL`.
4. Se `confidence` do novo < 0.5: grava com `valid_to_ts = valid_from_ts` (fato de curta duração, não supersede).

### A.6 Rebuild do `sessions.db`

- Trigger: falha de `PRAGMA integrity_check` no boot; `POST /admin/rebuild`; pós-`forget` grande.
- Procedimento: renomeia DB corrompido, recria, varre JSONs de `windows/`, `daily/`, `weekly/`, repopula tabelas e FTS5, reinsere `devices`, loga em `maintenance_log`.
- Fatos reconstruídos dos `daily_summaries` em ordem cronológica.

### A.7 Job de retenção

- `systemd timer` diário (03:30, após consolidação).
- `raw/` com idade > `retention_days_raw` (default 90) → apaga `.jsonl` do dia.
- Se houver referência em `windows.raw_refs`, **trunca linhas** (marca `__truncated__: true`, preserva hash).
- `windows/`, `daily/`, `weekly/` permanentes (default).

### A.8 Cascata do `/v1/forget`

Payload: `{"from":"...","to":"...","device_id":"..."}` (opcionais).

Ordem:
1. `DELETE FROM facts WHERE source_day BETWEEN ? AND ?`.
2. `DELETE FROM daily_summaries` (+ arquivos).
3. `DELETE FROM weekly_summaries` que intersecta (regenera no próximo timer).
4. `DELETE FROM windows` (+ arquivos).
5. `DELETE FROM search_index` afetados.
6. Apaga `raw/` do período (com `shred` se LUKS não estiver ativo).
7. Loga em `maintenance_log`.

Garantia: após `forget`, nenhum dado do período é recuperável via Hub.

### A.9 Edge cases

| Caso | Comportamento |
|---|---|
| Resumo referencia raw apagado por retenção | Resumo válido; `raw_refs` "morto". UI indica "raw indisponível para auditoria". |
| Fato extraído de janela truncada | Fato continua válido (extraído do raw antes do truncamento). |
| `forget` de um dia coberto por weekly | Weekly apagado; regenera no próximo timer. |
| Duas janelas com mesmo `(device, user)` abertas | Impossível por design; segunda recebe 409. |
| `sessions.db` corrompido no boot | Renomeia, reconstrói, loga. Se rebuild falhar, Hub inicia em modo degradado (só raw, sem busca). |
| Relógio do sistema volta no tempo | Timestamps externos podem duplicar; FTS5 não depende de ordem. |

### A.10 O que **não** entra no DB

- Áudio bruto (só `audio_hash` no raw).
- Configuração (models.json, priorities.json são fonte).
- API keys (`/config/devices.json`).
- Prioridades (`/config/priorities.json`).

---

## 21. Próximos Passos (para geração de código)

Ordem sugerida de prompts para o DeepSeek:

1. **DDL executável** (`doc/schemas/sessions.sql`) + `scripts/init_db.py`.
2. **Model registry + validação** (`hub/routing.py` + `doc/schemas/models.schema.json`).
3. **Cálculo de context budget** (`hub/budget.py` + `hub/gpu.py` + `scripts/detect_gpu.py`).
4. **Hub `/v1/ask` + filas + aging** (`hub/api.py` + `hub/routing.py`).
5. **Máquina de estados da janela** (`hub/window.py`).
6. **TTS + saudações** (`hub/greetings.py` + `scripts/prerender_greetings.py`).
7. **Memória** (`hub/memory.py` + `scripts/rebuild_db.py` + `scripts/retention.py`).
8. **Interface web** (`hub/admin.py`).

Cada prompt cita este GDS e **não reabre decisões consolidadas**.

---

## 22. Convenção de Versionamento

- **v1.0.0** — arquitetura + Apêndice A aprovados (este documento).
- **v1.0.x** — correção de texto/schema, sem mudar contrato.
- **v1.1.0** — adição compatível (ex.: `IdentityProvider` real, `P3` validado).
- **v2.0.0** — quebra de contrato (ex.: mudança de schema do `sessions.db`).

Toda mudança entra primeiro em `doc/DECISIONS.md` com data, decisão, motivo. Depois reflete no GDS e nos schemas. Prompt subsequente cita a versão.

---

**Fim do GDS v1.0.0.**