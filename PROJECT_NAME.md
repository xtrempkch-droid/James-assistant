# James Assistant — nome do projeto

O nome canônico do projeto e do diretório de instalação é **James Assistant** (`james-assistant`). O repositório GitHub informado nesta tarefa ainda possui o slug `James-assistat`; esse slug é metadado do GitHub e não pode ser alterado por um commit de arquivos. Para corrigir também o endereço do repositório, renomeie-o em **Settings → General → Repository name** para `James-assistant` (se estiver disponível). O GitHub normalmente redireciona URLs antigas após a renomeação; atualize clones locais com `git remote set-url origin ...`.

Referências internas padronizadas:

- Instalação: `/opt/james-assistant`
- Configuração: `config/assistant.yaml`
- Diretrizes existentes: `AGENTS.md` (plural, como está versionado)
- Documento de arquitetura existente: `docs/ARCHITECTURE.md`
- Áudio em RAM: `/tmp/assistant_audio`

Não há `AGENT.md`, `docs/SYSTEM_DESIGN.md` ou arquivo `LICENSE` na árvore atual; não os referencie como se existissem.
