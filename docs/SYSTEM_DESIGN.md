# Arquitetura do James Assistant

`docs/ARCHITECTURE.md` é a especificação arquitetural canônica do projeto. Este arquivo existe por compatibilidade com `AGENTS.md`, que historicamente referencia `docs/SYSTEM_DESIGN.md`. Consulte `ARCHITECTURE.md` antes de alterar estrutura, serviços systemd ou pipelines de áudio.

Mantenha a implementação offline, respeite o particionamento físico de CPU (Kokoro nos dois núcleos dedicados e hub/áudio nos núcleos de sistema), não divida modelos entre GPUs, preserve 30% da VRAM para cache/buffers, carregue modelos sequencialmente e mantenha áudio temporário exclusivamente em tmpfs.

O estado e as limitações de integração implementadas estão descritos nos READMEs da raiz, `hub/`, `audio/` e `firmware/esp32_satellite/`. Não assuma que um protocolo descrito como futuro já esteja implementado.
