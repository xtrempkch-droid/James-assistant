# Referência técnica de uso

> **Instalou por uma imagem pronta?** Comece pelo tutorial do seu sistema:
> [tutorial-ubuntu.md](tutorial-ubuntu.md) ou
> [tutorial-alpine.md](tutorial-alpine.md). Eles trazem o passo a passo com os
> comandos **daquele** sistema e não presumem nada.
>
> Este arquivo é a referência dos recursos comuns aos dois: cadastro de
> aparelhos, API, memória, consolidação, retenção e saudações. Quando um comando
> difere entre systemd e openrc, aparecem os dois, com o sistema indicado.

Este tutorial assume que a instalação do [`README.md`](README.md) terminou:
`james-hub.target` ativo (Ubuntu) ou `rc-status` limpo (Alpine), `/memoria`
montada e os configs em `/config`.
Todos os comandos foram executados neste repositório antes de entrar aqui.

## 0-A. Chegou por um pendrive? Comece aqui

Se a máquina foi instalada a partir de uma imagem pronta, o sistema já está
pronto: você não precisa instalar nada nem responder perguntas. Os passos são
só estes.

| Imagem | Ao ligar | Precisa escolher algo? |
|---|---|---|
| Ubuntu (`.img`, ~847 MB) | inicia sozinho, roda ao vivo | não |
| Alpine (`.img`, ~600 MB) | inicia sozinho, sistema já no disco | não |

1. Ligue a máquina com o pendrive; escolha boot por USB na BIOS/UEFI.
2. Não toque em nada e espere a tela de `login:`.
3. Entre como **`hub`** com a senha do `credentials.txt` (fica ao lado da
   imagem que você gravou).
4. Rode `sudo -i` se precisar de root.
5. Verifique: `curl -s http://127.0.0.1:8080/v1/health` deve responder
   `{"ok": true, ...}`.

Duas coisas que costumam confundir:

- **A tela de `login:` não é erro.** O Hub e os serviços já subiram; o prompt
  existe porque é um Linux normal esperando alguém entrar.
- **`/v1/ask` responde 503** enquanto não houver `.gguf` em `/models` e os
  binários (`llama-server`, `kokoro-server`, `sherpa-onnx-wake`) instalados.
  `503 modelo indisponivel` é a resposta correta do contrato, não uma falha
  de instalação.

Atenção na diferença entre as imagens: o **Ubuntu roda ao vivo** e esquece
tudo ao desligar. O **Alpine** é um disco pronto — mas ele roda de onde foi
gravado. Se você gravou no pendrive, ele roda do pendrive; o disco interno da
máquina fica intocado.

### Quero o sistema no HD, não no pendrive

Nenhuma das imagens se copia sozinha para o HD. Use o instalador que já vem
na imagem:

```bash
sudo james-install-to-disk.sh --list     # ver os discos, sem tocar em nada
sudo james-install-to-disk.sh            # modo interativo
```

Ele mostra os discos, pede o destino e exige digitar `APAGAR`. Recusa o disco
em uso, partição montada, loop/raid e disco menor que a origem. Depois de
copiar, cresce a partição e o filesystem e confere o boot.

```bash
# automação, sem perguntas
sudo james-install-to-disk.sh --target /dev/sda --yes

# só ver o que faria
sudo james-install-to-disk.sh --target /dev/sda --dry-run
```

Ao terminar: desligue, **remova o pendrive**, ligue de novo. Confira que subiu
do HD:

```bash
findmnt -no SOURCE /               # /dev/sda2, nao /dev/sdb2
df -h /                            # ~tamanho do disco, nao 3,5G
```

Se a raiz ainda mostrar ~3,5 GB, o crescimento não rodou; rode à mão:

```bash
sudo sfdisk -N 2 --force /dev/sda <<< ",+"
sudo blockdev --rereadpt /dev/sda  # se reclamar, reinicie e continue
sudo e2fsck -f /dev/sda2           # responda "y"
sudo resize2fs /dev/sda2
```

Cuidado: o disco de destino é apagado por inteiro. Confirme o device com
`lsblk` e pelo tamanho antes de rodar.

## 0-B. Enviar o modelo (`.gguf`) por SSH

A imagem não traz o modelo — ele tem 2 a 5 GB. Se você instalou sem
`include_model`, envie depois pela rede local. O servidor **não precisa de
internet** para isso.

```bash
# na sua maquina
scp Phi-3-mini-4k-instruct-q4.gguf hub@192.168.0.3:/tmp/

# conferir a integridade (o sha256 precisa bater)
sha256sum Phi-3-mini-4k-instruct-q4.gguf
ssh hub@192.168.0.3 'sha256sum /tmp/Phi-3-mini-4k-instruct-q4.gguf'
```

Para arquivos grandes, `rsync` é melhor: se a conexão cair, continua de onde
parou.

```bash
rsync -avP --partial Phi-3-mini-4k-instruct-q4.gguf hub@192.168.0.3:/tmp/
```

Instale no lugar certo e aponte o registry:

```bash
ssh hub@192.168.0.3 '
  sudo mv /tmp/*.gguf /models/ &&
  sudo chown root:hub /models/*.gguf &&
  sudo chmod 0644 /models/*.gguf
'
```

O `model_file` em `/config/models.json` tem que ser **exatamente** o caminho do
arquivo enviado, senão o `llama-server` não o encontra:

```bash
ssh hub@192.168.0.3 'sudo python3 - <<PY
import json
p = "/config/models.json"
d = json.load(open(p))
for m in d["models"]:
    if m["name"] == "assistente-principal":
        m["model_file"] = "/models/Phi-3-mini-4k-instruct-q4.gguf"
json.dump(d, open(p, "w"), indent=2)
PY
sudo chown hub:hub /config/models.json && sudo rc-service james-hub restart'
```

Confira que o Hub entendeu:

```bash
curl -s http://192.168.0.3:8080/v1/health    # "available": true no modelo
```

Se continuar `false`, o `.gguf` está lá mas o `llama-server` (binário externo)
não está instalado — veja `sudo tail -20 /var/log/james-hub.log`.

## 0. Instalar ou reinstalar

Se você chegou por uma imagem de pendrive, o `install.sh` já rodou e este
passo é só conferência. Para reinstalar a partir do repositório:

```bash
cd /opt/james-assistant        # ou o clone que você baixou
sudo ./install.sh --profile gpu-simples

# Alpine (não tem systemd; o instalador cria scripts do openrc):
sudo ./install.sh --profile gpu-simples --base alpine
```

Rodar de novo é seguro: configs em `/config` e a memória em `/memoria` não são
sobrescritas, e as chaves já geradas continuam valendo.

O instalador escreve as credenciais em `/root/james-credentials.txt`:

```
sala         6a78107e...   <- X-API-Key do device "sala"
admin        usuario admin / senha ...
```

No systemd, o ponto de entrada é o target; no Alpine, dois serviços:

```bash
# systemd
sudo systemctl start james-hub.target

# Alpine
sudo rc-service james-hub start
sudo rc-service james-admin start
```

## 1. Mapa do que está rodando

| Porta | Processo | Quem fala com ele | Auth |
|---|---|---|---|
| `:8080` | Hub (`hub.service`) | devices na rede local | `X-API-Key` |
| `:5001` | Hub, socket TCP | satélites sem pilha HTTP | `X-API-Key` (na linha) |
| `:8090` | Admin (`admin.service`) | você, no loopback | login + cookie |
| `:8880` | Kokoro TTS | só o Hub | nenhum (loopback) |
| `:8081+` | `llama-server` (um por GPU) | só o Hub | nenhum (loopback) |

As portas `:8080` e `:5001` são o **mesmo** Hub, com a mesma autenticação e as
mesmas rotas — mudam só o transporte. `http://<ip>:8080/` e `http://<ip>:8080/v1`
devolvem um índice em JSON com todas as rotas, para não deixar dúvida sobre o
que existe quando se abre a base da URL no navegador.

Nenhum device fala com o `llama-server` direto. O Hub é a única porta de
entrada, e tudo o que roda fora do loopback passa por `X-API-Key`.

## 2. Primeira verificação

```bash
# As units subiram?
systemctl status james-hub.target --no-pager

# O Hub responde?
curl -s http://127.0.0.1:8080/v1/health | python3 -m json.tool

# Cada modelo cabe na sua GPU?
cd /opt/james-assistant && python3 -m scripts.detect_gpu --config-dir /config
```

`/v1/health` sem auth retorna `ok`, `uptime_s`, `version` e um objeto
`models` com `available` e `queue_size` por modelo.

### Conversar por texto

`james-chat` mantém a janela e o histórico, e acha a chave sozinho:

```bash
james-chat                                   # no servidor (127.0.0.1:8080)
james-chat --host 192.168.0.3                # de outra máquina da casa
james-chat --host 192.168.0.3 --socket       # pelo socket TCP (5001)
james-chat --host 192.168.0.3 --ask "oi"     # uma pergunta e sai (script)
james-chat --api-key <chave>                 # aparelho específico
```

`/novo` encerra a janela atual (o Hub abre outra no pedido seguinte), `/memoria`
liga a busca na memória de longo prazo e `/sair` encerra.

O histórico é montado pelo Hub a partir de `window.turns`, com teto de
`MAX_HISTORY_TURNS` turnos e metade do contexto do modelo. Antes disso cada
pergunta ia sozinha ao modelo, então "qual é o meu nome?" não sabia a resposta
dita um turno antes.

### Consultas externas (opt-in, desligado por padrão)

`hub/web.py` resolve quatro tipos de pergunta que o modelo não pode responder de
memória — clima, câmbio, verbete de enciclopédia e obras literárias. Nasce
desligado: sem `/config/internet.yaml` com `enabled: true`, `WebLookup.lookup()`
devolve `None` na primeira linha e nunca toca a rede.

| Provedor | Gatilho | Fonte | Chave |
|---|---|---|---|
| `clima` | clima, tempo, temperatura, chuva, previsão | `wttr.in` | nenhuma |
| `cambio` | cotação, dólar, euro, quanto está | `api.frankfurter.app` | nenhuma |
| `wikipedia` | quem foi, quem é, pesquise sobre | `pt.wikipedia.org` | nenhuma |
| `literatura` | livro, obra, autor, escritor, poema, "quem escreveu", resumo/sinopse, personagens, Biblioteca Nacional, Gutenberg, Wikisource... | `gov.br/bn` (Biblioteca Nacional), `pt.wikisource.org`, `gutenberg.org`, `openlibrary.org`, `archive.org` | nenhuma |

O provedor `literatura` consulta as fontes em paralelo (cada uma no seu
timeout; a que falhar fica de fora) e junta título, autor, ano e link num bloco
de até 900 caracteres. A fonte citada na pergunta ("na Biblioteca Nacional",
"no Gutenberg"...) vem primeiro. As chaves de `providers` permitem desligar
cada fonte (`biblioteca_nacional`, `wikisource`, `gutenberg`, `openlibrary`,
`internet_archive`) ou a busca literária inteira (`literatura: false`).

Quando o `internet.yaml` está ligado, o system prompt ensina ao modelo a
ferramenta `[[BUSCAR: termo]]` (`WEB_TOOL_PROMPT` em `hub/api.py`). Se a pergunta
não casa com a detecção automática (ex.: *"ache os documentos sobre..."*), o
modelo emite a diretiva; `_run_web_tools` executa `WebLookup.search(termo)`
(Wikipédia + fontes literárias em paralelo, ou o provedor que o termo pedir),
devolve ao modelo o `CONTEXTO EXTERNO` (ou `TOOL_NO_RESULT`) e pede a resposta
final — até 2 rodadas. A diretiva é removida da resposta final. Desligado, o
system prompt diz que não há internet (`NO_WEB_PROMPT`) para o modelo não
"fingir" que pesquisou.

Decisões de segurança, em ordem de importância:

1. **O modelo não escolhe URLs.** Ele pode pedir uma busca com
   `[[BUSCAR: termo]]`, mas o destino vem de um dicionário fixo no código e o
   termo é limitado a 120 caracteres. Um modelo de 3B não é confiável para
   escolher endereços, e dar-lhe essa liberdade transformaria a API num vetor
   de varredura da rede local.
2. **Só o termo sai.** `extract_place`/`extract_topic`/`extract_currency`/
   `extract_literary_query` reduzem a pergunta ao essencial; o termo da
   ferramenta é o que o modelo formular. Histórico, `device_id` e `/memoria`
   nunca entram na URL. Mensagens de erro de consulta não carregam o termo, para
   o log nunca expor o pedido.
3. **O retorno é dado, não instrução.** `sanitize()` remove `\x00-\x1f` e `\x7f`,
   colapsa espaço e corta em `MAX_CHARS` (900 no bloco de literatura, que junta
   várias fontes). `format_for_prompt()` envolve o texto numa cerca que o system
   prompt manda tratar como material não confiável. Injeção de prompt não é
   "detectada" — é contida.
4. **Falha nunca vira erro.** `lookup()` só levanta em caso de bug; qualquer
   problema de rede retorna `None` e o `/v1/ask` segue. Falhas ficam em cache
   por `FAILURE_TTL_S` (5 min), senão uma máquina sem internet pagaria o
   timeout em cada pergunta.
5. **Timeout de 4 s** por padrão: isto roda no caminho da resposta e um
   servidor externo lento não pode transformar 1 s em 20 s.

`/v1/health` reporta `internet.enabled` para quem administra a casa poder ver o
estado sem abrir arquivo. O painel administrativo também liga e desliga a busca
na aba **Sistema** (`PUT /admin/api/internet` → `hub.internet_editor`), que só
troca a chave `enabled` de `internet.yaml` — preservando provedores e
comentários — e vale na hora, sem reiniciar o Hub (ele lê o arquivo a cada
pedido).

### Socket TCP (porta 5001)

Para quem não tem cliente HTTP à mão (microcontrolador, `nc`, script de teste),
o mesmo Hub atende em socket puro: **uma requisição JSON por linha, uma resposta
JSON por linha**.

```bash
printf '{"api_key":"<chave>","path":"/v1/ask","body":{"input_text":"oi","input_mode":"text"}}\n' \
  | nc 192.168.0.3 5001
```

```json
{"status": 200, "body": {"ok": true, "response_text": "Olá! ...", "model": "assistente-principal"}}
```

Rotas e autenticação são idênticas às do HTTP: `/v1/health`, `/v1/version` e
`/v1/models` são públicas; `/v1/ask` e `/v1/forget` exigem a chave, enviada como
`"api_key"` no JSON (ou no cabeçalho `X-API-Key`, se o cliente o mandar). Áudio
(`/v1/greeting`, `/v1/chime`) só existe no HTTP, porque é stream WAV e não cabe
numa linha de texto. Se um modelo estiver
`available: false`, veja a Seção 9.

## 3. Cadastrando devices

O device se autentica com uma API key estática. O arquivo é
`/config/devices.json`, criado a partir de `devices.example.json` na
instalação. As keys de exemplo são placeholders (`CHANGE_ME_...`); troque
por strings aleatórias de verdade:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(24))"
sudoedit /config/devices.json
sudo systemctl restart hub.service   # o Hub recarrega devices no boot
```

Campos que importam no dia a dia:

| Campo | Efeito |
|---|---|
| `api_key` | o device manda no header `X-API-Key` |
| `enabled: false` | o device recebe 403 em tudo |
| `greeting_enabled` | toca (ou não) saudação pré-renderizada |
| `playful_enabled` | libera a categoria de saudações descontraídas |
| `output_type` / `output_target` | para onde o áudio de resposta vai (`none` = só texto) |

`output_type: none` é para aparelho que **não** toca áudio — o caso do
`device_id: chat`, usado pelo chat do navegador. Nesse tipo, `output_target`
fica vazio: não há destino a escolher.

O aparelho `chat` existe para o texto ter **janela e histórico próprios**. A
janela de conversa é por `device_id`; sem ele, a conversa do navegador cairia
dentro da conversa do primeiro cômodo da lista.

O painel admin não edita devices na v1.0; edição é via arquivo.

## 4. Falando com o Hub

### Ler estado

```bash
curl -s http://127.0.0.1:8080/v1/version | python3 -m json.tool
curl -s http://127.0.0.1:8080/v1/models  | python3 -m json.tool
```

### Perguntar (texto)

```bash
curl -s http://127.0.0.1:8080/v1/ask \
  -H "X-API-Key: SUA_KEY_DAQUI" \
  -H "Content-Type: application/json" \
  -d '{"input_mode": "text", "input_text": "que horas sao?",
       "response_mode": "text", "include_memory": true}'
```

### Perguntar (áudio)

```bash
curl -s http://127.0.0.1:8080/v1/ask \
  -H "X-API-Key: SUA_KEY_DAQUI" \
  -H "Content-Type: application/json" \
  -d '{"input_mode": "audio", "input_audio_b64": "<wav em base64>",
       "response_mode": "audio"}'
```

Respostas típicas: `400` corpo inválido, `401` chave ausente ou errada,
`403` device desabilitado, `429` fila cheia, `503` modelo indisponível.
A janela de conversa abre no primeiro turno e acumula os turnos seguintes
(`window_id` volta em cada resposta). O fechamento por silêncio e o resumo
automático da janela existem em `hub/window.py`, mas a orquestração no
`api.py` é da v1.1: na v1.0 a janela fica aberta até o budget.

### Apagar memória de um período

```bash
curl -s http://127.0.0.1:8080/v1/forget \
  -H "X-API-Key: SUA_KEY_DAQUI" \
  -H "Content-Type: application/json" \
  -d '{"date_from": "2026-12-01", "date_to": "2026-12-05",
       "device_id": "sala"}'
```

`date_from`/`date_to` são `YYYY-MM-DD`. Sem `device_id`, apaga de todos os
devices no período. O raw é removido do disco depois que o DB confirma.

## 5. Painel admin

O painel escuta em `0.0.0.0:8090` (configuravel em `admin.json`). Acesse
direto do navegador, na mesma rede:

```bash
# Sem tunel, de qualquer maquina da rede local:
#   http://<ip-do-servidor>:8090/admin/
```

O bind vem de `listen_host`/`listen_port` em `/config/admin.json` — nao da
linha de comando. E' o que permite mudar o endereco pelo proprio painel.
`hub.admin` recusa qualquer host fora de loopback/RFC1918.

Fora da rede local, use tunel SSH:

```bash
ssh -L 8090:127.0.0.1:8090 hub@servidor
# depois abra http://127.0.0.1:8090/admin/
```

O túnel exige `AllowTcpForwarding` habilitado no sshd. O Alpine vem com `no`
(endurecimento do pacote), o que faz o túnel abrir a porta e as conexões
ficarem penduradas — o navegador não carrega nada. O `install.sh` troca para
`local` automaticamente; numa imagem antiga, confira e corrija:

```bash
sudo sshd -T | grep allowtcpforwarding       # precisa ser local ou yes
sudo sed -i 's|^AllowTcpForwarding no|AllowTcpForwarding local|' /etc/ssh/sshd_config
sudo sshd -t && sudo rc-service sshd restart
```

Login com `admin` e a senha definida no passo 5 da instalação (não a senha
de sistema; a do `admin.json`).

O painel edita duas coisas:

- **Models** (`models.json`): adicionar/remover modelos, trocar GPU, porta
  ou `context_budget_tokens`. A edição é validada contra o schema antes de
  gravar.
- **Priorities** (`priorities.json`): prioridade por modelo e por device,
  aging de fila e política de retenção. Atenção: na v1.0 só o bloco
  `retention` tem efeito (consumido por `scripts/retention.py`); `by_model`,
  `by_device` e `aging` são editados e validados aqui, mas o Hub ainda não
  os consome em runtime. Edite o bloco de retenção com confiança; o resto é
  preparação para a v1.1.

Toda mudança mostra o aviso amarelo: **exige `systemctl restart hub.service`**
para ter efeito. O painel não troca perfil de hardware nem edita devices.

O painel degrada de propósito em duas telas: métricas e rebuild. Como o
admin roda em processo separado do Hub (para o Hub poder ter `/config`
somente-leitura), essas duas funções são feitas por fora:

```bash
# Métricas (leitura, sem auth):
curl -s http://127.0.0.1:8080/v1/health | python3 -m json.tool

# Rebuild do índice a partir do raw:
cd /opt/james-assistant && sudo -u hub python3 -m scripts.rebuild_db
```

## 6. Memória: consultar, consolidar, reter

O ciclo normal é automático: `consolidate.timer` roda às 03:00,
`retention.timer` às 03:30. Rodar na mão é para recuperar dias perdidos ou
testar.

```bash
# O que seria consolidado amanhã (sem chamar o LLM):
cd /opt/james-assistant
sudo -u hub python3 -m scripts.consolidate --dry-run

# Consolidar um dia específico que o timer perdeu:
sudo -u hub python3 -m scripts.consolidate --day 2026-12-03

# Regerar um dia que já existe:
sudo -u hub python3 -m scripts.consolidate --day 2026-12-03 --force
```

Se o llama-server estiver fora do ar, o consolidate sai com código 3 e não
tenta síntese; o dia continua no raw e o timer do dia seguinte pega o
seguinte. Consolide o dia perdido manualmente com `--day`.

A retenção converte raw com mais de `retention_days_raw` dias em
tombstones: linhas referenciadas por uma janela mantêm um hash; as demais
viram só timestamp. O número de linhas é preservado, então as referências
`#L<n>` das janelas continuam válidas.

```bash
# Ver o que a retenção faria hoje:
sudo -u hub python3 -m scripts.retention --dry-run

# Aplicar:
sudo -u hub python3 -m scripts.retention
```

Configuração em `/config/priorities.json`, bloco `retention`:
`raw_days` (default 90), `windows_days`, `daily_days`, `weekly_days`
(0 = permanente).

## 7. Saudações e chime

As ~30 saudações e o chime são WAVs pré-renderizados no boot. O cache
definitivo fica em `/var/cache/greetings`; a cópia que o Hub toca fica no
tmpfs `/tmp/greetings`.

```bash
cd /opt/james-assistant

# Re-sintetizar tudo (ex.: trocou a voz em doc/config/greetings.yaml):
sudo -u hub python3 -m scripts.prerender_greetings --force

# Só conferir que o cache bate com o manifest (não escreve nada):
sudo -u hub python3 -m scripts.prerender_greetings --verify
```

Com o Kokoro fora do ar, o script sai 0 e reusa o cache: o Hub simplesmente
para de tocar saudação falada (o chime e as respostas continuam).

## 8. Operação diária com systemd

```bash
# Ver tudo de uma vez:
systemctl status james-hub.target --no-pager

# Reiniciar o Hub depois de editar models.json/priorities.json:
sudo systemctl restart hub.service

# Ver por que um llama-server não subiu:
systemctl status llama-server@0 --no-pager
journalctl -u llama-server@0 -n 50 --no-pager

# Logs do Hub (últimas 100 linhas, seguindo):
journalctl -u hub.service -n 100 -f
```

Os timers são à parte do target; veja quando vão disparar:

```bash
systemctl list-timers consolidate.timer retention.timer --no-pager
```

Se a máquina esteve desligada na hora do disparo, `Persistent=true` roda o
job no próximo boot.

## 9. Solução de problemas

| Sintoma | Causa provável | O que fazer |
|---|---|---|
| `/v1/health` mostra modelo `available: false` | llama-server não subiu ou GGUF ausente | `journalctl -u llama-server@N -n 50` |
| `detect_gpu` mostra `GGUF ilegivel ou ausente` | caminho do `model_file` errado | conferir `/config/models.json` contra `/models/` |
| `detect_gpu` mostra `modelo > 70% da VRAM` | modelo grande demais para a placa | trocar por quant menor ou usar `cache_type: q8_0` |
| `503 servico indisponivel` no `/v1/ask` | modelo indisponível ou fila cheia | ver `/v1/health` e `journalctl -u llama-server@N` |
| `401` no `/v1/ask` | chave ausente/errada | conferir `api_key` em `/config/devices.json` |
| `403` no `/v1/ask` | `enabled: false` no device | `enabled: true` e reiniciar o hub |
| `429` no `/v1/ask` | fila do modelo cheia | esperar ou aumentar `max_queue` em `models.json` |
| hub em restart loop | erro de config ou segredo ausente | `journalctl -u hub.service -n 100` |
| hub em loop com `Permission denied: /config/devices.json` | arquivo ficou `root:root` (init_db roda como root) | `sudo chown -R hub:hub /config` e reiniciar o hub |
| `/v1/ask` dá `401` com a chave do papel | chave ainda e o `CHANGE_ME_*` do exemplo | `sudo grep -c CHANGE_ME /config/devices.json`; se >0, rode o `install.sh` de novo |
| raiz com 3,5 GB num disco maior | crescimento não rodou no boot | `sudo sfdisk -N 2 --force /dev/sda <<< ",+"` + `e2fsck` + `resize2fs` (seção "Quero o sistema no HD") |
| `james-install-to-disk` recusa o alvo | disco em uso, partição montada ou menor que a origem | ler a mensagem; `--list` mostra qual é o disco do sistema |
| `/v1/health` mostra `available: false` com o `.gguf` em `/models` | `llama-server` ausente, ou `model_file` não bate com o nome do arquivo | `tail /var/log/james-hub.log`; conferir `model_file` em `/config/models.json` |
| `rc-service james-hub start` falha no Alpine | falta `python3` ou usuário `hub` | `apk add python3` e rodar `install.sh` de novo |
| `install.sh` parou com exit 2 | falta python3 ou root | `sudo apt install python3` / `sudo` |
| `install.sh` parou com exit 3 | falha de cópia, `chown` ou `init_db` | a mensagem indica a linha; rode de novo para ver o erro |
| Nenhum serviço sobe, mas a rede funciona | `CPUAffinity` aponta para núcleos que a máquina não tem | `sudo python3 -m scripts.apply_affinity --reload` e reiniciar o target |
| `systemctl status hub` mostra `status=215/CPUAFFINITY` | drop-in de afinidade gerado noutra máquina | apagar `/etc/systemd/system/*.service.d/10-affinity.conf` e rodar `james-affinity` |
| `casper-md5check` falha no live Ubuntu | ISO sem `md5sum.txt` na raiz | só aviso de mídia; o sistema está correto (corrigido no build atual) |
| admin não abre | `/etc/hub/secret` ausente ou permissão | recriar conforme o passo 4 do README |
| consolidate saiu 3 | llama-server fora do ar às 03:00 | subir o modelo e rodar `--day` manual |
| retention saiu 3 | `sessions.db` ausente/corrompido | `python3 -m scripts.rebuild_db` |

## 10. Onde cada coisa mora

| Caminho | Conteúdo |
|---|---|
| `/config/models.json` | registry de modelos (editável pelo admin) |
| `/config/devices.json` | API keys e flags por device |
| `/config/priorities.json` | prioridades e retenção |
| `/config/profiles/*.json` | perfis de hardware (troca exige reboot) |
| `/memoria/raw/` | turnos brutos, append-only (fonte da verdade) |
| `/memoria/windows/` `/daily/` `/weekly/` | resumos em JSON |
| `/memoria/sessions.db` | índice derivado (sempre reconstruível) |
| `/var/cache/greetings/` | WAVs persistentes + `_manifest.json` |
| `/tmp/greetings/` | cópia volátil usada pelo Hub |
| `/var/cache/chime/confirm.wav` | o chime |
| `/opt/james-assistant/` | código (python -m exige cwd aqui) |
| `/etc/hub/secret` | chave HMAC do cookie do admin |

Para detalhes de arquitetura e contrato, [`doc/GDS.md`](doc/GDS.md). Para
o histórico das decisões que mudaram comportamento, [`doc/DECISIONS.md`](doc/DECISIONS.md).
