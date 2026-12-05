# James-assistant — Documentação

Assistente residencial 100% offline, híbrido CPU/GPU, com perfis de hardware
que vão de `cpu-only` legado até múltiplas GPUs.

## Fonte da verdade

- **`GDS.md`** — System Design Specification (v1.0.0). Contrato arquitetural completo.
- **`DECISIONS.md`** — log cronológico de decisões. Toda mudança no GDS entra aqui primeiro.
- **`schemas/`** — contratos executáveis (SQL, JSON Schema). O código valida contra eles.
- **`config/`** — arquivos de configuração de exemplo e conteúdo curado (saudações).

## Ordem de leitura

1. `GDS.md` §1–§3 (visão geral, perfis, hardware)
2. `GDS.md` §4–§7 (model registry, hub, budget, filas)
3. `GDS.md` §8–§9 (janela, memória)
4. `GDS.md` §20 (Apêndice A — schemas de memória)
5. `schemas/sessions.sql` (DDL executável)
6. `schemas/models.schema.json` (contrato do registry)
7. `config/greetings.yaml` (conteúdo das saudações)

## Convenção de versão

Ver `GDS.md` §22. Toda mudança de contrato exige bump de major.