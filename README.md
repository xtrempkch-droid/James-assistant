# James-assistant

Servidor de assistente residencial **100% offline**, híbrido CPU/GPU, com uma
única porta de entrada (o Hub). Sem cloud, sem telemetria, sem chamada de rede
externa em runtime.

## Comece por aqui

Duas imagens, dois tutoriais. **Escolha o seu e siga o passo a passo** — os
comandos diferem entre elas (systemd × openrc, e a voz só existe numa).

| Imagem | Base | Voz | Tutorial |
|---|---|---|---|
| **Ubuntu 24.04** | glibc | **sim** | [tutorial-ubuntu.md](tutorial-ubuntu.md) |
| **Alpine 3.20** | musl | não | [tutorial-alpine.md](tutorial-alpine.md) |

Cada tutorial cobre, do zero: gravar o pendrive, abrir em máquina virtual,
primeiro boot, login, colocar o modelo `.gguf`, conversar por texto, painel web,
serviços, componentes e solução de problemas.

A palavra-gatilho tem um tutorial próprio, porque é a parte que mais confunde —
ela funciona sem erro aparente mesmo quando não ouve nada:
[tutorial-palavra-gatilho.md](tutorial-palavra-gatilho.md).

> **Quer que ele fale?** Use Ubuntu. O motor da voz (`onnxruntime`) só é
> publicado compilado para glibc; não há como carregá-lo em Alpine/musl. No
> Alpine o assistente conversa por texto, painel e API — mas não fala.

O texto das releases está em [`RELEASE.md`](RELEASE.md): o workflow usa o mesmo
arquivo (`body_path`), então publicar pela tag ou à mão nunca diverge.

## Status

**v1.0.0** - arquitetura e implementação completas. Falta prover as dependências
externas (`llama-server`, `kokoro-server`, `sherpa-onnx-wake`) e os modelos GGUF
para o sistema rodar de ponta a ponta.

- 24 módulos em `hub/`, 9 scripts, 12 units (8 services, 2 targets, 2 timers)
  e 5 perfis. Sem `pip` nem `venv`: Python stdlib puro.
- Hardware validado: **1 GPU** (AMD Radeon RX 580, 8 GiB) + CPU. Multi-GPU está
  implementado e testado em laboratório, não em produção.

## O que ele faz

**Ouve, pensa e responde.** Um único endpoint (`:8080`) autenticado por
`X-API-Key` por device. O Hub recebe áudio ou texto, roteia para o
`llama-server` da GPU correta, controla a janela de conversa e devolve áudio
sintetizado. Nenhum device fala com o `llama-server` diretamente.

**Memória de duas frentes.** O raw (`/memoria/raw/*.jsonl`, append-only) é a
fonte da verdade; `sessions.db` é um índice derivado, sempre reconstruível. Um
job diário consolida o dia em resumo + fatos estruturados, e a retenção
converte raw vencido em tombstones preservando as referências por número de
linha.

**Painel web com dois níveis de acesso.** `:8090` é onde se ajusta o sistema
sem terminal. A conta `admin` (a da instalação) mexe em tudo; a conta `morador`
cuida só dos aparelhos e das saudações. A separação é feita no servidor, não em
CSS: as rotas de administração respondem `403` para o morador. A aba *Voz e
componentes* instala o Kokoro com um clique, a partir de um pacote local (nada é
baixado — o sistema continua 100% offline).

**Conversa por texto no navegador, com prioridade baixa.** `/admin/chat`, no
mesmo login do painel, em coluna única: abrir, perguntar, ler. A chave de API
**não vai para o navegador** — quem fala com o Hub é o servidor do painel, com a
chave lida de `/config/devices.json`.

**Texto tem janela própria.** O chat usa o aparelho `device_id: chat`
(`output_type: none`, sem áudio), então a conversa do navegador não se mistura
com a conversa falada de nenhum cômodo — cada um tem sua janela e seu
histórico em `/memoria/raw`.

**Texto nunca passa na frente da voz.** O chat pede prioridade `low`, e o Hub
recusa o pedido enquanto houver uma pergunta falada em andamento (a página diz
quanto esperar) e limita a resposta a 256 tokens, para a geração terminar antes.
É a mesma política de um "plano gratuito": se alguém está conversando com o
assistente na sala, o texto espera. A prioridade **só desce** por pedido —
nenhum aparelho pode se promover furando a fila dos outros.

**Conversa por texto, com memória.** `james-chat` mantém a janela: o Hub
devolve os turnos anteriores ao modelo, então "qual é o meu nome?" sabe a
resposta dita dois turnos antes. O mesmo Hub atende em HTTP (`:8080`) e em
socket TCP (`:5001`, uma linha JSON por vez) para satélites sem pilha HTTP —
mesma autenticação, mesmas rotas.

**Offline por padrão, com uma porta opcional.** Nenhuma conexão sai da máquina
a menos que você crie `/config/internet.yaml` com `enabled: true`. Ligado, o
modelo passa a responder clima, cotação, verbetes e **obras literárias** com
dado real de serviços públicos sem cadastro (`wttr.in`, `api.frankfurter.app`,
`pt.wikipedia.org` e, para livros e autores, Biblioteca Nacional em `gov.br/bn`,
`pt.wikisource.org`, `gutenberg.org`, `openlibrary.org` e `archive.org`) — e só
o termo da consulta sai, nunca histórico ou `device_id`. Desligado, o
comportamento é idêntico ao de uma instalação sem esse arquivo. `/v1/health`
mostra o estado em `internet.enabled`.

**Isolamento por GPU.** O sistema carrega um modelo por GPU, isolado por
`CUDA_VISIBLE_DEVICES`/`HIP_VISIBLE_DEVICES`. Não há offload silencioso: se o
`.gguf` ocupa mais de 70% da VRAM, o processo recusa iniciar em vez de degradar
performance. O cálculo do context budget é feito no boot via `hub/budget.py`,
lendo o header GGUF e a VRAM efetiva.

## Perfis de hardware

O nome do arquivo em `profiles/` é o identificador usado por `--profile`.

| Perfil | GPU | RAM | Uso |
|---|---|---|---|
| `cpu-only` | - | 8 GB | LLM e TTS na CPU. Referência para hardware sem GPU. |
| `gpu-simples` | 1x ≥ 4 GB | 8 GB | LLM na GPU, TTS na CPU. Recusa subir sem GPU. |
| `multi-gpu` | 2-3x ≥ 4 GB | 16 GB | Um modelo por GPU, ou o mesmo modelo replicado. |
| `gpu-fallback` | 1x ≥ 4 GB | 16 GB | LLM na GPU com fallback em CPU dedicada. Experimental. |
| `experimental-offload` | 1x ≥ 4 GB | 16 GB | LLM grande com offload parcial. Só laboratório. |

O perfil também declara a partição de núcleos (`system`/`hub`/`tts`/`llm_cpu`).
Se ele pedir mais núcleos do que a máquina tem, o Hub recusa iniciar.

## Pré-requisitos externos

O instalador (fora deste repositório) precisa providenciar:

| Item | Caminho esperado | Observação |
|---|---|---|
| `llama-server` | `/usr/local/bin/llama-server` | Compilado com backend ROCm ou CUDA. |
| `kokoro-server` | `/usr/local/bin/kokoro-server` | TTS Kokoro-82M, roda na CPU, porta 8880. |
| `sherpa-onnx-wake` | `/usr/local/bin/sherpa-onnx-wake` | Detecção de wake word, CPU. |
| Modelos GGUF | `/models/*.gguf` | Um por modelo declarado em `models.json`. |
| Schemas | `/usr/share/james-assistant/schemas` | `sessions.sql` + `*.schema.json`. |

Os binários podem ser instalados depois, pelo painel (**Voz e componentes**) ou
por `sudo james-install-component --component llama`. O repositório já traz dois
deles prontos, para funcionar **sem internet nenhuma**:

| Pasta | O que traz | Tamanho |
|---|---|---|
| `packages/llama/` | `llama-server` estático (musl), roda em glibc **e** musl | 19 MB |
| `packages/wakeword/` | sherpa-onnx + onnxruntime musl + modelo | 40 MB |
| `packages/audio/` | `arecord`, `aplay`, `amixer`, `libasound`, config do ALSA | 1,5 MB |

Os modelos da voz (Kokoro, 354 MB) não cabem no repositório: o painel baixa ou
recebe pelo navegador. Detalhes e procedência em
[`packages/README.md`](packages/README.md). A instalação da voz está no
[tutorial-ubuntu.md](tutorial-ubuntu.md#9-a-voz-kokoro--só-funciona-aqui) —
é a única imagem onde ela roda.

`rocm-smi` (AMD) ou `nvidia-smi` (NVIDIA) fazem a detecção de GPU. `blkid` é
obrigatório para `init_db.py --mount`: sem ele, um device vazio e um device com
dados são indistinguíveis, e o script se recusa a arriscar.

## Instalação

### Instalação automática

`install.sh` executa os passos abaixo de uma vez. É idempotente (rodar de novo
não sobrescreve config nem apaga memória) e não acessa a rede.

```bash
# Debian/Ubuntu
sudo ./install.sh --profile gpu-simples

# Alpine (systemd não existe: cria scripts do openrc)
sudo ./install.sh --profile gpu-simples --base alpine
```

O que ele deixa pronto:

- repositório em `/opt/james-assistant` e schemas em
  `/usr/share/james-assistant/schemas`
- `/config` com perfis e configs de exemplo (sem sobrescrever o que existe)
- `/memoria` com `sessions.db` inicializado por `scripts/init_db.py`
- `/etc/hub/secret` (HMAC do cookie do admin) e `/config/admin.json` com senha
  aleatória
- `api_key` marcados como `CHANGE_ME_*` trocados por chaves aleatórias
- serviços habilitados: `james-hub.target` + timers no systemd; `james-hub` e
  `james-admin` no openrc

As senhas e chaves geradas ficam em `/root/james-credentials.txt` (modo 0600).
Use `--skip-services` para instalar os arquivos sem habilitar nada.

### Painel administrativo na rede local

O `install.sh` configura o painel em `0.0.0.0:8090` para o morador ajustar o
sistema **sem terminal** — do PC, celular ou tablet, na mesma rede:

```
http://<ip-da-maquina>:8090/admin/
```

O que protege o painel: login com senha (PBKDF2 600k), cookie de sessão
assinado (`HttpOnly`, `SameSite=Strict`), **token CSRF em toda escrita** e
rate limit de login por IP. Não há TLS nesta versão: dentro de casa o tráfego
não sai da rede. Para acesso de fora, use túnel SSH — não abra a porta no
roteador.

`hub.admin` recusa qualquer `listen_host` que não seja loopback ou RFC1918, e
o `install.sh` corrige o `AllowTcpForwarding no` que o Alpine traz por padrão
(sem isso o túnel SSH não funciona e o painel fica inalcançável).

O bind vem de `/config/admin.json`, não da linha de comando — é o que permite
mudar o endereço pelo próprio painel, sem editar unit.

### Afinidade de CPU no hardware real

`CPUAffinity` não fica nos arquivos das units. O valor depende do perfil **e**
do número de CPUs da máquina, e uma unidade com `CPUAffinity=2 3` num alvo de 2
núcleos faz o systemd recusar o start:

```
hub.service: Failed to set up CPU affinity: Invalid argument
hub.service: Main process exited, code=exited, status=215/CPUAFFINITY
```

Nesse estado o sistema inicia, a rede sobe e **nenhum** serviço do
James-assistant fica de pé. Por isso `james-affinity.service` roda no `sysinit`
e escreve os drop-ins em `/etc/systemd/system/*.service.d/10-affinity.conf` com
os núcleos que existem na máquina — redistribuindo por módulo quando o perfil
pede núcleos que não existem (com 2 CPUs, `hub_cores = [2, 3]` vira `[0, 1]`).

```bash
# Ver os núcleos que seriam usados, sem escrever nada
python3 -m scripts.apply_affinity --dry-run

# Recalcular depois de trocar o perfil
sudo python3 -m scripts.apply_affinity --reload
sudo systemctl restart james-hub.target
```

### Instalação manual (referência)

São os passos que `install.sh` executa, na ordem.

```bash
# 1. Dependências de sistema (Debian/Ubuntu; ajuste para outra distro)
sudo apt install python3 util-linux sqlite3 cryptsetup

# 2. Copiar o repositório, os schemas e os perfis.
#    O default de --profiles-dir é /config/profiles (hub/main.py e init_db.py).
sudo install -d /opt/james-assistant /usr/share/james-assistant/schemas \
  /config/profiles
sudo cp -a . /opt/james-assistant/
sudo cp doc/schemas/* /usr/share/james-assistant/schemas/
sudo cp profiles/*.json /config/profiles/
# Os *.example.* ficam no repo; init_db copia deles para os nomes reais.
sudo cp config/*.example.json config/wake_word.example.yaml /config/

# 3. Usuário sem privilégio e diretório de trabalho.
#    `python3 -m <pacote>` exige o cwd na raiz do repositorio.
sudo useradd --system --home /var/lib/hub --shell /usr/sbin/nologin hub
sudo install -d -o hub -g hub /var/lib/hub
cd /opt/james-assistant

# 4. Segredo HMAC do cookie de sessão do admin
sudo install -d -m 0700 /etc/hub
sudo python3 -c "import secrets; print(secrets.token_bytes(64).hex())" \
  | sudo tee /etc/hub/secret >/dev/null
sudo chmod 0400 /etc/hub/secret

# 5. Senha do admin: gera o hash e escreve /config/admin.json
HASH=$(python3 -c "
import hashlib, secrets
salt = secrets.token_bytes(16)
d = hashlib.pbkdf2_hmac('sha256', b'TROQUE_ESTA_SENHA', salt, 600000)
print(f'pbkdf2_sha256\$600000\${salt.hex()}\${d.hex()}')")
# listen_host 0.0.0.0 deixa o painel abrir do PC/celular da casa.
# hub.admin recusa qualquer endereco fora de loopback/RFC1918.
sudo tee /config/admin.json >/dev/null <<EOF
{"username": "admin", "password_hash": "$HASH",
 "listen_host": "0.0.0.0", "listen_port": 8090}
EOF

# 6. Criar /memoria, sessions.db e copiar os configs de exemplo.
#    Roda como root por causa do mount; o dono é corrigido no passo seguinte.
sudo python3 -m scripts.init_db --profile gpu-simples --mount

# 7. init_db cria a arvore e o DB como root; as units rodam como hub:hub
sudo chown -R hub:hub /memoria /config
# ReadWritePaths de uma unit precisa existir, senao o namespace falha no start.
sudo install -d -o hub -g hub /var/cache/greetings /var/cache/chime \
  /var/cache/kokoro /var/cache/llama /var/cache/wake-word /run/llama

# 8. Validar perfil, registry e budget (precisa do models.json do passo 6)
sudo python3 -m hub.main --check-only --profile gpu-simples
python3 -m scripts.detect_gpu --config-dir /config

# 9. Instalar as units e subir tudo (modelos, TTS, saudações, API, admin)
sudo cp systemd/*.service systemd/*.target systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now james-hub.target

# 10. Timers não são puxados pelo target: habilite-os à parte
sudo systemctl enable --now consolidate.timer retention.timer
```

O passo 6 copia `config/*.example.json` para `config/*.json` sem sobrescrever.
Revise `models.json`, `devices.json` (API keys) e `admin.json` antes do passo 9.
Se a memória já estiver montada, omita `--mount`; use `--dry-run` para só ver.

### Imagens prontas (GitHub Actions)

`.github/workflows/build-image.yml` gera imagens de pendrive para **Alpine 3.20**
e **Ubuntu 24.04**, já com o James-assistant instalado por `install.sh`.
Dispare em Actions > build-image > Run workflow, escolhendo a base.

Duas bases, não três: a Debian foi removida. Ela exigia o `live-build` do
Debian (o do runner Ubuntu não gera ISO Debian) e produzia uma ISO com
instalador `d-i` — um terceiro conjunto de comandos e de comportamento para
manter, sem ganho sobre as outras duas.

#### O que acontece ao dar boot em cada uma

As duas **não são iguais**, e a diferença importa para quem não é técnico.

Antes da tabela, o ponto que mais confunde: **nenhuma imagem copia a si mesma
para o HD**. Um `.img` gravado num pendrive é um sistema completo que roda *do
pendrive* — não é um instalador. Se você gravar no pendrive e der boot, o
sistema funciona, mas nada vai para o disco interno da máquina.

| Imagem | Ao ligar | Onde o sistema roda | Grava no HD interno? |
|---|---|---|---|
| `james-assistant-ubuntu-*.img` (~847 MB) | inicia sozinha, sem menu | de onde a imagem foi gravada (ao vivo) | não |
| `james-assistant-alpine-*.img` (~600 MB) | inicia sozinha, sem menu | de onde a imagem foi gravada | **não** — só se você gravar a imagem no HD |

Nenhuma pergunta nada no caminho padrão e nenhuma pede senha de instalação.

#### Colocar o sistema no HD: `james-install-to-disk`

Tanto a imagem Ubuntu quanto a Alpine trazem o `james-install-to-disk`. Dá boot
pelo pendrive, entra como `hub` e roda:

```bash
sudo james-install-to-disk
```

O script mostra os discos da máquina, pede o destino e exige que você digite
`APAGAR` para continuar. Ele se recusa a escrever no disco que está rodando, em
partição montada, em loop/raid/rom e em disco menor que a origem.

Depois de copiar, ele **cresce a partição e o filesystem** para ocupar o disco
todo, e verifica se o que foi escrito realmente inicia (MBR, kernel, ESP).

```bash
# ver os discos antes, sem tocar em nada
sudo james-install-to-disk --list

# alvo explicito, sem perguntas (automação)
sudo james-install-to-disk --target /dev/sda --yes

# ver o que faria, sem escrever
sudo james-install-to-disk --target /dev/sda --dry-run
```

Saída resumida de uma execução real (pendrive de 4 GB → disco de 64 GB):

```
copia concluida
e2fsck em /dev/sdb2 (a copia foi feita com o sistema em uso)
crescendo a particao 2 (+60.1 GB)
resize2fs em /dev/sdb2 -> 15597312 blocks
MBR ok (assinatura 55aa)
conteudo da raiz ok (kernel, extlinux, james-hub)
```

Ao terminar: **desligue, remova o pendrive, ligue de novo**. O pendrive não é
alterado e serve de reserva. Se quiser que o script reinicie sozinho, use
`--reboot` (ele avisa antes de remover o pendrive).

O script está em `/usr/local/bin/james-install-to-disk` (e também como
`.sh`), e em `scripts/install-to-disk.sh` no repositório.

Nas imagens **Ubuntu** ele faz instalação de verdade: cria a tabela GPT (BIOS
boot + ESP + raiz ext4), grava o `BOOTX64.EFI` no ESP, copia o sistema do
overlay live para a raiz e instala o GRUB no MBR para boot por BIOS. Boota por
**UEFI e por BIOS**, sem precisar mexer no firmware.

<details>
<summary>Fazer o mesmo à mão (sem o script)</summary>

```bash
lsblk                                            # pendrive = sdb, HD = sda
sudo dd if=/dev/sdb of=/dev/sda bs=8M            # ~7 min
sync
sudo sfdisk -N 2 --force /dev/sda <<< ",+"       # particao 2 ate' o fim
sudo blockdev --rereadpt /dev/sda                # ou reinicie
sudo e2fsck -f /dev/sda2                         # responda sim
sudo resize2fs /dev/sda2
```

Num disco maior, `sfdisk` + `e2fsck` + `resize2fs` são necessários; os três
existem na imagem Alpine. Se a cópia foi feita com o sistema em uso, o
`e2fsck` corrige contadores — isso é esperado.

</details>

#### Gravar o pendrive

```bash
# Descubra o device do pendrive (NAO erre: dd apaga o disco inteiro)
lsblk

# Grave (exemplo com /dev/sdX — troque pelo seu)
sudo dd if=james-assistant-alpine-gpu-simples.img of=/dev/sdX bs=8M \
  status=progress oflag=sync
sync
```

#### Primeiro boot, do começo

1. Grave a imagem no pendrive (comando acima).
2. Ligue a máquina com o pendrive e escolha boot por USB na BIOS/UEFI.
3. **Não toque em nada.** O sistema entra sozinho nas duas imagens.
4. Aguarde. Aparece `login:` no console — isso é normal, o sistema já está
   rodando por trás.
5. Entre com o usuário `hub` e a senha do arquivo `credentials.txt`, que é
   gerado **ao lado da imagem** no mesmo diretório do artefato.
6. Confira que o Hub subiu:

   ```bash
   curl -s http://127.0.0.1:8080/v1/health
   # {"ok": true, "version": "1.0.0", ...}
   ```

Se esquecer a senha: entre pelo console como `hub` com a senha antiga, rode
`sudo passwd hub`, ou (se não houver acesso) regrave o pendrive — a imagem
original continua intacta no seu computador.

O que **não** funciona sem configuração adicional: as respostas do assistente
(`POST /v1/ask` devolve `503 modelo indisponivel`). O sistema sobe completo,
mas os binários externos e os `.gguf` não estão na imagem por padrão. Para
embutir o modelo, use `include_model` ao disparar o workflow.

#### Enviar o modelo `.gguf` por SSH

Se você instalou sem o modelo embutido (o caso normal — o `.gguf` tem 2 a 5 GB
e não caberia confortavelmente no pendrive), envie depois pela rede. O
servidor não precisa de internet para isso: a transferência é entre a sua
máquina e ele.

```bash
# Na sua maquina: descubra o IP do servidor (no console dele: ip addr)
scp Phi-3-mini-4k-instruct-q4.gguf hub@192.168.0.3:/tmp/

# Confira a integridade (o sha256 tem que bater com o da sua maquina)
sha256sum Phi-3-mini-4k-instruct-q4.gguf
ssh hub@192.168.0.3 'sha256sum /tmp/Phi-3-mini-4k-instruct-q4.gguf'

# No servidor: mover para /models e ajustar dono
ssh hub@192.168.0.3 '
  sudo mv /tmp/*.gguf /models/ &&
  sudo chown root:hub /models/*.gguf &&
  sudo chmod 0644 /models/*.gguf &&
  ls -lh /models/
'
```

O `/models` é lido pelo Hub mas não é gravável por ele (as units montam
`ReadOnlyPaths=/models`); por isso os arquivos ficam `root:hub`.

Depois aponte o registry para o arquivo enviado. O nome tem que ser **exato**,
porque o `llama-server` procura o caminho declarado:

```bash
ssh hub@192.168.0.3 'sudo -n python3 - <<PY
import json
p = "/config/models.json"
d = json.load(open(p))
for m in d["models"]:
    if m["name"] == "assistente-principal":
        m["model_file"] = "/models/Phi-3-mini-4k-instruct-q4.gguf"
json.dump(d, open(p, "w"), indent=2)
PY
sudo chown hub:hub /config/models.json
sudo rc-service james-hub restart     # ou: sudo systemctl restart hub.service
'
```

Três conferências que valem a pena:

```bash
# 1. O header GGUF e' legivel (n_layer, n_head_kv, n_ctx_train)
ssh hub@192.168.0.3 'cd /opt/james-assistant && sudo python3 -c "
from hub.budget import read_gguf_header
print(read_gguf_header("/models/Phi-3-mini-4k-instruct-q4.gguf"))"'

# 2. O Hub carregou o registry sem erro
ssh hub@192.168.0.3 'sudo tail -5 /var/log/james-hub.log'

# 3. A Regra de Ouro de VRAM: o modelo nao pode passar de 70% da placa
ssh hub@192.168.0.3 'cd /opt/james-assistant && sudo python3 -m scripts.detect_gpu --config-dir /config'
```

Se o `detect_gpu` disser `modelo > 70% da VRAM`, troque por uma quantização
menor em vez de forçar — carregar acima do limite faz o `llama-server` fazer
*offload* silencioso e a resposta ficar lentíssima.

**Alternativas ao `scp`**, todas pelo mesmo canal:

```bash
# rsync: retoma de onde parou se a conexao cair (melhor para 4-5 GB)
rsync -avP --partial Phi-3-mini-4k-instruct-q4.gguf hub@192.168.0.3:/tmp/

# sem senha: instale a chave publica uma vez
ssh-copy-id hub@192.168.0.3

# se a maquina so aceitar chave, use scp com -i
scp -i ~/.ssh/id_ed25519 modelo.gguf hub@192.168.0.3:/tmp/
```

O `rsync` é a opção mais segura para modelos grandes: se a rede cair no meio de
um arquivo de 5 GB, `--partial` continua de onde parou em vez de recomeçar.

Para embutir o modelo, marque `include_model`. O `model` aceita `recommended`
(padrão) e o workflow resolve URL, nome do arquivo e sha256 sozinho a partir de
`config/model-sources.json` — não é preciso configurar variável de repositório.
O `.gguf` é baixado, conferido por sha256 e copiado para `/models/` com o nome
que `config/models.json` espera.

```bash
# Ver o modelo recomendado e o que mais está no manifesto
python3 scripts/resolve_model.py --list

# Montar a imagem localmente, com o modelo embutido
MODEL=$(python3 scripts/resolve_model.py --print save_as)
URL=$(python3 scripts/resolve_model.py --print url)
SHA=$(python3 scripts/resolve_model.py --print sha256)
curl -fL -o "/tmp/$MODEL" "$URL"
sudo scripts/build-image.sh --base alpine --profile gpu-simples \
  --output out/james-alpine.img \
  --include-model "/tmp/$MODEL" --include-model-sha256 "$SHA"
```

`vars.JAMES_MODEL_URL` (e opcionalmente `vars.JAMES_MODEL_SHA256`) continua
funcionando como override para um `.gguf` que não esteja no manifesto.

## Painel: contas e componentes

| Arquivo | Guarda | Permissão |
|---|---|---|
| `/config/admin.json` | conta **raiz** (`admin`): hash da senha, `listen_host`, `listen_port` | `0640 hub:hub` |
| `/config/users.json` | demais contas (`morador`, e as criadas no painel) | `0640 hub:hub` |
| `/etc/hub/secret` | chave HMAC do cookie de sessão | `0400 hub:hub` |
| `/var/lib/hub/components/requests/*.request` | pedidos de instalação feitos pelo painel | `0750 hub:hub` |
| `/var/lib/hub/components/<id>.json` | resultado da última instalação | `0644` |
| `/var/lib/hub/components/<id>.log` | log da instalação daquele componente | `0644` |

A conta raiz nunca pode ser removida nem rebaixada pelo painel, e `users.json`
pode ficar sem nenhum `admin` — sempre existe um caminho de volta.

**Quem instala não é o painel.** `admin.service` roda como `hub` com
`NoNewPrivileges=yes` e `ProtectSystem=strict`. Ele só grava um arquivo em
`requests/`; a instalação é executada por uma unit separada e privilegiada:

| Base | Gatilho | Executor |
|---|---|---|
| systemd | `james-installer.path` (observa `requests/*.request`) | `james-installer.service` (oneshot, root) |
| Alpine/openrc | `crond` → `/etc/periodic/1min/james-installer` | o mesmo script, como root |

Em ambas as bases o trabalho é o mesmo `scripts/install_component.py`.

Numa máquina já instalada, quando o repositório ganha uma unit nova, aplique só
as definições de serviço (não toca em `/config` nem em `/memoria`):

```bash
sudo /opt/james-assistant/install.sh --services-only
```

### Testes

```bash
python3 -m unittest discover -s tests -v
```

## Regra de Ouro de VRAM

**O modelo não deve passar de 70% da VRAM da placa.** O KV cache cresce com o
contexto e precisa dos 30% restantes. `hub/budget.py` calcula o limite no boot
lendo `n_layer`, `n_head_kv` e `head_dim` do header GGUF; `scripts/detect_gpu.py`
mostra a conta por modelo:

Saída real, modelo de 6 GiB numa placa de 8 GiB:

```
$ python3 -m scripts.detect_gpu --model-file /models/qwen2.5-7b-q4_k_m.gguf
Modelos analisados (1):
  qwen2.5-7b-q4_k_m.gguf (gpu0, role=standalone)
    modelo: 6000 MB | bytes/token: 262144 | n_ctx_train: 32768
    budget: 0 tokens | KV cache (fp16) | feasible: False
    RAZAO: modelo > 70% da VRAM (6000 MB de 5734 MB disponiveis para pesos)
```

Se `feasible: False`, o modelo sobe marcado como indisponível e o Hub rejeita
pedidos para ele em vez de estourar a VRAM no primeiro turno longo.

## Rodando sem GPU (modo dev)

O Hub e a memória rodam sem GPU. Só a inferência precisa dela.

```bash
# Validar perfil + registry + budget, sem subir servidor nenhum
python3 -m hub.main --check-only \
  --config-dir ./config --profiles-dir ./profiles --profile cpu-only

# Estrutura de memoria em /tmp, sem root e sem montar device
python3 -m scripts.init_db --memoria-dir /tmp/memoria_teste \
  --config-dir ./config --schema-dir doc/schemas

# Reconstruir o indice a partir do raw
python3 -m scripts.rebuild_db --memoria-dir /tmp/memoria_teste \
  --schema-dir doc/schemas --dry-run
```

`--profile` usa o **nome canônico** (`cpu-only`, `gpu-simples`, `multi-gpu`,
`gpu-fallback`, `experimental-offload`). O prefixo `P0`..`P4` existe apenas na
documentação; os arquivos em `profiles/` foram renomeados.

O `prerender_greetings.py` sai 0 mesmo com o Kokoro fora do ar: os WAVs já
cacheados continuam válidos e o Hub degrada para "sem saudação falada".

## Compatibilidade de Python

Testado em **Python 3.9+** com `from __future__ import annotations`. Os módulos
não usam `match`/`case`, `dataclass(slots=True)`, `zip(strict=...)` nem
`itertools.pairwise`; uniões `X | Y` só aparecem em anotações de tipo. Um piso
de 3.10 exige mudanças em todo o `hub/` e está fora do escopo da v1.0.

## Documentação

**Usar a máquina no dia a dia** — siga o tutorial do seu sistema (não presume
conhecimento de Linux):

- [`tutorial-ubuntu.md`](tutorial-ubuntu.md) - **imagem Ubuntu**: systemd,
  `systemctl`, e a voz (Kokoro) funcionando.
- [`tutorial-alpine.md`](tutorial-alpine.md) - **imagem Alpine**: openrc,
  `rc-service`, e a explicação de por que a voz não roda ali.
- [`tutorial-palavra-gatilho.md`](tutorial-palavra-gatilho.md) - **a palavra que
  acorda o assistente**: como testar, como trocar, por que a língua importa e
  como instalar um modelo de outro idioma.

**Operar ou desenvolver** — vale para as duas:

- [`tutorial.md`](tutorial.md) - uso técnico: API, devices, memória, timers.
- [`RELEASE.md`](RELEASE.md) - texto das releases e como publicar à mão.
- [`doc/GDS.md`](doc/GDS.md) - especificação completa (perfis, Hub, memória,
  segurança, boot sequencial).
- [`doc/DECISIONS.md`](doc/DECISIONS.md) - log de decisões que afetam contrato.
- [`doc/README.md`](doc/README.md) - índice da documentação.
- `doc/schemas/` - JSON Schemas dos resumos, do perfil e do registry, mais o
  DDL do `sessions.db`.

## Licença

MIT. Ver [`LICENSE`](LICENSE).
