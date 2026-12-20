# James-assistant no Ubuntu — tutorial completo

Ubuntu 24.04 LTS, 100% offline depois do boot. Esta é a **imagem completa**: por
ser glibc, é a única onde a voz (Kokoro) funciona.

> **Nos exemplos abaixo uso `192.168.1.3` como IP da máquina** (foi o IP desta
> instalação). Troque pelo IP que aparece no console ou no roteador da sua casa.

> ### Ordem recomendada (leia antes de começar)
>
> A imagem crua tem ~6,4 GB e um pendrive de 8 GB não tem espaço para guardar os
> modelos (o `.gguf` de 7B sozinho tem 4,7 GB). O sistema live roda em RAM e
> **não preserva nada** ao reiniciar.
>
> 1. Seções 1–4: gravar o pendrive e dar boot no sistema **live**.
> 2. **Seção 5: instalar no SSD primeiro** (`james-install-to-disk`) e reiniciar
>    sem o pendrive.
> 3. Só então copiar os modelos e instalar os componentes (seções 6–10).
>
> Quem tentar copiar o modelo antes de instalar no disco vai gastar o dobro de
> tempo (copia para a RAM e depois o instalador copia de novo para o SSD) e pode
> ficar sem espaço no overlay.

---

## 1. O que você precisa

| Item | Mínimo | Confortável |
|---|---|---|
| CPU | 2 núcleos | 6+ (2 dedicados à voz) |
| RAM | 4 GB | 8 GB (o `.gguf` de 7B usa ~3,4 GB) |
| Disco | 20 GB | 60 GB+ (um SSD de 256 GB sobra) |
| Pendrive | 8 GB | 8 GB (a imagem crua tem ~6,4 GB) |

O modelo de linguagem **não vem na imagem**. Você coloca depois, já com o sistema
instalado no SSD (seção 6), pelo painel ou por `scp`.

Os binários dos componentes (`llama-server`, `sherpa-onnx`, `arecord`) e, na
imagem Ubuntu, os pacotes Python `kokoro-onnx` e `sherpa-onnx` vêm na própria
imagem — não é preciso internet na máquina depois do boot. O modelo de fala do
Whisper (opcional, para conversa por voz) é baixado uma vez na seção 11.

---

## 2. Gravar o pendrive

Atenção: o comando abaixo **apaga o pendrive inteiro**. Confira o `/dev/sdX` com
`lsblk` antes.

```bash
# confira o arquivo antes de gravar (se houver o .sha256 ao lado)
sha256sum -c james-assistant-ubuntu-cpu-only.img.sha256

# grave (troque /dev/sdX pelo pendrive, ex.: /dev/sdb)
sudo dd if=james-assistant-ubuntu-cpu-only.img \
        of=/dev/sdX bs=8M status=progress oflag=sync
sync
```

A imagem Ubuntu é **ISO híbrida**: o mesmo arquivo serve para pendrive e para
abrir em máquina virtual.

> O nome do arquivo tem o **perfil** — `cpu-only`, `gpu-simples`, `multi-gpu`.
> Use o que você baixou; os comandos acima usam `cpu-only` só como exemplo.
> Se o download veio em `.zip` ou `.zst`, descompacte antes do `dd`: o arquivo
> `.img` descompactado tem cerca de **6,4 GB** (o `.zip`/`.zst` tem ~850 MB).

O pendrive precisa ter **no mínimo o tamanho da imagem descompactada**
(~6,4 GB) — ou seja, **8 GB** é o tamanho prático mínimo. Depois é só dar boot
pelo pendrive (F12/F11/F2 no ligar; se a máquina tiver Secure Boot ligado,
desligue-o ou escolha o pendrive pelo menu de boot).

---

## 3. Testar em máquina virtual (sem pendrive)

```bash
qemu-system-x86_64 -enable-kvm -m 4096 -smp 4 \
  -drive file=james-assistant-ubuntu-cpu-only.img,format=raw,if=virtio,snapshot=on \
  -boot d
```

`snapshot=on` descarta as escritas ao desligar — o arquivo fica intacto e você
pode testar quantas vezes quiser. **Sem isso, o primeiro boot já altera a
imagem.**

Sem ambiente gráfico, acrescente `-nographic` (a imagem já vem com
`console=ttyS0,115200`). Para sair: `Ctrl+A`, depois `X`.

---

## 4. Primeiro boot

A máquina inicia sozinha, sem menu de instalação. É um sistema **live**: roda
direto do pendrive, sem instalar no disco.

No console aparece o endereço da própria máquina antes do prompt:

```
James-assistant   |   IP: 192.168.0.37   |   host: james-assistant

Acesso pelo console: usuario `hub` e a senha de credentials.txt
Acesso por SSH, da sua rede:  ssh hub@192.168.0.37

james-assistant login:
```

> **O IP é o dado que você precisa anotar.** Ele vem do DHCP do seu roteador e
> **muda de máquina para máquina** — não presuma o endereço de uma instalação
> anterior. O banner mostra o endereço real porque o `agetty` resolve `\4` no
> momento em que imprime o prompt; se o DHCP trocar o IP, o banner acompanha no
> próximo login.
>
> O banner só é impresso quando o `getty` inicia e depois de cada `logout`.
> Se você errar a senha, o prompt seguinte não repete o banner — aperte `Enter`
> ou faça login para vê-lo de novo.

### Login

```bash
Usuario: hub
Senha:   (está em credentials.txt, ao lado da imagem)
```

A senha gerada na construção está em `credentials.txt`, no mesmo diretório do
`.img`. Baixando da página de **Releases** do GitHub, o arquivo se chama
`credentials-ubuntu.txt`. Dentro da máquina, as duas senhas (hub e painel) estão
em `/root/james-credentials.txt`.

> Confira a linha **Build:** do arquivo com o que aparece no console
> (`build 2026-…`) ou no rodapé de `http://<ip>:8090/admin/login`. Se não for o
> mesmo número, a imagem gravada é outra e a senha do arquivo não entra.

> **Se a senha for recusada, verifique a confusão de letras antes de qualquer
> outra coisa.** As imagens mais antigas podem ter senhas com `1` (um) e `l`
> (ele) ou `0` (zero) e `O` (letra) — numa fonte de console esses pares são
> idênticos. Digite a senha num editor de texto no seu computador e cole no
> console, ou troque-a entrando por SSH.

> **Serviços em `activating` no live são normais.** Antes de instalar os
> componentes e os modelos, `llama-server@0`, `wake-word` e `kokoro` ficam em
> `activating (auto-restart)` — é a ausência dos binários/modelos, não defeito.

### Não sei o IP da máquina

Três caminhos, do mais rápido ao mais lento:

1. **Olhe o console.** O banner acima mostra o IP.
2. **Olhe o roteador.** A lista de clientes DHCP tem o hostname
   `james-assistant`.
3. **Varra a rede** de outro computador Linux:

```bash
nmap -p22 --open 192.168.1.0/24     # ajuste para a sua sub-rede
```

Sem `nmap`, se a máquina tiver `ip`/`iproute2`:

```bash
ping -c 2 -b 192.168.1.255 2>/dev/null; ip neigh | head
```

Na própria máquina, `hostname -I` mostra o IP.

### Virar root

```bash
sudo -i
```

Login de root por senha é desabilitado de propósito (acesso só via `hub`).

### Trocar a senha

```bash
passwd hub
```

### A máquina ignora o pendrive e sobe o sistema antigo

Sintoma: você grava o pendrive, liga a máquina e ela entra no sistema que já
estava instalado — às vezes sem mensagem nenhuma.

Duas causas, nesta ordem:

1. **Secure Boot ligado no firmware.** Ele recusa mídia não assinada e cai no
   próximo dispositivo. Desligue o Secure Boot na configuração do firmware
   (ou use o menu de boot para escolher o pendrive explicitamente).
2. **Ordem de boot.** Use a tecla de menu de boot (F12, F11, F9, F8 ou Esc,
   conforme o fabricante) e escolha a entrada USB.

Para confirmar qual dos dois: no console, o banner do James-assistant mostra
`build <número>`. Se aparecer outro sistema no lugar do `login:` do
James-assistant, o pendrive não foi lido.

Se você **precisa** de Secure Boot, dá para gerar a imagem assinada com a
cadeia da Canonical:

```bash
JAMES_SECURE_BOOT=1 bash scripts/build-image.sh --base ubuntu --profile cpu-only ...
```

Ela exige `shim-signed grub-efi-amd64-signed mtools dosfstools`, e o volume EFI
cresce de 2,8 MB para 10 MB. **Grave essa variante em DVD ou em mídia do
tamanho exato da imagem**: em pendrive maior que a imagem, a área de dados da
ISO fica sobreposta à partição EFI e o casper não encontra o sistema. Por isso
ela é opcional e o padrão é a imagem sem assinatura.

### Se o SSH recusar a senha do `credentials.txt`

Primeiro confira **qual imagem** está rodando — o número aparece no banner do
console e, sem precisar de senha, no rodapé de `http://<ip>:8090/admin/login`:

```
Esta máquina: build 2026-12-13T19:28:31Z · commit 67d9d8d
```

Se não for o mesmo `Build:` do seu `credentials.txt`, a máquina está rodando
outra imagem e nenhuma senha do arquivo vai entrar. Regrave o pendrive.

Se for a mesma imagem e o SSH ainda recusar, a instalação pode ter sido feita
com `install.sh` numa versão antiga, que criava a conta `hub` **sem senha e com
shell `nologin`** — nesse estado nenhuma senha funciona. No console, com a sua
conta de administrador do sistema:

```bash
sudo usermod -s /bin/bash hub     # tira o nologin
sudo passwd hub                   # define uma senha que você conheça
```

Versões atuais do `install.sh` fazem isso sozinhas e registram a senha gerada em
`/root/james-credentials.txt`.

---

## 5. Instalar no SSD (obrigatório antes dos modelos)

A imagem é um sistema *live*: **roda do pendrive e não grava nada no disco**.
Com pendrive de 8 GB, instale primeiro no SSD e só depois copie os modelos
(seção 6). O SSD é apagado por inteiro — confira o dispositivo com atenção.

```bash
sudo james-install-to-disk --list       # mostra os discos, sem tocar em nada
sudo james-install-to-disk --target /dev/sda --yes
```

No `--list` desta máquina:

```
DISCO             TAMANHO  MODELO                       OBS
/dev/sda          240.1 GB  KINGSTON SA400S3
/dev/sdb            8.0 GB  DT 101 G2                    <- midia ao vivo (nao usar)
```

Use o disco **inteiro** (`/dev/sda`), não uma partição (`/dev/sda1`). Sem
`--yes`, o instalador pergunta e exige digitar `APAGAR`. Para só ver o que
faria: `--dry-run`.

O quê ele faz, em ordem:

1. mostra os discos e recusa a mídia ao vivo (o sistema que está rodando);
2. cria a tabela GPT com três partições: BIOS boot (1 MiB), ESP (32 MiB) e a
   raiz ext4 no disco inteiro, rotulada `JAMESROOT`;
3. grava o `BOOTX64.EFI` no ESP e registra a entrada UEFI `James-assistant` no
   firmware, colocando-a em primeiro lugar (e removendo entradas antigas com o
   mesmo rótulo);
4. copia o sistema para a raiz (rsync preservando permissões e donos);
5. grava o GRUB no MBR para o boot por **BIOS** também;
6. escreve `fstab` (`LABEL=JAMESROOT`), `hostname`, `grub.cfg` e mascara o
   `casper-md5check.service` (resíduo do live que falhava no disco).

Nesta máquina (Xeon, SSD Kingston 240 GB), a instalação inteira levou ~40 s. Ao
final, **desligue, remova o pendrive e ligue de novo**. O pendrive não é
alterado.

Depois do boot pelo SSD, confira:

```bash
cat /proc/cmdline          # deve ter root=LABEL=JAMESROOT
findmnt -no SOURCE,FSTYPE / # deve ser /dev/sda3 ext4
lsblk
systemctl --failed --no-pager   # deve estar vazio
```

Se o firmware tiver BIOS antiga, ative Legacy/CSM. Se o disco não for a primeira
opção de boot, entre no menu de boot (F12/F11/F9) e escolha o SSD.

<details>
<summary>O que o script faz por dentro (para entender quando algo falhar)</summary>

```bash
# visão geral: o sistema live mora em um overlay; copiar com rsync para a
# raiz ext4 do disco, sem tocar no pendrive
lsblk                                            # pendrive = sdb, SSD = sda
sudo sfdisk /dev/sda <<'SF'
label: gpt
start=2048, size=2048, type=21686148-6449-6E6F-744E-656564454649, name="BIOS boot"
start=4096, size=65536, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B, name="EFI System"
type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name="james-root"
SF
sudo mkfs.ext4 -L JAMESROOT /dev/sda3
sudo mount /dev/sda3 /mnt
sudo rsync -aHAX --numeric-ids / /mnt/ --exclude=/proc/* --exclude=/sys/* \
  --exclude=/dev/* --exclude=/run/* --exclude=/tmp/* --exclude=/cow --exclude=/cdrom
```

O restante (ESP, GRUB, fstab, entrada UEFI) o `james-install-to-disk` faz
sozinho.

</details>

### Se a máquina for antiga e só der boot por BIOS

O processo cobre **UEFI e BIOS** — o script grava os dois. Se a máquina não
iniciar, verifique se o firmware está em modo UEFI ou Legacy/CSM ativo.

---

## 6. Instalar componentes e o modelo de linguagem (`.gguf`)

A partir daqui, tudo roda do SSD. Os binários dos componentes vêm de
`/opt/james-assistant/packages/` — **nada é baixado**. Veja o estado:

```bash
sudo james-install-component --status
```

Antes de instalar, os quatro aparecem `absent` (ou `parcial`). O `llama` é o
primeiro:

```bash
sudo james-install-component --component llama
```

Isso copia `llama-server` e as bibliotecas para `/usr/local/lib/james-llama`,
cria o wrapper em `/usr/local/bin/llama-server`, testa `--version`, liga
`llama-server@0.service` e reinicia. O `models.json` da imagem cpu-only usa
`gpu: 0`; o llama.cpp sem GPU avisa `no usable GPU found` e roda na CPU — é
esperado nessa imagem.

### Copiar o `.gguf`

O arquivo precisa ter **exatamente o nome** que `/config/models.json` espera.
Confira:

```bash
python3 -c "
import json
for m in json.load(open('/config/models.json'))['models']:
    print(m['name'], '->', m['model_file'])
"
```

Saída esperada nesta imagem:

```
assistente-principal -> /models/qwen2.5-7b-instruct-q4_k_m.gguf
whisper-stt -> /models/whisper-base-int8.gguf
```

Use o do `assistente-principal` (o `whisper-stt` é opcional: sem ele o
`/v1/health` mostra `whisper-stt: available:false`, sem problema).

**Pelo painel (não precisa de internet no servidor):**

1. Abra `http://192.168.1.3:8090/admin/` de outro computador da rede;
2. Entre com a conta `admin`;
3. Aba **Modelo** → **Enviar do meu computador**;
4. Escolha o `.gguf` e acompanhe a barra de progresso.

O arquivo vai pela rede local — nenhum dos dois lados precisa de internet. O
painel promove o arquivo para `/models`, confere contra o `models.json` e
reinicia o `llama-server` sozinho.

**Por terminal:**

```bash
# do seu computador
scp qwen2.5-7b-instruct-q4_k_m.gguf hub@192.168.1.3:/tmp/

# na máquina
ssh hub@192.168.1.3
sudo mv /tmp/qwen2.5-7b-instruct-q4_k_m.gguf /models/
sudo chown hub:hub /models/qwen2.5-7b-instruct-q4_k_m.gguf
sudo james-install-component --component model
```

O `--component model` procura em `/models` o `.gguf` que o `models.json`
referencia, confere o nome, avisa se o `llama-server` ainda não foi instalado
(rode `--component llama` antes) e reinicia o `llama-server@0.service`.

Se o seu arquivo tiver outro nome, passe o caminho explicitamente
(`sudo james-install-component --component model --bundle /caminho/outro.gguf`)
ou ajuste o `model_file` em `/config/models.json` (aba **Sistema** do painel).

### Conferir que carregou

```bash
systemctl status llama-server@0.service --no-pager
sudo journalctl -u llama-server@0.service -n 30 --no-pager
curl -s http://127.0.0.1:8080/v1/health | python3 -m json.tool
```

No log aparecem `loading model '/models/qwen2.5-7b-instruct-q4_k_m.gguf'` e
`server is listening` (levou ~40 s para carregar 4,7 GB do SSD nesta máquina).
No `/v1/health`, `assistente-principal` precisa mostrar `"available": true`. O
`/var/log/llama-0.log` não existe nesta imagem: os logs do serviço estão no
`journalctl` acima.

**Alternativa sem terminal:** o mesmo `--component model` é o que o painel
executa ao terminar um envio — o botão **Enviar do meu computador** já faz tudo.

---

## 7. Conversar por texto

```bash
james-chat
```

```
James-assistant — conversa com 127.0.0.1:8080
digite /ajuda para os comandos, /sair para encerrar

você  > Meu gato se chama Mimi.
É um nome lindo para um gato! ...          [2129 ms | turno 2]

você  > Como se chama meu gato?
Seu gato se chama Mimi.                    [776 ms | turno 3]
```

O `james-chat` lê a chave de um aparelho em `/config/devices.json` sozinho
quando roda **na própria máquina**.

| Comando | O que faz |
|---|---|
| `/novo` | começa conversa nova (o modelo esquece o anterior) |
| `/memoria` | liga a busca na memória de longo prazo |
| `/ajuda` | lista os comandos |
| `/sair` | encerra (Ctrl+D também) |

**De outra máquina da rede:** o script não tem o `/config/devices.json` de
lá, então passe a chave (ou uma cópia do arquivo de aparelhos):

```bash
scp hub@192.168.1.3:/usr/local/bin/james-chat ~/bin/
chmod +x ~/bin/james-chat

# opção 1: copiar a lista de chaves (contém TODAS as chaves; proteja o arquivo)
scp hub@192.168.1.3:/config/devices.json ~/james-devices.json
chmod 600 ~/james-devices.json

james-chat --host 192.168.1.3 --devices ~/james-devices.json
james-chat --host 192.168.1.3 --devices ~/james-devices.json --ask "quanto é 7x8?"

# opção 2: passar a chave de UM aparelho
james-chat --host 192.168.1.3 --api-key COLE_A_CHAVE
```

Sem `--devices` nem `--api-key`, o cliente só encontra a chave na própria
máquina do Hub (`/config/devices.json`). O `--host` é o servidor; sem ele, o
programa fala com `127.0.0.1`, que só funciona logado na máquina.

Há também a opção de socket TCP:

```bash
james-chat --host 192.168.1.3 --socket --devices ~/james-devices.json
james-chat --host 192.168.1.3 --ask "quanto é 7x8?" --devices ~/james-devices.json
```

### Pelo navegador (celular, tablet, outro PC)

Abra o painel e clique em **Conversar** — ou vá direto:

```
http://192.168.1.3:8090/admin/chat
```

Uma coluna, sem menu: abrir, perguntar, ler. O login é o mesmo do painel
(`admin` ou `morador` — **não** `hub`). Quem não tem sessão é levado ao
formulário e volta direto para a conversa.

| Controle | O que faz |
|---|---|
| **Enter** / **Shift+Enter** | envia / quebra linha |
| **login** (canto superior) | vai para o login do painel (ou para o painel, se já logado) |

Recarregar a página mantém a conversa: a tela reabre a última conversa do
aparelho e, ao mandar a próxima mensagem, o Hub reconstrói aquela janela a
partir de `/memoria/raw` — o modelo continua de onde parou.

> ### Texto tem prioridade baixa, de propósito
>
> A voz do cômodo vem primeiro. O chat pede ao Hub prioridade `low`, e o Hub:
>
> 1. **recusa** o pedido de texto enquanto houver um pedido de voz em
>    andamento — a página mostra *"o assistente está atendendo um pedido de voz
>    agora. Tente de novo em 15 segundos"*;
> 2. **limita a resposta** a 256 tokens, para a geração terminar rápido e não
>    segurar quem está falando.
>
> Nenhum pedido de voz espera pelo chat.

> ### O chat tem aparelho próprio (`chat`)
>
> A janela de conversa e o histórico são **por aparelho**. O chat do navegador
> usa o `device_id: chat`, que nasce com a instalação — assim o texto tem a
> própria janela e não se mistura com o que foi falado na sala.
>
> No painel, aba **Aparelhos**, ele aparece como `none` em *saída*: é um
> aparelho **só texto**, sem destino de áudio. Não apague esse aparelho; sem
> ele a página cai no primeiro cômodo habilitado (funciona, mas divide a
> conversa).

> **A chave de API não vai para o navegador.** Quem fala com o Hub é o próprio
> painel, no servidor, com a chave do aparelho que está em `/config/devices.json`.
> A página recebe só o texto da resposta.

Se o assistente responder com erro, a mensagem diz qual dos casos é:

| Na tela | O que significa |
|---|---|
| `O assistente ainda nao tem modelo carregado` | falta o `.gguf` (seção 6) |
| `O Hub nao respondeu` | o serviço do Hub caiu |
| `atendendo um pedido de voz agora` | é a prioridade funcionando: aguarde e repita |
| `Sessao expirada` | recarregue e entre de novo |

---

## 8. O painel web

Abra de qualquer computador, celular ou tablet da mesma rede:

```
http://192.168.1.3:8090/admin/
```

Duas contas, criadas na instalação:

| Conta | Para quem | O que pode |
|---|---|---|
| `admin` | você | tudo: aparelhos, saudações, componentes, modelo, contas, sistema |
| `morador` | quem mora na casa | aparelhos (nome, ligar/desligar), textos das saudações, a própria senha |

O morador **não vê** a aba *Contas* nem as chaves de API, e o servidor recusa a
ação mesmo que alguém tente pela força.

> **A conta `hub` não entra no painel.** `hub` é a conta **do sistema** — console
> e SSH. O painel só aceita `admin` ou `morador`. As senhas dos dois estão em
> `/root/james-credentials.txt` dentro da máquina (e a do `admin` também aparece
> no `credentials.txt` que acompanha a imagem). Se o login for recusado, verifique
> isto antes de qualquer outra coisa.

> **Cinco tentativas erradas bloqueiam o painel por 60 segundos** — e durante o
> bloqueio ele recusa **até a senha certa**. Se aparecer "Muitas tentativas
> seguidas", espere o tempo indicado: não é a senha que está errada.

### Abas

| Aba | O que faz |
|---|---|
| **Início** | estado geral, versão, tempo ligado, conversas, memórias |
| **Voz e componentes** | instalar Kokoro (a voz), `llama-server`, palavra-gatilho, áudio; enviar arquivos |
| **Modelo** | enviar o `.gguf` do seu computador ou colar um link |
| **Aparelhos** | nome, ligar/desligar, saudação, saída de áudio, chave de API |
| **Saudações** | o que ele fala quando é chamado |
| **Minha senha** | trocar a própria senha |
| **Contas** | criar/remover contas, trocar papel, resetar senha |
| **Sistema** | `models.json`, `priorities.json`, encerrar sessões |

No topo de toda página do painel há o atalho **Conversar**, que abre
`/admin/chat` — a conversa por texto no navegador (seção 7). É a mesma sessão:
quem entrou no painel já pode conversar, e quem sair do painel sai da conversa.

---

## 9. A voz (Kokoro) — só funciona aqui

Esta é a diferença prática em relação à imagem Alpine: **aqui a voz instala**.

São 354 MB de modelos (`.onnx` + `.bin`). O programa em si (`kokoro-server`) faz
parte do repositório e é instalado junto; o pacote Python `kokoro-onnx` já vem
na imagem Ubuntu (funciona offline).

### Pelo painel

Aba **Voz e componentes** → cartão do *Kokoro* → **Instalar agora**. O
acompanhamento é automático, com barra de progresso.

Se o servidor não tem internet, o painel mostra **Enviar do meu computador**:
os arquivos sobem pela rede local e são reconhecidos pelo nome (`kokoro-*.onnx`
e `voices-*.bin` vão para `/models/kokoro`). Envie os dois — `kokoro-v1.0.onnx`
e `voices-v1.0.bin` — em qualquer ordem; o painel só dispara a instalação
quando o conjunto está completo.

### Por terminal, sem o painel

```bash
# do seu computador
scp kokoro-v1.0.onnx voices-v1.0.bin hub@192.168.1.3:/tmp/

# na máquina
sudo mkdir -p /models/kokoro
sudo mv /tmp/kokoro-v1.0.onnx /tmp/voices-v1.0.bin /models/kokoro/
sudo chown -R hub:hub /models/kokoro
sudo james-install-component --component kokoro
```

O instalador aceita os modelos que já estão em `/models/kokoro` (além dos
enviados pelo painel), copia `kokoro-server` para `/usr/local/bin`, liga
`kokoro.service`, espera o `/health` e **gera os áudios das saudações** com
`prerender_greetings.py` (levou ~20 s nesta máquina). O log fica em
`/var/lib/hub/components/kokoro.log`.

Depois, conferir:

```bash
systemctl status kokoro.service --no-pager
curl -s http://127.0.0.1:8880/health
```

Esperado:

```json
{"ok": true, "engine": "kokoro-onnx", "model": "/models/kokoro/kokoro-v1.0.onnx", "voices": "/models/kokoro/voices-v1.0.bin", "detail": ""}
```

As saudações ficam em `/var/cache/greetings`. Para testar uma saudação de
verdade (precisa de `device_id` e da chave de API do aparelho):

```bash
KEY=COLE_A_CHAVE   # chave do device "sala" (aba Aparelhos do painel)
curl -s -o /tmp/saudacao.wav -w "%{http_code} %{content_type} %{size_download}\n" \
  -H "X-API-Key: $KEY" \
  "http://127.0.0.1:8080/v1/greeting?device_id=sala"
```

Esperado: `200 audio/wav` com 60–180 KB. `204` significa que não há WAV gerado
para o aparelho (rode o prerender abaixo); `400` significa que faltou o
`device_id`.

Se as saudações não foram geradas:

```bash
sudo python3 /opt/james-assistant/scripts/prerender_greetings.py \
     --config /config/greetings.yaml
```

### O modelo `tts` no `models.json` (resposta em áudio do Hub)

O `kokoro-server` rodando na porta 8880 **não fala sozinho** pelo Hub: o
`POST /v1/ask` só devolve `response_audio_b64` quando existe em
`/config/models.json` uma entrada com `"role": "tts"`. Sem ela o log do Hub
mostra:

```
WARNING hub.api: response_mode=audio sem modelo 'tts' no registry
```

e a resposta volta com `"response_audio_b64": null` (o texto continua certo).
Os exemplos atuais do repositório (`config/models.example.json`) já incluem a
entrada; instalações antigas precisam adicioná-la (aba **Modelo** do painel, ou
editando o JSON):

```json
{
  "name": "kokoro",
  "role": "tts",
  "gpu": 0,
  "port": 8880,
  "model_file": "/models/kokoro/kokoro-v1.0.onnx",
  "capabilities": ["tts"],
  "context_budget_tokens": "AUTO",
  "cache_type": "fp16",
  "max_queue": 4,
  "queue_ttl_s": 30,
  "overflow_policy": "wait",
  "fallback_model": null,
  "strict_context": false,
  "max_windows_per_gpu": "AUTO",
  "priority": "normal"
}
```

A voz padrão do Hub é `pf_dora` (português feminino, a mesma das saudações). O
Hub também precisa ser reiniciado depois de mexer no `models.json`:

```bash
sudo systemctl restart hub.service
curl -s http://127.0.0.1:8080/v1/health    # deve listar "kokoro": {"available": true}
```

---

## 10. A palavra-gatilho e outros componentes

O detector fica na CPU e **não acorda a GPU**: ele só escuta.

### Palavra-gatilho padrão: `james` (modelo em inglês)

O instalador já configura a palavra **`james`** e o modelo acústico padrão do
projeto (`kws-zipformer-gigaspeech-3.3M`, treinado em inglês). `James` é um nome
inglês, então funciona mesmo com a sua pronúncia em português — nesta máquina a
sua voz dizendo "James" foi medida e detectada. O modelo já vem em
`packages/wakeword/`: não precisa baixar nem enviar nada.

```bash
sudo james-install-component --component wakeword
grep -E '^(word|sensitivity|score|model_dir):' /config/wake_word.yaml
```

Valores esperados: `word: "james"`, `sensitivity: 0.3`, `model_dir:
"/models/wakeword"`. O arquivo em `config/wake_word.yaml` já tem os exemplos
comentados (inclusive a lista de palavras medidas).

> **Não use o `james_kws_assistente.zip` (palavra “assistente”, treinado só com
> TTS sintético).** Medido nesta máquina: esse modelo **não discrimina** — com
> `sensitivity <= 0.35` ele dispara 15 vezes em 5 s de silêncio/ruído; acima de
> `0.41` não dispara nem com “assistente” sintetizado; em `0.40` dispara com
> qualquer fala ou ruído. Se ele estiver instalado em `/models/wakeword`,
> reinstale o padrão com `sudo james-install-component --component wakeword` e
> restaure `word: "james"` / `sensitivity: 0.3` em `/config/wake_word.yaml`.

O que está medido com o modelo padrão nesta máquina:

| Palavra / áudio | Resultado |
|---|---|
| `james` (voz real, gravação de 90 s) | **detectado** aos 57,1 s, limiar 0.30 |
| `Hey James` e `James, play some music.` (voz real pelo alto-falante) | **detectado** pelo serviço |
| `light up` (áudio oficial do modelo `0.wav`) | **detectado** aos 3,6 s |
| `assistant`, `hello world` (sintetizados) | detectados |
| `assistente` em pt-BR (sintetizado) | **não detectado** em limiar nenhum |
| silêncio, ruído ambiente, fala em português (limiar 0.30) | nenhum falso positivo |

Se um dia quiser uma palavra em português de verdade, é preciso copiar para
`/models/wakeword/` encoder/decoder/joiner + `tokens.txt` + `bpe.model` de um
modelo treinado com fala real na língua (veja
[`tutorial-palavra-gatilho.md`](tutorial-palavra-gatilho.md), seção 7). O
modelo FLA-Dataset que vem em `packages/wakeword-pt/` reconhece `direita`,
`esquerda`, `frente` e `pare` — mas nos testes com a sua voz apenas “esquerda”
sintetizado disparou; a sua voz real nele não disparou. Por isso o padrão do
projeto continua sendo `james` com o modelo em inglês.

### Arquivos do modelo e envio pelo painel

Enviar arquivos pelo painel continua funcionando para trocar o modelo: aba
**Voz e componentes** → **Enviar um arquivo do meu computador**. Ao enviar um
`.zip` de palavra-gatilho, o painel extrai os arquivos para `/models/wakeword`,
apaga os `.onnx` antigos, lê o `keywords.txt` (se existir) e ajusta `word`,
`sensitivity` e `score` em `/config/wake_word.yaml`. Também aceita arquivos
soltos (`encoder*.onnx`, `decoder*.onnx`, `joiner*.onnx`, `tokens.txt`,
`bpe.model`).

### Conferir

```bash
systemctl status wake-word.service --no-pager
james-wake-word --check-only
grep -E '^(word|sensitivity|score|model_dir):' /config/wake_word.yaml
```

O `--check-only` funciona mesmo com o `wake-word.service` parado. Saída
esperada:

```
INFO sherpa_wake: palavra 'james' segmentada em 3 token(s): ▁JA ME S
INFO sherpa_wake: palavra-gatilho: 'james' (palavra do yaml) | familia: zipformer2 | limiar: 0.30
INFO sherpa_wake: configuracao valida (--check-only)
INFO sherpa_wake: detector: zipformer2 (biblioteca .../libsherpa-onnx-c-api.so)
INFO sherpa_wake: vocabulario: so maiusculas (ingles, ou corpus em caixa alta)
WARNING sherpa_wake: o modelo tem vocabulario em ingles e a palavra 'james' ...
INFO sherpa_wake: microfones: pipewire=0, alsa=2
INFO sherpa_wake:   alsa: card 0: PCH [HDA Intel PCH], device 0: ALC662 rev1 Analog [...]
```

O `WARNING` sobre vocabulário em inglês é **genérico** e aparece para qualquer
palavra com este modelo — no caso de `james` ele é esperado (a palavra é
inglesa, está no repertório do modelo e foi medida como detectável). O aviso é
só um alerta para quem escolher uma palavra de outra língua. Se aparecer
`bpe.model: model_type=2 ... usando segmentacao gulosa`, também é inofensivo
para este modelo (a segmentação `▁JA ME S` acima está correta).

### Testar sem falar na máquina

Com o serviço rodando, sintetize a palavra pelo Kokoro e passe o WAV ao
detector (não precisa parar o `wake-word`):

```bash
curl -s -X POST http://127.0.0.1:8880/v1/synthesize \
  -H "Content-Type: application/json" \
  -d '{"text":"James, play some music.","voice":"pf_dora","lang":"pt-br"}' \
  -o /tmp/james.wav
james-wake-word --input-wav /tmp/james.wav
```

Esperado: `palavra detectada aos ... s ('james')` e
`... deteccao(oes)`. Para testar com a própria voz, **pare o serviço antes** de
gravar (o `wake-word` segura o microfone):

```bash
sudo systemctl stop wake-word.service
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 5 -t wav /tmp/teste.wav
james-wake-word --input-wav /tmp/teste.wav
sudo systemctl start wake-word.service
```

### Calibração do microfone (conexão frontal)

Se o detector não ouve a sua voz, o problema costuma ser ganho baixo no ALSA —
especialmente no conector frontal (jack rosa/verde do painel da frente), que
nesta máquina usa o codec `Realtek ALC662`:

```bash
arecord -l                              # placa 0, dispositivo 0
amixer -c 0 sget "Front Mic Boost"      # ganho do pré-amplificador (0-3)
amixer -c 0 sget Capture                # volume de captura (0-31) + switch [on]
```

Valores que funcionaram nesta máquina (voz real detectada com eles):

```bash
sudo amixer -c 0 sset "Front Mic Boost" 1   # +10 dB
sudo amixer -c 0 sset Capture 20 cap        # ~16,5 dB, captura ligada
sudo alsactl store                          # persiste e sobrevive ao reboot
```

Ajuste conforme o seu microfone: se a gravação ficar fraca (pico baixo), suba
`Front Mic Boost` para 2 ou `Capture` para 24–28; se ficar saturada/ruidosa,
reduza. Para conferir o nível sem o serviço usando o microfone:

```bash
sudo systemctl stop wake-word.service
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 5 -t raw /tmp/voz.raw
python3 - <<'EOF'
import array
d = array.array('h', open('/tmp/voz.raw','rb').read())
print('amostras:', len(d), 'pico:', max(map(abs, d)) if d else 0)
EOF
sudo systemctl start wake-word.service
```

Fale "James" durante os 5 s: um pico de alguns milhares (ex.: 1000–20000) é
normal; pico 0 ou algumas dezenas indicam microfone mudo ou no dispositivo
errado. O teste de hardware (placa/driver) pode ser feito com um tom de 440 Hz
tocado no fone e capturado pelo mic ao mesmo tempo; nesta máquina o pico do tom
ficou 500× acima do ruído, confirmando que captura e reprodução funcionam.

### Se disparar sozinho (falso positivo)

Com o modelo padrão (`james`, `sensitivity: 0.3`) não houve nenhum falso
positivo em silêncio, ruído ambiente ou fala em português. Se disparar sozinho
no seu ambiente:

1. Suba `sensitivity` em `/config/wake_word.yaml` (ex.: `0.4` ou `0.5`) e
   reinicie `sudo systemctl restart wake-word.service`. Para não perder a
   palavra com a sua voz, teste antes com `james-wake-word --input-wav`.
2. Se o ambiente for muito ruidoso, reduza o ganho de captura (`Capture`) aos
   poucos e salve com `sudo alsactl store`.
3. Se você estiver com o `.zip` sintético `james_kws_assistente.zip`, troque
   pelo modelo padrão: ele dispara com qualquer ruído no limiar baixo e não
   detecta nada no alto. Reinstale com
   `sudo james-install-component --component wakeword`.

### Gravações longas e ruído (reset automático)

O sherpa-onnx só reinicia o estado interno do decodificador depois de 1,5 s de
tokens em branco seguidos. Com ruído ambiente, o modelo emite tokens
esporádicos, o estado acumula segundos de áudio e uma palavra dita no meio de
uma gravação longa pode não disparar (medido: "James" em 90 s não detectava na
v1; o mesmo trecho isolado de 6 s detectava). O `james-wake-word` atual tem um
`SilenceReset`: estima o piso de ruído de forma adaptativa e reinicia o fluxo
após 1,5 s abaixo de `max(ruído × 2,5, 0,0015)`. Com ele, a gravação de 90 s
detectou "james" aos 57,1 s, sem falsos positivos em silêncio/ruído. Se você
atualizar o script no futuro, mantenha esse comportamento.

### Depois de detectar: o comando e a resposta falada

Quando o `voice-loop.service` está ativo, o próprio `wake-word` continua lendo
o microfone depois de “james” para gravar o comando falado (o microfone só
pode ser aberto por um processo sem PipeWire) e publica o WAV no FIFO; o
`voice-loop` chama o Hub (`/v1/ask` com áudio) e toca a resposta no
alto-falante configurado no aparelho `local`. Depois da primeira resposta, a
**janela de conversa contínua** (padrão) mantém o detector escutando sem exigir
“james” de novo a cada pergunta: basta falar a próxima frase. Ela fecha sozinha
depois de 60 s de silêncio ou quando você diz uma frase de despedida (`tchau`,
`pode parar`, `obrigado, era isso`). O fluxo completo, a instalação do Whisper e
a configuração de saída para placas-mãe diferentes estão na **seção 11**.

> **Tudo sobre a palavra-gatilho está em
> [tutorial-palavra-gatilho.md](tutorial-palavra-gatilho.md)** — como testar sem
> falar na máquina, o que fazer quando não dispara, por que a língua do modelo
> manda, e como instalar um modelo de outro idioma.

### Áudio (microfone)

No Ubuntu o `arecord` certo é o do pacote **`alsa-utils`** (glibc), em
`/usr/bin/arecord`. O pacote `packages/audio/` do repositório é musl (Alpine) e
**não roda em glibc**; o instalador agora detecta isso, ignora o pacote musl e
usa o `arecord` do sistema.

Imagens Ubuntu atuais já trazem `alsa-utils`. Em imagens mais antigas, se
`arecord -l` disser "command not found", instale uma vez (precisa de internet
neste passo):

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends alsa-utils
arecord -l
```

`sudo james-install-component --status` deve mostrar `audio installed`. Se o
shim antigo `/usr/local/bin/arecord` (que apontava para o binário musl) existir
de uma instalação anterior, remova-o para não sombrear o `/usr/bin/arecord`:

```bash
sudo rm -f /usr/local/bin/arecord
sudo rm -rf /usr/local/lib/james-audio
```

### Instalar os componentes pelo terminal

```bash
sudo james-install-component --status
sudo james-install-component --component llama
sudo james-install-component --component kokoro    # depois de copiar os modelos
# wakeword: prefira o upload do .zip pelo painel (seção 10)
sudo james-install-component --component audio     # no Ubuntu: usa o alsa-utils do sistema
```

Saída esperada de `--status` numa instalação completa:

```
kokoro     installed  instalado e respondendo
llama      installed  instalado
wakeword   installed  instalado
audio      installed  instalado
```

Os pacotes vêm de `/opt/james-assistant/packages/` — **nada é baixado**.

---

## 11. Conversa por voz local (Whisper STT + voice-loop)

Até aqui o `wake-word.service` detectava “james” e gravava o evento no FIFO
`/run/wake-word/event.pipe`, mas **ninguém lia esse FIFO** e o Hub não toca
áudio sozinho — por isso “falar e ninguém responder”. Agora o ciclo fecha
assim:

```
microfone
  │
  ▼
wake-word.service (CPU: detecta "james" e captura o comando no mesmo stream)
  │  FIFO /run/wake-word/event.pipe  (JSON com audio_path)
  ▼
voice-loop.service (lê o FIFO, usa a chave do aparelho `local`)
  │  POST /v1/ask  (input_mode=audio + response_mode=audio)
  ▼
Hub :8080 ──▶ whisper-stt :8083 (Whisper via sherpa-onnx) ──▶ LLM :8081
           └─▶ Kokoro :8880 (TTS) ──▶ WAV em base64
  │
  ▼
voice-loop.service toca o WAV com aplay (ALSA) ou pw-play (PipeWire)
```

O comando falado fica em RAM (`/run/wake-word/command-*.wav`, em `tmpfs`), o
WAV da resposta é tocado a partir de `/run/voice` (também `tmpfs`) e é apagado
logo em seguida — nada é gravado no disco. Enquanto o `voice-loop` conversa
com o Hub e toca a resposta, o `wake-word` espera o marcador
`/run/voice/request` e reinicia a captura depois, para não ouvir a própria
resposta do alto-falante.

**Janela de conversa contínua:** o gatilho “james” abre uma conversa; depois de
cada resposta falada, o `wake-word` volta a escutar sozinho (sem palavra-gatilho)
até `silence_timeout_s` (padrão 60 s) de silêncio ou uma frase de despedida.
Todos os turnos entram na **mesma janela do Hub**, então o assistente lembra o
que foi dito (ex.: “Meu nome é Charles” → “Qual é o meu nome?” → “Seu nome é
Charles”). Detalhes e configuração em “Janela de conversa contínua” abaixo.

### O que instalar (uma vez)

1. **Pacote Python `sherpa-onnx`** — usado pelo `scripts/stt_server.py`. A
   imagem Ubuntu nova já o traz (o build instala `kokoro-onnx` e `sherpa-onnx`).
   Numa máquina com imagem anterior:

   ```bash
   sudo pip3 install --break-system-packages sherpa-onnx
   # offline: baixe o wheel em outro PC e use
   # sudo pip3 install --break-system-packages --no-index --find-links /caminho/dos/wheels sherpa-onnx
   ```

2. **Modelo Whisper** em `/models/whisper`: o `sherpa-onnx-whisper-base` do
   projeto `k2-fsa/sherpa-onnx`. O pacote oficial tem ~208 MB e traz `fp32` e
   `int8`; use os `int8` (mais rápidos na CPU):
   `base-encoder.int8.onnx`, `base-decoder.int8.onnx`, `base-tokens.txt`.

   ```bash
   # na máquina (com internet) — ou baixe em outro PC e envie por scp
   sudo apt-get update
   sudo apt-get install -y --no-install-recommends bzip2
   mkdir -p /tmp/whisper && cd /tmp/whisper
   curl -fL -o sherpa-onnx-whisper-base.tar.bz2 \
     https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-whisper-base.tar.bz2
   tar -xjf sherpa-onnx-whisper-base.tar.bz2
   sudo mkdir -p /models/whisper
   sudo cp sherpa-onnx-whisper-base/base-encoder.int8.onnx \
           sherpa-onnx-whisper-base/base-decoder.int8.onnx \
           sherpa-onnx-whisper-base/base-tokens.txt /models/whisper/
   sudo chown -R root:hub /models/whisper && sudo chmod -R g+rX /models/whisper
   ```

   Sem `bzip2`, o Python resolve (o `tarfile` da biblioteca padrão lê `.bz2`):

   ```bash
   python3 -c "import tarfile; tarfile.open('sherpa-onnx-whisper-base.tar.bz2').extractall('.')"
   ```

   Se quiser mais precisão em português, use o `sherpa-onnx-whisper-small`
   (download ~640 MB) com os mesmos nomes `*-encoder*.onnx`, `*-decoder*.onnx`
   e `*tokens.txt` em `/models/whisper`; o `stt_server.py` procura os arquivos
   pelo padrão e prefere `.int8.onnx`.

3. **Serviços** `whisper-stt.service` e `voice-loop.service` (unidades do
   repositório, copiadas para `/etc/systemd/system`):

   ```bash
   sudo cp /opt/james-assistant/systemd/whisper-stt.service \
           /opt/james-assistant/systemd/voice-loop.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now whisper-stt.service voice-loop.service
   ```

4. **Configuração**: `/config/models.json` com a entrada `kokoro` (`role: tts`,
   seção 9), `/config/devices.json` com o aparelho `local`, e
   `/config/voice.yaml` (copiado de `config/voice.example.yaml`). Instalações
   novas já nascem assim; numa instalação existente veja os itens a seguir.

### Aparelho `local` e `voice.yaml`

O `voice-loop` não fala com o Hub com uma chave solta: ele usa um **aparelho**
do `devices.json` (como qualquer outro cliente), para herdar a autenticação
`X-API-Key`, a janela de conversa e o histórico. O aparelho é o `local`:

```json
{
  "device_id": "local",
  "display_name": "Painel local (microfone e alto-falante)",
  "api_key": "COLE_A_CHAVE_GERADA",
  "enabled": true,
  "greeting_enabled": false,
  "playful_enabled": false,
  "output_type": "alsa",
  "output_target": "plughw:0,0"
}
```

- **A chave nunca vai para o repositório nem para o tutorial.** Ela é gerada no
  instalador (fica em `/root/james-credentials.txt` e na aba **Aparelhos** para
  o admin) ou criada pelo painel em **Aparelhos** → adicionar (tipo de saída
  `alsa`, destino `plughw:0,0`). O `install.sh` cria o aparelho `local` se ele
  não existir; numa instalação antiga, crie pelo painel ou copie o bloco acima
  com uma chave própria.
- `output_type: "alsa"` + `output_target: "plughw:0,0"` é a saída direta do
  ALSA. Funciona em máquina sem PipeWire (é o caso desta imagem Ubuntu).
- `output_type: "pipewire_sink"` + `output_target: "<nome do sink>"` é para
  quem tem PipeWire instalado (veja “Placas-mãe diferentes” abaixo).
- `/config/voice.yaml` só precisa de `device_id: "local"`; opcionalmente
  `output_device: "plughw:C,D"` e `output_backend: "auto" | "alsa" | "pipewire"`
  forçam a saída sem mexer no aparelho. `james-voice --check` valida tudo:

  ```bash
  sudo -u hub james-voice --check
  # INFO voice_loop: aparelho: local (...)
  # INFO voice_loop: saida de audio: alsa -> plughw:0,0 (configurado)
  # INFO voice_loop: configuracao valida (--check)
  ```

### Placas-mãe e chips de áudio diferentes (ALSA × PipeWire)

**O Hub não toca áudio**: ele devolve o WAV para o cliente. Num ESP32 o cliente
é o firmware; num alto-falante PipeWire é o `pw-play`; na própria máquina é o
`voice-loop.service` com `aplay`. Por isso os nomes de saída do **template**
`devices.example.json` — `alsa_output.usb-dac-sala` (sala) e
`bluez_sink.00_11_22_33_44_55.a2dp_sink` (quarto) — são **exemplos fictícios**:
eles só existem se você tiver aquele DAC USB ou aquele Bluetooth pareado. Numa
máquina só com áudio onboard (PCH/Realtek) esses sinks não existem, e o
`local` com `alsa` + `plughw:0,0` é o destino certo.

Cada placa-mãe/chip (`Realtek ALC662`, `ALC892`, `ALC897`, codecs USB,
Bluetooth...) expõe um número de placa (`card`) e de dispositivo (`device`)
diferente, e controles de mixer com nomes diferentes. Descubra na sua máquina:

```bash
cat /proc/asound/cards       # ex.: 0 [PCH]: HDA-Intel - HDA Intel PCH
aplay -l                     # saídas: card 0: ... device 0: ALC662 rev1 Analog
arecord -l                   # entradas: card 0: ... device 0 (e às vezes device 2 Alt)
amixer -c 0 scontrols        # os nomes dos controles (variam por codec)
```

- No exemplo desta máquina (`HDA Intel PCH`, `ALC662 rev1`): placa 0,
  dispositivo 0 → `plughw:0,0` (a mesma `plughw:0,0` serve para tocar e
  gravar). O `plughw` deixa o ALSA converter canais/taxa; evite `hw:0,0` para
  não falhar com “Channels count non available”.
- Outra máquina pode ter a placa onboard como `card 0` e um headset USB como
  `card 1` → `plughw:1,0`. Saídas HDMI aparecem como `device 3` e
  normalmente são mudas.
- O microfone usado pelo detector fica em `/config/wake_word.yaml`, campo
  `device:` (vazio = primeiro `/dev/snd/pcmC*D*c`). Se a máquina tiver mais de
  uma entrada, rode `arecord -l` e ponha `device: "plughw:C,D"` da entrada certa.

Teste a saída **sem o assistente** (não precisa do Hub):

```bash
sudo systemctl stop voice-loop.service wake-word.service   # libera a placa
speaker-test -D plughw:0,0 -c 2 -t sine -f 440 -l 1        # ou aplay -D plughw:0,0 /usr/share/sounds/alsa/Front_Center.wav
sudo systemctl start wake-word.service voice-loop.service
```

Ajuste o aparelho no painel (**Aparelhos** → `local`):

| Situação | `output_type` | `output_target` |
|---|---|---|
| ALSA direto, sem PipeWire (esta imagem) | `alsa` | `plughw:0,0` (ou o `C,D` do `aplay -l`) |
| PipeWire/PulseAudio instalado | `pipewire_sink` | nome do sink (`pactl list short sinks` / `wpctl status`) |
| Destino de exemplo que não existe / errado | — | o `voice-loop` avisa e tenta o primeiro dispositivo de `aplay -l` |

O fallback do ALSA não adivinha se há HDMI e analogico ao mesmo tempo: se o som
sair no lugar errado, troque `output_target` para o `plughw:C,D` correto. Se o
alvo configurado falhar (por exemplo `plughw:9,9`), o `voice-loop` registra
“saida alsa ... falhou” e tenta o primeiro dispositivo detectado em `aplay -l`.

Em máquinas com PipeWire (não é o padrão desta imagem), o `voice-loop` usa
`pw-play --target <sink>` quando `pw-play` existe e o alvo parece um sink
(`alsa_output.pci-...analog-stereo`, `bluez_sink...`); sem `pw-play` ou com o
sink errado, cai para `aplay` com aviso. Para instalar o PipeWire no Ubuntu:
`sudo apt-get install -y pipewire pipewire-pulse wireplumber pipewire-alsa` e
faça login/relogin para o daemon de usuário subir; confirme os nomes com
`pactl list short sinks`.

### Conferir STT e o caminho de áudio do Hub

```bash
systemctl is-active whisper-stt.service voice-loop.service
curl -s http://127.0.0.1:8083/health
curl -s http://127.0.0.1:8080/v1/health
```

Esperado no STT:

```json
{"ok": true, "engine": "sherpa-onnx-whisper", "model_dir": "/models/whisper",
 "language": "pt", "detail": ""}
```

Teste a transcrição e o `/v1/ask` com áudio sem falar no microfone. Gere um
comando com o próprio Kokoro e envie ao Hub com a chave do aparelho `local`:

```bash
KEY=COLE_A_CHAVE_DO_LOCAL
curl -s -X POST http://127.0.0.1:8880/v1/synthesize \
  -H "Content-Type: application/json" \
  -d '{"text":"Que horas são agora?","voice":"pf_dora","lang":"pt-br"}' \
  -o /tmp/cmd.wav
python3 - "$KEY" <<'PY'
import base64, json, sys, urllib.request
key = sys.argv[1]
audio = base64.b64encode(open("/tmp/cmd.wav", "rb").read()).decode()
corpo = {"input_mode": "audio", "input_audio_b64": audio,
         "response_mode": "audio"}
req = urllib.request.Request(
    "http://127.0.0.1:8080/v1/ask", data=json.dumps(corpo).encode(),
    headers={"Content-Type": "application/json", "X-API-Key": key})
dados = json.loads(urllib.request.urlopen(req, timeout=180).read())
print("texto:", dados.get("response_text"))
print("audio:", len(dados.get("response_audio_b64") or ""), "bytes base64")
PY
```

Esperado: `texto: ...` e `audio: > 0` (o WAV da resposta em base64). Se o áudio
vier `0`, falta a entrada `role: tts` no `models.json` (seção 9) ou o Kokoro
caiu; se der `503`, o `whisper-stt` não está de pé ou o modelo não está em
`/models/whisper`.

### Testar o ciclo completo

O fluxo normal é falar: diga **“James”** e, em seguida (sem esperar bipe — não
há chime antes da resposta neste loop local), o comando, por exemplo **“que
horas são agora?”**. O `wake-word` captura o primeiro comando por até 5 s de
espera pela fala + 1 s de silêncio no final (limites em `/config/wake_word.yaml`:
`command_capture`, `command_lead_s`, `command_silence_s`, `command_max_s`).
Depois da resposta, **não é preciso repetir “James”**: fale a próxima frase e
ele escuta sozinho (veja “Janela de conversa contínua” abaixo). Para encerrar,
diga **“tchau”**, **“pode parar”** ou **“obrigado, era isso”** — ou fique em
silêncio por `silence_timeout_s` (60 s por padrão).

Acompanhe os dois lados em terminais separados:

```bash
sudo journalctl -u wake-word.service -f
sudo journalctl -u voice-loop.service -f
```

O que aparece quando funciona (primeiro turno + continuação + despedida):

```
sherpa_wake: palavra-gatilho detectada ('james'); capturando o comando
sherpa_wake: comando capturado: 2.10 s -> /run/wake-word/command-179....wav
sherpa_wake: palavra-gatilho detectada ('james')
voice_loop: comando de 80044 bytes (local, conversa=start); perguntando ao Hub
voice_loop: resposta falada em 9331 ms (206252 bytes de audio)
sherpa_wake: janela de conversa aberta: sem palavra-gatilho por ate' 60 s de silencio
sherpa_wake: comando da janela capturado: 2.40 s -> /run/wake-word/command-179....wav
voice_loop: comando de 76844 bytes (local, conversa=continue); perguntando ao Hub
voice_loop: resposta falada em 4021 ms (77228 bytes de audio)
sherpa_wake: comando da janela capturado: 1.70 s -> /run/wake-word/command-179....wav
voice_loop: comando de 54444 bytes (local, conversa=continue); perguntando ao Hub
voice_loop: conversa encerrada por palavra de despedida
sherpa_wake: conversa encerrada por palavra de despedida (6.0 s)
```

O Hub registra a mesma janela com os turnos (`turnos=3`) e o fechamento por
`motivo=goodbye`:

```
hub.window: janela w_..._local___anon__ encerrando (motivo=goodbye, turnos=3)
```

Se quiser testar o `voice-loop` sem dizer nada, publique um evento no FIFO com
um WAV pronto (rode como `hub`):

```bash
sudo -u hub cp /tmp/cmd.wav /run/wake-word/command-test.wav
sudo -u hub python3 - <<'PY'
import json, os, time
evento = {"event": "wake_word", "word": "james", "detected": "james",
          "ts": time.time(), "source": "teste", "conversation": "start",
          "audio_path": "/run/wake-word/command-test.wav",
          "audio_format": "wav", "sample_rate": 16000}
fd = os.open("/run/wake-word/event.pipe", os.O_WRONLY | os.O_NONBLOCK)
os.write(fd, (json.dumps(evento) + "\n").encode())
os.close(fd)
PY
```

Em seguida `sudo journalctl -u voice-loop.service -n 5 --no-pager` deve mostrar
“comando de ... (local, conversa=start); perguntando ao Hub” e “resposta falada
...”.

### Como o `wake-word` captura o comando (sem conflito de microfone)

Sem PipeWire, só um processo pode abrir `plughw:0,0` de captura por vez. Por
isso é o **próprio `wake-word.service`** que, depois de detectar a palavra,
continua lendo o mesmo `arecord` por alguns segundos (`capture_command_audio`
em `scripts/sherpa_wake.py`):

- espera a fala começar por até `command_lead_s` (5 s) — se você disser
  “James”, pausar e só depois falar o comando, ele continua esperando;
- guarda 0,2 s de pré-roll para não cortar a primeira sílaba;
- encerra após `command_silence_s` (1 s) de silêncio ou em `command_max_s`
  (12 s) **de gravação** — `command_max_s` não limita a espera pela fala;
- rabichos/estalos curtos (< 0,25 s) são descartados e a espera continua;
- grava o WAV em `/run/wake-word/command-*.wav` (RAM) e publica no FIFO com
  `"audio_path"` (o primeiro comando sai com `"conversation": "start"`);
- espera o marcador `/run/voice/request` sumir (o `voice-loop` terminou de
  tocar a resposta) e **reinicia o `arecord`** para não capturar o próprio
  áudio do alto-falante.

Se o `voice-loop.service` não estiver ativo (`/run/voice/ready` não existe), o
`wake-word` apenas detecta e publica o evento como antes (sem capturar comando).

### Janela de conversa contínua (sem repetir “James”)

Com `conversation_window: true` (padrão no `/config/wake_word.yaml`), a
palavra-gatilho **abre uma conversa**; depois da resposta, o detector escuta o
próximo comando sozinho:

1. Você diz “James” + o primeiro comando. O `voice-loop` manda
   `conversation=start` e `new_window=true` ao Hub (abre uma janela nova).
2. O assistente responde; o `wake-word` espera a resposta terminar
   (`/run/voice/request`), reinicia o `arecord` e entra em modo janela.
3. Cada novo comando é capturado **sem palavra-gatilho** (`lead` de até
   `silence_timeout_s` pela fala) e enviado com `conversation=continue`, sem
   `new_window` — todos os turnos ficam na **mesma janela do Hub**, com
   histórico (por isso perguntas de acompanhamento funcionam).
4. A janela fecha de duas formas:
   - **silêncio:** passa `silence_timeout_s` (padrão 60 s) sem fala depois de
     uma resposta — log `janela de conversa encerrada por silencio`;
   - **despedida:** você diz uma das `goodbye_words` (`tchau`, `pode parar`,
     `obrigado, era isso`). O Hub responde, fecha a janela
     (`window_closed: true` no `/v1/ask`), o `voice-loop` cria o marcador
     `/run/voice/close` e o `wake-word` volta a exigir “James”.
5. Se `conversation_window: false`, o comportamento antigo volta: cada comando
   precisa da palavra-gatilho.

Configuração em `/config/wake_word.yaml`:

```yaml
conversation_window: true   # false volta a exigir "james" a cada comando
silence_timeout_s: 60       # silencio (s) que encerra a janela apos cada resposta
goodbye_words:              # frases que encerram a conversa na hora
  - "tchau"
  - "pode parar"
  - "obrigado, era isso"
```

- `silence_timeout_s` aceita de 1 a 600 s; é também o `window_ttl_s` enviado ao
  Hub e o tempo de espera por fala em cada turno da janela. O primeiro comando
  depois de “James” continua usando `command_lead_s` (5 s).
- `goodbye_words` é lido pelo **Hub** no mesmo arquivo `/config/wake_word.yaml`
  (comparação sem acento, sem caixa e sem pontuação: “Tchau!” conta). Depois de
  alterar as frases, reinicie `hub.service`; para `conversation_window` e
  `silence_timeout_s`, reinicie `wake-word.service`.
- A janela vale por aparelho: o aparelho `local` (voice-loop) e os demais
  clientes seguem as mesmas regras, cada um na sua janela.

Teste rápido sem microfone (sintetizando as falas com o Kokoro): reinicie o
`wake-word` com um `wake_word.yaml` de teste com `silence_timeout_s: 5` e
alimente um `arecord` falso com “james + comando” no primeiro turno e silêncio
no segundo; em ~5 s depois da resposta o log mostra `janela de conversa
encerrada por silencio (5 s sem fala)` e o `arecord` é reiniciado no modo
detector.

---

## 12. Os serviços (systemd)

| Serviço | O que é | Porta |
|---|---|---|
| `hub.service` | API dos aparelhos | `8080` + `5001` (socket) |
| `admin.service` | painel web | `8090` |
| `llama-server@0.service` | o modelo de linguagem | `8081` (só loopback) |
| `wake-word.service` | detector de palavra-gatilho + captura do comando | — |
| `whisper-stt.service` | transcrição do comando falado (Whisper/sherpa-onnx) | `8083` (só loopback) |
| `voice-loop.service` | conversa por voz local (FIFO → Hub → alto-falante) | — |
| `kokoro.service` | a voz | `8880` (só loopback) |
| `prerender-greetings.service` | gera os WAVs das saudações (one-shot) | — |
| `james-hub.target` | agrupa e inicia tudo no boot | — |

### Ver o estado de todos

```bash
systemctl is-active hub.service admin.service llama-server@0.service wake-word.service \
  whisper-stt.service voice-loop.service kokoro.service james-hub.target
```

Todos precisam responder `active`. Para ver tudo de uma vez:

```bash
systemctl status james-hub.target --no-pager
```

### O que sobe no boot

```bash
systemctl is-enabled james-hub.target
```

`james-hub.target` precisa dizer `enabled`: é ele que puxa `hub.service`,
`admin.service` e companhia (`Wants=`). Por isso `hub.service` e `admin.service`
podem aparecer como `disabled` em `systemctl is-enabled` e ainda assim subir
normalmente no boot — quem está habilitado é o target. Já `llama-server@0`,
`kokoro`, `wake-word`, `whisper-stt` e `voice-loop` são habilitados dentro do
target (`systemctl enable --now ...`). O `whisper-stt.service` tem
`ExecCondition`: sem encoder do Whisper em `/models/whisper` ele é pulado
(skip), sem marcar falha no boot; com o modelo ele sobe junto.

Se o target não estiver habilitado:

```bash
sudo systemctl enable --now james-hub.target
```

### Ligar, desligar, reiniciar

```bash
sudo systemctl restart hub.service
sudo systemctl restart llama-server@0.service
sudo systemctl restart wake-word.service
sudo systemctl restart whisper-stt.service
sudo systemctl restart voice-loop.service
sudo systemctl restart kokoro.service
```

### Ver as portas abertas

A imagem Ubuntu pode não ter `ss`/`iproute2` (imagens novas já vêm com
`iproute2`). Sem ele, use Python:

```bash
python3 - <<'PY'
import socket
for port in (8080, 8090, 8081, 5001, 8083, 8880):
    s = socket.socket(); s.settimeout(0.5)
    try:
        s.connect(("127.0.0.1", port)); print(port, "aberta")
    except OSError:
        print(port, "fechada")
    finally:
        s.close()
PY
```

Esperado: 8080 (Hub), 8090 (painel), 8081 (llama-server, loopback), 5001
(socket), 8083 (Whisper STT, loopback), 8880 (Kokoro, loopback) abertas. Se
tiver `ss`: `sudo ss -ltnp | grep -E ':(8080|8090|8081|5001|8083|8880) '`.

### Ler os logs

```bash
sudo journalctl -u hub.service -n 30 --no-pager
sudo journalctl -u llama-server@0.service -n 30 --no-pager
sudo journalctl -u wake-word.service -n 30 --no-pager
sudo journalctl -u whisper-stt.service -n 30 --no-pager
sudo journalctl -u voice-loop.service -n 30 --no-pager
sudo journalctl -u hub.service -f            # acompanhar ao vivo (Ctrl+C sai)
```

`journalctl` sem `sudo` mostra "No journal files were opened due to insufficient
permissions" para o usuário `hub` — use `sudo`.

---

## 13. A API (para aparelhos)

Toda requisição exige `X-API-Key`. Cada chave mapeia para um `device_id` e um
canal de áudio de volta.

### Portas

| Porta | Transporte | Para quem |
|---|---|---|
| `8080` | HTTP | o caminho normal |
| `5001` | socket TCP (linha JSON) | satélites sem pilha HTTP |

### Abrir a base da URL

```
http://192.168.1.3:8080/         → índice em JSON com todas as rotas
http://192.168.1.3:8080/v1       → o mesmo índice
```

### Perguntar por HTTP

```bash
curl -s -X POST http://192.168.1.3:8080/v1/ask \
  -H "X-API-Key: COLE_A_CHAVE" \
  -H "Content-Type: application/json" \
  -d '{"input_mode":"text","input_text":"quanto é 2+2?"}'
```

```json
{"ok": true, "window_id": "w_...", "turn_num": 1,
 "input_text": "quanto é 2+2?",
 "response_text": "4", "response_audio_b64": null,
 "window_closed": false,
 "latency_ms": 1355, "model": "assistente-principal"}
```

`input_text` traz o texto transcrito (ou o próprio texto enviado) e
`window_closed` vem `true` quando a frase era uma `goodbye_words` e o Hub fechou
a janela (é o que o `voice-loop` usa para parar de escutar a conversa). O corpo
aceita ainda `"new_window": true` (encerra a janela anterior do aparelho e abre
outra) e `"window_ttl_s"` (segundos, padrão 60).

Para resposta também em áudio, acrescente `"response_mode": "audio_stream"` (ou
`"audio"`) no corpo — o WAV volta em base64 no campo `response_audio_b64`.
Isso exige a entrada `kokoro` (`role: tts`) no `models.json` (seção 9); sem ela
o campo vem `null` e o log avisa `response_mode=audio sem modelo 'tts'`.

**Entrada por voz (áudio):** use `"input_mode": "audio"` com um WAV (ou PCM
s16le 16 kHz mono) em base64 em `"input_audio_b64"`. O Hub chama o
`whisper-stt.service` (`/v1/audio/transcriptions`) para transcrever, responde e
pode devolver o áudio da resposta:

```bash
KEY=COLE_A_CHAVE
python3 - "$KEY" <<'PY'
import base64, json, sys, urllib.request
key = sys.argv[1]
audio = base64.b64encode(open("/tmp/cmd.wav", "rb").read()).decode()
corpo = {"input_mode": "audio", "input_audio_b64": audio,
         "response_mode": "audio_stream"}
req = urllib.request.Request(
    "http://192.168.1.3:8080/v1/ask", data=json.dumps(corpo).encode(),
    headers={"Content-Type": "application/json", "X-API-Key": key})
dados = json.loads(urllib.request.urlopen(req, timeout=180).read())
print({k: (len(v) if k == "response_audio_b64" and v else v)
       for k, v in dados.items()})
PY
```

Sem o `whisper-stt` ativo (ou sem o modelo em `/models/whisper`), um pedido com
`input_mode: audio` responde `503` com mensagem de modelo indisponível. O
`config/models.json` precisa ter a entrada `whisper-stt` (`role: stt`, porta
8083) — os exemplos atuais já a trazem.

### Saudação e bipe (WAV)

```bash
# saudação do aparelho (device_id obrigatório na query)
curl -s -o /tmp/saudacao.wav -H "X-API-Key: COLE_A_CHAVE" \
  "http://192.168.1.3:8080/v1/greeting?device_id=sala"

# bipe de confirmação
curl -s -o /tmp/chime.wav -H "X-API-Key: COLE_A_CHAVE" \
  "http://192.168.1.3:8080/v1/chime"
```

`/v1/greeting` devolve `200 audio/wav`, ou `204` (sem saudação para o aparelho),
ou `400` se faltou `device_id`. `/v1/chime` devolve `200 audio/wav` ou `204`.

### Perguntar pelo socket (porta 5001)

Uma linha JSON de cada vez — para ESP32, `nc`, script de teste:

```bash
printf '{"api_key":"COLE_A_CHAVE","path":"/v1/health"}\n' | nc 192.168.1.3 5001
```

Rotas idênticas às do HTTP: `/v1/health`, `/v1/version` e `/v1/models` são
públicas; `/v1/ask` e `/v1/forget` exigem a chave. Áudio (`/v1/greeting`,
`/v1/chime`) só existe no HTTP, porque é stream WAV.

### Gerenciar as chaves

```bash
python3 -c "
import json
for d in json.load(open('/config/devices.json'))['devices']:
    print(d['device_id'], '->', d.get('api_key'))
"
```

Ou pelo painel, aba **Aparelhos**.

---

## 14. Consultas na internet (opcional, desligado)

O projeto é 100% offline. Existe uma opção para clima, cotação, verbetes e
**obras literárias** (Biblioteca Nacional e outras fontes de domínio público) —
**desligada por padrão**. A imagem já traz `/config/internet.yaml` com tudo
comentado (`enabled: false`); enquanto não ligar, nenhuma conexão sai.

### Pelo painel: ligar/desligar a busca (admin)

No painel, aba **Sistema** → cartão **Busca pela internet**:

- o cartão mostra o estado atual (**Ligada** / **Desligada**) e o botão
  **Ativar busca pela internet** / **Desativar busca pela internet** grava
  `enabled: true` ou `false` em `/config/internet.yaml`;
- **vale na hora, sem reiniciar o Hub**: o Hub lê esse arquivo a cada pedido
  (com a busca desligada ele também deixa de ensinar a ferramenta `BUSCAR` ao
  modelo, e o `/v1/health` passa a mostrar `"internet": {"enabled": false}`);
- o resto do arquivo é preservado: `providers`, `default_city`, `timeout_s` e
  os comentários continuam como estavam — só a linha `enabled:` muda;
- se o `internet.yaml` estiver com YAML inválido (o Hub registra
  `internet.yaml ilegivel` e o trata como desligado), o cartão avisa e o botão
  regrava uma configuração mínima válida;
- o cartão é **só do perfil administrador** (`admin`): o morador não mexe em
  ajustes de rede, como nas demais configurações do servidor.

Pelo terminal (alternativa ao painel):

```bash
sudo nano /config/internet.yaml
# descomente enabled: true e default_city
sudo systemctl restart hub.service    # aqui o restart não é obrigatório, mas garante
```

Exemplo de `/config/internet.yaml` ligado (só o que quiser fica `true`):

```yaml
enabled: true
default_city: "Rio de Janeiro"
timeout_s: 4
providers:
  clima: true
  cambio: true
  wikipedia: true
  literatura: true            # buscas de livros, autores, poemas...
  biblioteca_nacional: true   # portal gov.br/bn (Fundação Biblioteca Nacional)
  wikisource: true            # pt.wikisource.org
  gutenberg: true             # Project Gutenberg
  openlibrary: true           # Open Library
  internet_archive: true      # Internet Archive
```

> A indentação importa: `providers:` precisa ficar **sem** `#` e os itens
> abaixo com dois espaços. Um `#providers:` comentado com os itens soltos
> abaixo dá `internet.yaml ilegivel (linha N: indentacao inesperada)` no log do
> Hub e desliga as consultas externas.
>
> `literatura: false` desliga a busca literária inteira; as chaves de fonte
> (`biblioteca_nacional`, `wikisource`, `gutenberg`, `openlibrary`,
> `internet_archive`) desligam só aquela fonte.

Só o **termo da consulta** sai (a cidade, a moeda, o nome do livro ou autor,
`"Dom Casmurro"`...). Nunca histórico, aparelho ou `/memoria`. Para desligar:
volte para `enabled: false` (ou remova o arquivo) e reinicie.

### Obras literárias: o que dá para perguntar

Com `literatura: true`, perguntas como as abaixo consultam as fontes literárias
públicas em paralelo e devolvem ao modelo um bloco com título, autor, ano e
link de cada resultado (o modelo responde usando esse contexto):

- **“quem escreveu Dom Casmurro?”** → `literatura` (Biblioteca Nacional,
  Wikisource, Project Gutenberg, Open Library, Internet Archive);
- **“resumo do livro O Cortiço”**, **“qual o autor de Memórias Póstumas de Brás
  Cubas?”**, **“me fale sobre a obra Grande Sertão: Veredas”**;
- **“procure o livro A Moreninha na Biblioteca Nacional”** — quando você cita
  uma fonte (“Biblioteca Nacional”, “Gutenberg”, “Wikisource”, “Open Library”,
  “Internet Archive”), ela vira a primeira do bloco;
- **“quem foi Machado de Assis?”** continua indo para a Wikipédia (pergunta
  biográfica sem pista de obra); **“pesquise sobre a Proclamação da República”**
  também.

Fontes usadas (todas públicas, sem cadastro/cuota/telemetria):

| Fonte | Como é consultada | O que traz |
|---|---|---|
| **Biblioteca Nacional** (`gov.br/bn`) | API REST pública do portal (`/bn/++api++/@search`) | notícias, publicações, páginas e acervo do portal da FBN. O catálogo próprio `acervo.bn.gov.br`/`bndigital.bn.gov.br` fica atrás de Cloudflare e responde 403 a clientes HTTP, por isso não é usado diretamente |
| **Wikisource** (`pt.wikisource.org`) | API MediaWiki + resumo da página | textos de domínio público em português (Machado de Assis, Aluísio Azevedo...) |
| **Project Gutenberg** (`www.gutenberg.org`) | busca do catálogo (HTML) | livros de domínio público em vários idiomas, com número do eBook |
| **Open Library** (`openlibrary.org`) | API JSON de busca | metadados de livros (título, autor, primeiro ano) |
| **Internet Archive** (`archive.org`) | API JSON (`advancedsearch`) | textos digitalizados e identificador do item |

Cada fonte tem o seu próprio timeout; a que falhar ou demorar demais fica de
fora e as outras ainda aparecem. Se todas falharem (ex.: internet caiu), o
`/v1/ask` segue respondendo só com o conhecimento do modelo e um aviso
`consulta externa literatura indisponivel` fica no log (sem o texto da
consulta). Algo fora do ar não é repetido por 5 minutos (`internet-cache.json`).

No log do Hub aparece só a fonte e o tempo, nunca o texto:

```
hub.web: consulta externa literatura via gov.br/bn, pt.wikisource.org, gutenberg.org em 2841 ms
```

### Como a IA usa a consulta: a ferramenta `BUSCAR`

Ligado o `internet.yaml`, o Hub ensina ao modelo uma ferramenta chamada
**BUSCAR**. Quando o pedido não tem uma palavra-chave que a detecção automática
reconheça (ex.: *"ache os documentos sobre a luta Brasil–Paraguai"*, *"me fale
sobre a obra X"*), o modelo responde apenas:

```
[[BUSCAR: termo curto da busca]]
```

O Hub intercepta essa linha, executa a busca **nos provedores fixos** do
`internet.yaml` (Wikipédia + fontes literárias; ou clima/câmbio se o termo pedir),
devolve o bloco `CONTEXTO EXTERNO` ao modelo e pede a resposta final. Se a busca
não achar nada, o Hub avisa o modelo (`BUSCA SEM RESULTADO`) e ele deve dizer
que **não encontrou** — sem inventar títulos, autores ou links. A diretiva
`[[BUSCAR: ...]]` nunca chega ao cliente.

- O modelo escolhe só o **termo** (2 a 6 palavras); o endereço/provedor continua
  vindo do código — o modelo nunca escolhe URL.
- São aceitas até 2 rodadas de busca por pergunta.
- Sem internet (`enabled: false` ou sem o arquivo), o system prompt diz
  explicitamente que o assistente não tem acesso à internet, para ele não
  "fingir" que pesquisou.
- Pedidos com texto colado muito longo (mais de 240 caracteres) não disparam a
  detecção automática; o modelo ainda pode pedir uma busca curta com `BUSCAR`.

No log do Hub:

```
hub.web: busca externa via pt.wikipedia.org, pt.wikisource.org em 1013 ms
hub.api: ferramenta BUSCAR executada (com resultado)     # ou (sem resultado)
```

> Em modelos com raciocínio (ex.: Qwen4 sem `-rea off`), cada rodada de busca
> soma uma chamada ao modelo — em CPU a resposta pode levar mais de um minuto.
> O limite de tokens do chat (`low`) também vale para a resposta final.

Estado atual, sem abrir arquivo:

```bash
curl -s http://127.0.0.1:8080/v1/health | python3 -m json.tool | grep -A 2 internet
```

---

## 15. Problemas comuns

### `james-install-to-disk: nao consegui descobrir de qual disco este sistema esta' rodando`

Você está rodando o instalador **fora** do sistema live — num sistema já
instalado ou num pendrive que não é a imagem Ubuntu. Ele precisa ser executado
com o sistema live bootado (seção 4), então:

```bash
cat /proc/cmdline          # tem boot=casper -> é o live
ls /rofs /cdrom            # existem -> é o live
```

### O instalador lista o pendrive como destino, mas não o HD

Todos os discos aparecem em `--list`. O pendrive aparece marcado com `<- midia
ao vivo (nao usar)`; escolha outro. O script recusa o disco em uso mesmo que
você insista.

### Depois de instalar, a máquina ainda sobe a imagem antiga

1. Desligue, **remova o pendrive**, ligue de novo.
2. Se o firmware for UEFI, a entrada de boot do disco pode não ser a primeira —
   entre no menu de boot (F12/F11/F9) e escolha o SSD/HD.
3. Se for BIOS antigo, ative o modo Legacy/CSM.

O instalador registra uma entrada UEFI `James-assistant` apontando para o
`BOOTX64.EFI` do SSD e a coloca em primeiro lugar; entradas antigas com o mesmo
rótulo (inclusive as inválidas apontando para `VenHw`) são removidas. Se o menu
do firmware ainda mostrar uma entrada velha, apague-a manualmente.

### A instalação terminou mas o boot parou em "grub rescue>"

O pendrive ou o disco previamente tinham outra tabela de partição e a BIOS
ainda aponta para a antiga. Entre no firmware, apague a entrada antiga de boot
e reboote pelo disco instalado. O script relê a tabela (`blockdev --rereadpt`) e
recria os nós de partição, mas não mexe em NVRAM do firmware.

### `casper-md5check.service` em failed (imagens antigas)

Instalações feitas antes da correção copiavam a unit do live para o disco, onde
ela não tem ISO para conferir. Mascare no SSD:

```bash
sudo rm -f /etc/systemd/system/multi-user.target.wants/casper-md5check.service
sudo ln -sf /dev/null /etc/systemd/system/casper-md5check.service
sudo systemctl daemon-reload
```

### O Hub não responde

```bash
systemctl status hub.service --no-pager
sudo journalctl -u hub.service -n 40 --no-pager
sudo systemctl restart hub.service
```

### `"available": false` no `/v1/health`

O `llama-server` não está de pé ou ainda está carregando o modelo.

```bash
systemctl status llama-server@0.service --no-pager
sudo journalctl -u llama-server@0.service -n 40 --no-pager
```

Se disser "model file not found", o `.gguf` não está em `/models` ou tem nome
diferente do que `models.json` espera (seção 6). Na imagem cpu-only os avisos
`no usable GPU found` e `split mode has no effect` são normais. O
`whisper-stt` aparecer como `available: false` é normal se você usa só texto;
para conversar por voz é preciso instalar o modelo e o `whisper-stt.service`
(seção 11).

### `503 modelo indisponível` no `/v1/ask`

Mesma causa: o modelo não carregou ainda (espera ~15–40 s) ou falhou.

### `sudo james-install-component --component model` não acha o arquivo

Ele procura em `/models` o nome exato que `/config/models.json` declara
(seção 6). Confira com o comando de `python3` da seção 6, ou passe o caminho:
`sudo james-install-component --component model --bundle /caminho/modelo.gguf`.

### `sudo james-install-component --component kokoro` diz que faltam os modelos

Os arquivos precisam estar em `/models/kokoro` com os nomes
`kokoro-v1.0.onnx` e `voices-v1.0.bin` (seção 9). O instalador lê o que já está
lá; se você copiou para outro lugar, mova para `/models/kokoro` e rode de novo.

### CPU affinity inválida no boot

Se aparecer `Failed to set up CPU affinity: Invalid argument` e nenhum serviço
subir, o perfil pediu mais núcleos do que a máquina tem:

```bash
cd /opt/james-assistant
sudo python3 -m scripts.apply_affinity --config-dir /config
sudo systemctl restart james-hub.target
```

O `cd /opt/james-assistant` é necessário: o script é um módulo do pacote
`scripts` e fora desse diretório o Python responde `No module named 'scripts'`.
A imagem já remove os drop-ins calculados no host de build, então isso só
acontece se alguém trocar o perfil para um maior do que o hardware.

### O painel abre mas a página demora 5 s

É o primeiro carregamento tentando consultar o catálogo na internet. Do segundo
em diante usa o cache (9 ms).

### `arecord: command not found` ou `arecord: device_list: no soundcards found`

No Ubuntu o áudio vem do `alsa-utils` (seção 10). Em imagens antigas:

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends alsa-utils
arecord -l
```

Se existir um shim antigo musl, remova-o:
`sudo rm -f /usr/local/bin/arecord && sudo rm -rf /usr/local/lib/james-audio`.

### `arecord: audio open error: Device or resource busy`

O `wake-word.service` está usando o microfone. Pare o serviço antes de gravar
manualmente (`sudo systemctl stop wake-word.service`), teste e suba de novo, ou
use o teste sintético com o WAV do Kokoro (seção 11).

### `arecord: set_params: Channels count non available`

A placa só aceita 2 canais e você pediu 1. Use `plughw`:

```bash
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 3 -t wav /tmp/teste.wav
```

### A palavra-gatilho dispara sem parar

Falso positivo do modelo pequeno (seção 10). Com o padrão `james` e
`sensitivity: 0.3` não deveria acontecer; suba para `0.4`–`0.5` em
`/config/wake_word.yaml`, reinicie `wake-word.service` e, se o ambiente for
ruidoso, reduza o ganho de captura (`sudo amixer -c 0 sset Capture 15 && sudo
alsactl store`). Se estiver instalado o `.zip` sintético
`james_kws_assistente.zip`, reinstale o modelo padrão com
`sudo james-install-component --component wakeword`.

### A palavra-gatilho não dispara com a minha voz

1. Confirme a palavra e o limiar: `grep -E '^(word|sensitivity|model_dir):'
   /config/wake_word.yaml` deve mostrar `word: "james"` e `sensitivity: 0.3`.
2. Calibre o microfone frontal (seção 10): `Front Mic Boost` em 1 e `Capture`
   em 20, depois `sudo alsactl store`. Sem o serviço rodando, grave 5 s com
   `arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 5 -t wav /tmp/teste.wav`
   e rode `james-wake-word --input-wav /tmp/teste.wav --sensitivity 0.2` para
   ver se o áudio contém a palavra.

### O `james-wake-word --check-only` ou `--input-wav` dá `PermissionError: /run/wake-word`

Era um bug antigo quando o serviço estava parado. As versões atuais usam
`/var/cache/wake-word` ou `/tmp` como fallback. Se acontecer, atualize o script
(`install_component.py`/`sherpa_wake.py`) ou rode com o serviço ativo.

### Falo “James” e ninguém responde (nem texto, nem voz)

O detector sozinho **não** conversa: ele publica um evento no FIFO
`/run/wake-word/event.pipe`. Quem lê esse FIFO é o `voice-loop.service`
(seção 11), que chama o Hub e toca a resposta. Confira na ordem:

```bash
# 1. os três serviços do ciclo de voz estão de pé?
systemctl is-active wake-word.service whisper-stt.service voice-loop.service

# 2. o voice-loop deixou o marcador ready? (o wake-word só captura comando se existir)
ls -la /run/voice/ready
sudo -u hub james-voice --check

# 3. o STT e o Hub respondem?
curl -s http://127.0.0.1:8083/health
curl -s http://127.0.0.1:8080/v1/health

# 4. o que os logs dizem quando você fala "James" + comando?
sudo journalctl -u wake-word.service -n 30 --no-pager
sudo journalctl -u voice-loop.service -n 30 --no-pager
```

Sinais comuns:

- `palavra-gatilho detectada ('james'); capturando o comando` mas depois
  `nenhum comando falado depois da palavra-gatilho`: o microfone ouviu o
  “James” mas não a fala seguinte (fale mais perto/mais alto, ou o microfone
  mudou de entrada). Veja a calibração de ganho na seção 10.
- `comando capturado: ... -> /run/wake-word/command-*.wav` e depois no
  `voice-loop` `comando de ... perguntando ao Hub` + `resposta falada em ... ms`:
  funcionou; se você não ouviu, o som saiu no dispositivo errado (veja
  “A resposta não sai no alto-falante certo” abaixo).
- `voice loop nao assumiu o comando em 10 s`: o `voice-loop.service` não está
  ativo ou perdeu o FIFO (`systemctl restart voice-loop.service`).
- `voice_loop: evento de palavra-gatilho sem comando capturado; ignorando`: o
  detector publicou um evento sem áudio (você disse só “James” e ficou em
  silêncio, ou a fala ficou abaixo do limiar de captura). Repita dizendo o
  comando em seguida.
- `Hub respondeu 503: modelo indisponível`: veja os itens de `503` abaixo (falta
  o `whisper-stt` ou o `llama-server` ainda está carregando).

Lembre que o loop local **não toca chime antes de ouvir o comando**: fale
“James” e o comando em seguida (pode ser “James, que horas são?” ou “James”,
uma pausa curta e depois “que horas são?” — ele espera até 5 s para a fala
começar).

### Depois da resposta preciso repetir “James” (a conversa não continua)

A janela de conversa contínua depende de três coisas:

1. `conversation_window: true` em `/config/wake_word.yaml` (padrão) e o
   `wake-word.service` reiniciado depois de mudar o arquivo;
2. `silence_timeout_s` maior que o tempo que você leva para responder (padrão
   60 s);
3. `voice-loop.service` ativo (`/run/voice/ready` existe) — sem ele o
   `wake-word` só detecta e grava o primeiro comando.

No log do `wake-word`, depois da primeira resposta deve aparecer
`janela de conversa aberta: sem palavra-gatilho por ate' 60 s de silencio`, e
cada fala seguinte aparece como `comando da janela capturado` (sem nova
detecção de “james”). No `voice-loop`, o primeiro turno é
`conversa=start` e os seguintes `conversa=continue`. No Hub, todos os turnos
saem com o mesmo `window_id` (`janela ... encerrando (... turnos=N)`).

Se o log do `wake-word` mostrar `janela de conversa encerrada por silencio`
logo depois da resposta, o microfone parou de entregar áudio: confira o
`arecord` (mesmo dispositivo/ganho da seção 10) e se `silence_timeout_s` não
está curto demais. Se aparecer `conversa encerrada por palavra de despedida`
sem você ter dito “tchau”, alguma fala/ruído foi transcrita como uma
`goodbye_words` — ajuste a lista no `/config/wake_word.yaml` e reinicie o
`hub.service`.

### O assistente não para de escutar (ou encerra cedo demais)

- Para ele parar sozinho: fique em silêncio por `silence_timeout_s` (padrão
  60 s) ou diga uma `goodbye_words` (`tchau`, `pode parar`, `obrigado, era
  isso`). A resposta à despedida ainda é falada antes de fechar.
- Para encerrar **na hora**, diga apenas a frase de despedida (sem outras
  palavras na mesma fala): a comparação é da frase inteira normalizada, então
  “tchau, tudo bem?” não fecha a janela, mas “Tchau!” fecha.
- Para encerrar mais rápido no silêncio, reduza `silence_timeout_s` (ex.: 15)
  em `/config/wake_word.yaml` e reinicie `wake-word.service`.
- Para desligar a janela de conversa de vez, deixe
  `conversation_window: false` e reinicie `wake-word.service`: volta a exigir
  “James” a cada comando.

### A resposta não sai no alto-falante certo (ou não sai som)

O Hub não toca áudio: o `voice-loop` toca no `output_target` do aparelho
`local` (`/config/devices.json`) ou no `output_device` de `/config/voice.yaml`.
Os nomes `alsa_output.usb-dac-sala` e `bluez_sink...` do arquivo de exemplo
**não existem** numa máquina só com placa onboard. Confira:

```bash
sudo -u hub james-voice --check
# esperado: saida de audio: alsa -> plughw:0,0 (configurado)
aplay -l
sudo journalctl -u voice-loop.service -n 30 --no-pager
```

- Se o `--check` disser outro `plughw:C,D`, ou se o `voice-loop` registrar
  `saida alsa ... falhou` e `tentando o dispositivo ALSA detectado`, ajuste o
  aparelho `local` no painel (**Aparelhos** → tipo `alsa`, destino
  `plughw:C,D` do `aplay -l`) ou `output_device` no `voice.yaml`.
- Se você tem PipeWire e o destino é um sink, use `output_type:
  pipewire_sink` e o nome exato de `pactl list short sinks`; o daemon usa
  `pw-play --target`. Sem `pw-play`, ele cai para ALSA com aviso.
- Teste a saída por fora do daemon: pare `voice-loop`/`wake-word`, rode
  `aplay -D plughw:0,0 /tmp/cmd.wav` (ou `/tmp/resp.wav`) e ouça; suba os
  serviços de novo. Se o `aplay` falhar com `No such file`/`No such device`,
  o índice `C,D` está errado para esta placa-mãe (veja “Placas-mãe e chips de
  áudio diferentes” na seção 11).
- O log do `voice-loop` nunca mostra o texto da resposta (privacidade), só
  `resposta falada em X ms (N bytes de audio)`.

### `response_audio_b64` vem `null` ou log “sem modelo 'tts'”

Falta a entrada `kokoro` com `"role": "tts"` em `/config/models.json` (seção 9).
Ela não existia nos arquivos antigos; os exemplos atuais já a trazem. Adicione
e reinicie o Hub:

```bash
sudo systemctl restart hub.service
curl -s http://127.0.0.1:8080/v1/health    # precisa listar "kokoro": {"available": true}
```

Outro motivo é o Kokoro fora do ar (`systemctl status kokoro.service`), ou a voz
padrão inválida — o Hub usa `pf_dora`; confira `curl -s
http://127.0.0.1:8880/v1/voices`.

### `503` no `/v1/ask` com `input_mode: audio`

O Hub depende do `whisper-stt.service` em `127.0.0.1:8083`:

```bash
systemctl status whisper-stt.service --no-pager
curl -s http://127.0.0.1:8083/health
systemctl --failed --no-pager
```

Se `/models/whisper` não tem `encoder`/`decoder`/`tokens`, a unit é **pulada**
(skip) de propósito e o `/health` do Hub mostra `whisper-stt: available:false`.
Instale o modelo como na seção 11. Se o serviço está ativo mas o health responde
503 com `detail`, a mensagem diz se falta o arquivo ou o pacote Python
`sherpa-onnx`.

### A voz instala mas não fala

```bash
systemctl status kokoro.service --no-pager
sudo journalctl -u kokoro.service -n 40 --no-pager
curl -s http://127.0.0.1:8880/health
```

Se o serviço está de pé mas o silêncio continua, as saudações podem não ter sido
geradas:

```bash
sudo python3 /opt/james-assistant/scripts/prerender_greetings.py \
     --config /config/greetings.yaml
```

### Esqueci a senha do painel

```bash
sudo james-reset-admin-password
```

A senha nova aparece na tela e é registrada em `/root/james-credentials.txt`.
**Não precisa reiniciar nada**: o painel relê o `admin.json` quando ele muda e
passa a aceitar a senha nova já no próximo login.

---

## 16. Tudo de uma vez (verificação de 15 segundos)

```bash
echo "--- boot";       cat /proc/cmdline; findmnt -no SOURCE,FSTYPE /
echo "--- falhas";     systemctl --failed --no-pager --no-legend
echo "--- serviços";   for s in hub.service admin.service llama-server@0.service wake-word.service \
                         whisper-stt.service voice-loop.service kokoro.service james-hub.target; do
                         printf '%-22s %s\n' "$s" "$(systemctl is-active "$s")"; done
echo "--- componentes"; sudo james-install-component --status
echo "--- voz";        sudo -u hub james-voice --check 2>&1 | tail -2
echo "--- conversa";   grep -E "^(conversation_window|silence_timeout_s):|goodbye_words:" /config/wake_word.yaml
echo "--- health";     curl -s http://127.0.0.1:8080/v1/health; echo
echo "--- stt";        curl -s http://127.0.0.1:8083/health; echo
```

Se os blocos responderem (sem unidades em `failed`, todos `active`,
componentes `installed`, `assistente-principal` e `kokoro` com
`"available": true`, `voice-loop` com “configuracao valida” e `whisper-stt`
com `"ok": true`), o sistema está de pé para texto e voz. Numa instalação só
de texto, `whisper-stt`/`voice-loop` podem aparecer inativos/skip — é o
esperado.

---

## Alpine ou Ubuntu?

| | Ubuntu | Alpine |
|---|---|---|
| Voz (Kokoro) | **sim** | não |
| Conversa por texto | sim | sim |
| Painel web | sim | sim |
| API (8080 + 5001) | sim | sim |
| Palavra-gatilho | sim | sim |
| Voz local (Whisper STT + voice-loop) | **sim** | não (tutorial Ubuntu) |
| `llama-server` | sim | sim (build musl) |
| Gerenciador de serviços | systemd | openrc |
| Tamanho da imagem | ~850 MB (squashfs) | ~600 MB |

Se você quer que ele **fale**, use Ubuntu. Se quer o sistema mais enxuto e
aceita conversar por texto, Alpine serve — e é onde o projeto foi mais testado.
