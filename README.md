# James-assistant

Servidor de assistente residencial **100% offline**, híbrido CPU/GPU, com uma única
porta de entrada (o Hub) e perfis de hardware que vão de CPU-only a múltiplas GPUs.

## Status

**v1.0.0** — arquitetura aprovada. Código em construção.

- Contrato arquitetural congelado em [`doc/GDS.md`](doc/GDS.md).
- Perfis `P0`–`P2` são o alvo estável; `P3` e `P4` são experimentais.
- Nenhuma dependência de `pip` ou `venv` no Hub: Python stdlib puro.

## Requisitos de software

- **Python 3.9 ou superior**, somente biblioteca padrão (`pip` e `venv` não são usados).
- O código é verificado em 3.9 e depende de `from __future__ import annotations`.
- **Proibido** usar recursos exclusivos de 3.10+ no Hub: `match`/`case`,
  `dataclass(slots=True)`, uniões `X | Y` fora de anotação de tipo, `zip(strict=...)`,
  `itertools.pairwise`. Uniões `X | Y` só valem em anotações.
- Perfis de produção têm como referência Python 3.10+; se o piso subir, atualizar
  este item e `doc/GDS.md` §18 no mesmo commit.

## Pré-requisitos de hardware

| Perfil | CPU | RAM | GPU | Uso |
|---|---|---|---|---|
| **P0 — cpu-only** | 6c/6t | 8 GB | — | LLM e TTS na CPU |
| **P1 — gpu-simples** | 6c/6t | 8 GB | 1× ≥ 4 GB | LLM na GPU, TTS na CPU |
| **P2 — multi-gpu** | 6c/6t | 16 GB | 2–3× ≥ 4 GB | um modelo por GPU |
| **P3 — gpu-fallback** *(exp.)* | 8c/8t | 16 GB | 1× ≥ 4 GB | GPU + fallback em CPU |
| **P4 — experimental-offload** *(exp.)* | 8c/8t | 16 GB | 1× ≥ 4 GB | offload parcial, laboratório |

Regras que valem para todos os perfis:

- **1 GPU = 1 instância de IA.** Sem offload silencioso, exceto em `P4`.
- **Regra de Ouro:** o modelo `.gguf` deve ocupar **≤ 70% da VRAM**. O resto é KV cache e buffers.
- O Hub **recusa iniciar** se o perfil declarar mais núcleos do que a máquina possui.
- Dois núcleos físicos ficam dedicados ao Kokoro (TTS).

## Como instalar

1. **Base do sistema** — Debian mínimo com imagem SquashFS read-only, overlay gravável
   para `/var`, `/config` e `/models`, e partição dedicada para `/memoria`.
2. **Perfil** — escolha `P0`–`P4` no primeiro boot. O JSON correspondente em
   `profiles/` é copiado para `/config/profiles/` e validado contra o hardware.
3. **Binários externos** — instale `llama-server`, `sherpa-onnx` e `kokoro` fora do
   Hub, e coloque os modelos `.gguf` em `/models`. Nada disso é importado pelo Python.
4. **Model registry** — copie `config/models.example.json` para `/config/models.json`
   (tudo na GPU 0; serve para `P0`/`P1` e para `P2` com um modelo por placa).
   Em `P2` com modelos distintos por GPU, use `config/models.multi-gpu.example.json`
   como base — ele distribui os modelos entre as GPUs 0 e 1.
5. **Inicialização** — rode `scripts/init_db.py`, gere as saudações com
   `scripts/prerender_greetings.py` e habilite as units em `systemd/`.

Procedimento completo, incluindo layout de disco e LUKS opcional: [`doc/GDS.md`](doc/GDS.md) §14.

## Como rodar

```bash
# Hub em primeiro plano (lê /config e o perfil ativo)
python3 -m hub.main

# Alternativa via systemd
sudo systemctl enable --now hub.service kokoro.service wake-word.service
sudo systemctl enable --now llama-server@0.service   # uma por GPU
```

- **API** — `POST /v1/ask`, `GET /v1/health`, `GET /v1/version`, `POST /v1/forget`.
  Autenticação por header `X-API-Key` vinculada ao `device_id`.
- **Interface web** — `http://localhost:8080/admin`, login próprio (cookie de sessão),
  não privilegiada: edita `models.json`, prioridades, saudações e métricas.
- **Testes** — `python3 -m unittest discover -s tests`.

## Estrutura do repositório

| Caminho | Conteúdo |
|---|---|
| `doc/` | GDS, log de decisões, schemas e configs de referência |
| `hub/` | Hub orquestrador em Python stdlib (API, roteamento, janela, memória, budget, auth) |
| `scripts/` | Executáveis standalone (`init_db`, `rebuild_db`, `retention`, `prerender_greetings`, `detect_gpu`) |
| `systemd/` | Units e timers (`hub`, `kokoro`, `llama-server@`, `wake-word`, `consolidate`, `retention`) |
| `profiles/` | Perfis de hardware `P0`–`P4` em JSON |
| `tests/` | Testes `unittest` (budget, routing, window, memory, greetings) |
| `config/` | Exemplos de `devices.json`, `priorities.json` e `models.json` |

## Documentação

- [`doc/GDS.md`](doc/GDS.md) — System Design Specification v1.0.0, fonte da verdade.
- [`doc/DECISIONS.md`](doc/DECISIONS.md) — log cronológico de decisões e impactos.
- [`doc/schemas/`](doc/schemas) — contratos executáveis (SQL e JSON Schema).
- [`doc/README.md`](doc/README.md) — ordem de leitura recomendada.

## Licença

MIT. Veja [`LICENSE`](LICENSE).
