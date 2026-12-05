# Log de Decisões

Toda decisão que afeta contrato entra aqui **antes** de refletir no GDS.

Formato: `YYYY-MM-DD — vX.Y.Z — Decisão — Motivo — Impacto`

---

## 2026-12-05 — v1.0.0 — Arquitetura consolidada

**Decisão:** Aprovar GDS v1.0.0 + Apêndice A (schemas de memória).

**Motivo:** Maturação das duas arquiteturas (CPU-only + multi-GPU) em um único
documento, com decisões explícitas sobre perfis, filas, memória em duas frentes,
context budget calculado e saudações pré-renderizadas.

**Impacto:** Fundação do repositório `James-assistant` (recomeço limpo). Nenhum
código herdado do repositório anterior.

---

## 2026-12-05 — v1.0.0 — `overflow_policy` default = `reject`

**Decisão:** Política padrão de overflow é rejeitar com 429, não fazer fallback
para outro modelo.

**Motivo:** Fallback cria respostas de qualidade inconsistente (usuário pediu
modelo X, ouviu modelo Y). Rejeição com mensagem clara é previsível e honesta.

**Impacto:** `models.schema.json` marca `reject` como default. `fallback` é
opt-in por modelo.

---

## 2026-12-05 — v1.0.0 — `NoIdentityProvider` na v1.0

**Decisão:** Reconhecimento de falante desativado na v1.0. `user_id = "__anon__"`.

**Motivo:** Schema de memória já preparado para `user_id`; ativação real depende
de teste de latência (embedding ~500 ms). Chime + saudação mascaram, mas precisa
validação com hardware real.

**Impacto:** `hub/identity.py` implementa só `NoIdentityProvider` na v1.0.
`VoiceEmbeddingProvider` fica como stub com `NotImplementedError`.

---

## 2026-12-05 — v1.0.0 — `strict_context: false` default

**Decisão:** Ao fechar janela, se GPU cheia, o resumo é adiado e a janela é
liberada na hora. Truncamento de turnos antigos garante que o resumo cabe.

**Motivo:** Garantir que o fechamento nunca trave a fila. Perda de turnos antigos
é intencional e registrada em `truncated_turns`. Quem quiser contexto completo
usa `strict_context: true` (aceita travar).

**Impacto:** `window_summary.schema.json` inclui `truncated_turns`. Máquina de
estados da janela tem transição `ABERTA → SUMARIZANDO → FECHADA` que não bloqueia
novas aberturas.

---

## 2026-12-05 — v1.0.0 — Retenção default 90 dias para `raw/`

**Decisão:** Log bruto é apagado após 90 dias. `windows/`, `daily/`, `weekly/`
permanentes.

**Motivo:** Raw cresce linearmente com o uso (~KB/dia por device). 90 dias cobre
perguntas típicas ("mês passado", "semana passada"). Resumos permanentes preservam
o conhecimento de longo prazo.

**Impacto:** `scripts/retention.py` implementa TTL configurável. Usuário pode
aumentar ou diminuir via `/config/priorities.json`.