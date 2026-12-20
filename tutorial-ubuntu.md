# James-assistant no Ubuntu — tutorial completo

Ubuntu 24.04 LTS, 100% offline depois do boot. Esta é a **imagem completa**: por
ser glibc, é a única onde a voz (Kokoro) funciona.

> Verificado nesta sessão: a imagem foi construída (847 MB), aberta no QEMU com
> KVM e subiu com `hub.service`, `admin.service`, `llama-server@0.service` e
> `wake-word.service` todos em `[ OK ]`, terminando em
> `Ubuntu 24.04 LTS james-assistant ttyS0` / `james-assistant login:`.

---

## 1. O que você precisa

| Item | Mínimo | Confortável |
|---|---|---|
| CPU | 2 núcleos | 6+ (2 dedicados à voz) |
| RAM | 4 GB | 8 GB |
| Disco | 20 GB | 60 GB (o `.gguf` de 3B ocupa ~2 GB) |
| Pendrive | 2 GB | 8 GB |

O modelo de linguagem **não vem na imagem**. Você coloca depois, pelo painel ou
por `scp` (seção 5).

---

## 2. Gravar o pendrive

Atenção: o comando abaixo **apaga o pendrive inteiro**. Confira o `/dev/sdX` com
`lsblk` antes.

```bash
# confira o arquivo antes de gravar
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

O pendrive precisa ter **no mínimo o tamanho da imagem** (~850 MB). Um
pendrive de 8 GB é o caso normal.

Depois é só dar boot pelo pendrive (F12/F11/F2 no ligar).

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

### Não sei o IP da máquina

Três caminhos, do mais rápido ao mais lento:

1. **Olhe o console.** O banner acima mostra o IP.
2. **Olhe o roteador.** A lista de clientes DHCP tem o hostname
   `james-assistant`.
3. **Varra a rede** de outro computador Linux:

```bash
nmap -p22 --open 192.168.0.0/24
```

Sem `nmap`, o `arp-scan` ou o `ip neigh` depois de um `ping` no broadcast
resolvem:

```bash
ping -c 2 -b 192.168.0.255 2>/dev/null; ip neigh | grep -i "james\|:" | head
```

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

## 5. Colocar o modelo de linguagem (`.gguf`)

Sem isso o assistente responde `503 modelo indisponível`. Não é defeito: é a
ausência do arquivo.

### Pelo painel (não precisa de internet no servidor)

1. Abra `http://<ip-da-maquina>:8090/admin/` de outro computador da rede
2. Entre com a conta `admin`
3. Aba **Modelo** → **Enviar do meu computador**
4. Escolha o `.gguf` e acompanhe a barra de progresso

O arquivo vai pela rede local — nenhum dos dois lados precisa de internet.

### Por terminal

```bash
# do seu computador
scp qwen2.5-3b-instruct-q4_k_m.gguf hub@192.168.0.3:/tmp/

# na máquina
sudo mv /tmp/qwen2.5-3b-instruct-q4_k_m.gguf /models/
sudo chown hub:hub /models/qwen2.5-3b-instruct-q4_k_m.gguf
sudo james-install-component --component model
```

O nome **precisa** casar com o que `/config/models.json` espera:

```bash
sudo python3 -c "
import json
for m in json.load(open('/config/models.json'))['models']:
    print(m['name'], '->', m['model_file'])
"
```

### Conferir que carregou

```bash
systemctl status llama-server@0.service
sudo tail -20 /var/log/llama-0.log        # 'model loaded' aparece aqui

curl -s http://127.0.0.1:8080/v1/health | python3 -m json.tool
```

No `/v1/health`, `assistente-principal` precisa mostrar `"available": true`.
Leva ~15 s para carregar 2 GB de um HD mecânico.

---

## 6. Conversar por texto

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

O `james-chat` lê a chave de um aparelho em `/config/devices.json` sozinho.

| Comando | O que faz |
|---|---|
| `/novo` | começa conversa nova (o modelo esquece o anterior) |
| `/memoria` | liga a busca na memória de longo prazo |
| `/ajuda` | lista os comandos |
| `/sair` | encerra (Ctrl+D também) |

**De outra máquina da rede:**

```bash
scp hub@192.168.0.3:/usr/local/bin/james-chat ~/bin/
chmod +x ~/bin/james-chat

james-chat --host 192.168.0.3                          # HTTP (8080)
james-chat --host 192.168.0.3 --socket                 # socket TCP (5001)
james-chat --host 192.168.0.3 --ask "quanto é 7x8?"    # uma pergunta e sai
```

> **O `--host` é o servidor.** Sem ele, o programa fala com `127.0.0.1`, que só
> funciona logado na própria máquina.

### Pelo navegador (celular, tablet, outro PC)

Abra o painel e clique em **Conversar** — ou vá direto:

```
http://192.168.0.3:8090/admin/chat
```

```
┌────────────────────────────────────────────────────────────┐
│ Conversa interativa                                 login  │
├────────────────────────────────────────────────────────────┤
│             ┌───────────────────────┐                      │
│             │Como posso lhe ajudar? │                      │
│             └───────────────────────┘                      │
│      ┌──────────────────────────────────────────┐          │
│      │                                          │          │
│      └──────────────────────────────────────────┘          │
│                                                            │
│               [ Mande uma mensagem…              ] [Enviar]│
└────────────────────────────────────────────────────────────┘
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
> Nenhum pedido de voz espera pelo chat. É o mesmo compromisso de um "chat
> gratuito": menos texto, menos pressa, e nunca na frente de quem paga.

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
| `O assistente ainda nao tem modelo carregado` | falta o `.gguf` (seção 5) |
| `O Hub nao respondeu` | o serviço do Hub caiu |
| `atendendo um pedido de voz agora` | é a prioridade funcionando: aguarde e repita |
| `Sessao expirada` | recarregue e entre de novo |

---

## 7. Os serviços (systemd)

| Serviço | O que é | Porta |
|---|---|---|
| `hub.service` | API dos aparelhos | `8080` + `5001` (socket) |
| `admin.service` | painel web | `8090` |
| `llama-server@0.service` | o modelo de linguagem | `8081` (só loopback) |
| `wake-word.service` | detector de palavra-gatilho | — |
| `kokoro.service` | a voz | `8880` (só loopback) |
| `james-hub.target` | agrupa tudo | — |

### Ver o estado de todos

```bash
systemctl status james-hub.target --no-pager
```

### Um serviço por vez

```bash
systemctl status hub.service
systemctl status llama-server@0.service
```

### Ligar, desligar, reiniciar

```bash
sudo systemctl restart hub.service
sudo systemctl restart llama-server@0.service
```

### O que sobe no boot

```bash
systemctl is-enabled hub.service admin.service llama-server@0.service
```

Todos precisam dizer `enabled`. Se algum não estiver:

```bash
sudo systemctl enable --now llama-server@0.service
```

### Ver as portas abertas

```bash
sudo ss -ltnp | grep -E ':(8080|8090|8081|5001) '
```

Esperado:

```
0.0.0.0:8080     Hub (aparelhos da rede)
0.0.0.0:8090     painel
0.0.0.0:5001     socket TCP
127.0.0.1:8081   llama-server (só local, por segurança)
```

### Ler os logs

```bash
journalctl -u hub.service -n 30 --no-pager
journalctl -u llama-server@0.service -n 30 --no-pager
journalctl -u hub.service -f            # acompanhar ao vivo (Ctrl+C sai)
```

---

## 8. O painel web

Abra de qualquer computador, celular ou tablet da mesma rede:

```
http://<ip-da-maquina>:8090/admin/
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
> seguidas", espere o tempo indicado: não é a senha que está errada. Depois de
> cada erro a página diz quantas tentativas restam.

### Abas

| Aba | O que faz |
|---|---|
| **Início** | estado geral, versão, tempo ligado, conversas, memórias |
| **Voz e componentes** | instalar Kokoro (a voz), `llama-server`, palavra-gatilho, áudio |
| **Modelo** | enviar o `.gguf` do seu computador ou colar um link |
| **Aparelhos** | nome, ligar/desligar, saudação, saída de áudio, chave de API |
| **Saudações** | o que ele fala quando é chamado |
| **Minha senha** | trocar a própria senha |
| **Contas** | criar/remover contas, trocar papel, resetar senha |
| **Sistema** | `models.json`, `priorities.json`, encerrar sessões |

No topo de toda página do painel há o atalho **Conversar**, que abre
`/admin/chat` — a conversa por texto no navegador (seção 6). É a mesma sessão:
quem entrou no painel já pode conversar, e quem sair do painel sai da conversa.

---

## 9. A voz (Kokoro) — só funciona aqui

Esta é a diferença prática em relação à imagem Alpine: **aqui a voz instala**.

Pelo painel: aba **Voz e componentes** → cartão do *Kokoro* → **Instalar agora**.
O acompanhamento é automático, com barra de progresso.

São 354 MB de modelos (`.onnx` + `.bin`). O programa em si (`kokoro-server`) faz
parte do repositório e é instalado junto.

Três caminhos, e o painel escolhe sozinho:

| Situação | O que acontece |
|---|---|
| O servidor tem internet | baixa da release mais recente, conferindo `sha256` |
| O servidor **não** tem internet | mostra **Enviar do meu computador** — os arquivos sobem pela rede local |
| Alguém já copiou os arquivos | reconhece e instala sem baixar nada |

O download é retomável: se cair no meio, clicar de novo continua de onde parou. O
envio pelo navegador também acumula arquivos em vez de substituí-los, então dá
para mandar o `.onnx` agora e o `.bin` depois.

### Enviar os arquivos pelo navegador (sem internet no servidor)

A aba **Voz e componentes** tem o cartão **Enviar um arquivo do seu computador**.
O destino sai do **nome do arquivo** — não precisa escolher pasta nem pasta
intermediária no seu computador:

| Arquivo | Vai para | Observação |
|---|---|---|
| `kokoro-v1.0.onnx` | `/models/kokoro` | a voz (Kokoro) |
| `voices-v1.0.bin` | `/models/kokoro` | precisa dos dois para instalar |
| `kokoro-v1.0.fp16.onnx` | `/models/kokoro` | opcional; o `kokoro-v1.0.onnx` já basta |
| `james_kws_assistente.zip` (ou `encoder/decoder/joiner .onnx` + `tokens.txt` + `bpe.model`) | `/models/wakeword` | palavra-gatilho; veja a seção 10 |
| `*.gguf` | `/models` | modelo de linguagem |

Envie **um por vez** e na ordem que quiser: o painel guarda o que chegou e só
dispara a instalação quando o conjunto está completo (na voz, um `.onnx` e um
`.bin`; na palavra-gatilho, o `.zip` inteiro ou as quatro partes soltas).

O que **não** fazer: descompactar o modelo da palavra-gatilho e mandar os `.onnx`
dele achando que é voz. O nome `encoder-...onnx` já manda para
`/models/wakeword`; `kokoro-*.onnx` e `voices-*.bin` vão para `/models/kokoro`.

A instalação faz tudo: copia o programa e os modelos, liga
`kokoro.service` e **gera os áudios das saudações**. Pode levar alguns minutos.
Na imagem Ubuntu o pacote Python da voz (`kokoro-onnx`) já vem instalado no
build, então isso funciona **sem internet**; numa instalação antiga, o painel
instala o pacote com `pip` (precisa de internet uma vez) ou com
`--wheelhouse`.

Depois, conferir:

```bash
systemctl status kokoro.service
curl -s http://127.0.0.1:8880/health
```

### Por terminal, sem o painel

```bash
sudo james-install-component --component kokoro
sudo james-install-component --status
```

O log fica em `/var/lib/hub/components/kokoro.log`.

---

## 10. Outros componentes

```bash
sudo james-install-component --status
```

Saída esperada numa instalação completa:

```
kokoro     installed  instalado
llama      installed  instalado
wakeword   installed  instalado
audio      installed  instalado
```

### Instalar

```bash
sudo james-install-component --component llama
sudo james-install-component --component wakeword
sudo james-install-component --component audio
```

Os pacotes vêm de `/opt/james-assistant/packages/` — **nada é baixado**.

### A palavra-gatilho

O detector fica na CPU e **não acorda a GPU**: ele só escuta.

```bash
sudo james-install-component --component wakeword
james-wake-word --check-only
```

Testar se ele ouve a palavra, sem ficar falando na frente da máquina:

```bash
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 3 -t wav /tmp/teste.wav
james-wake-word --input-wav /tmp/teste.wav
```

Verificado nesta máquina: **6,62 s de áudio em 0,24 s de CPU** (RTF 0,037,
~27× tempo real), tudo em CPU.

> **A palavra precisa ser da língua do modelo.** O modelo que acompanha o
> projeto é o `kws-zipformer-gigaspeech-3.3M`, treinado em **inglês**. Medido:
> `light up`, `hello world` e `assistant` disparam; **`assistente` em pt-BR não
> dispara em limiar nenhum**. Para português, copie para `/models/wakeword/` um
> modelo treinado na língua (encoder/decoder/joiner + `tokens.txt` +
> `bpe.model`). Nada no código fixa idioma nem palavra.

Para trocar por um modelo em português **pelo painel**: aba **Voz e
componentes** → **Enviar um arquivo do seu computador** → escolha o `.zip` do
modelo (ex.: `james_kws_assistente.zip`). O instalador extrai os arquivos, troca
os `.onnx` de `/models/wakeword`, ajusta `word`/`sensitivity`/`score` em
`/config/wake_word.yaml` a partir do `keywords.txt` do pacote e reinicia o
`wake-word.service`. Confira com `james-wake-word --check-only`.

> O detector pode disparar demais com o limiar que veio do treino (modelos
> pequenos treinados com TTS sintético costumam ser sensíveis): aumente
> `sensitivity` em `/config/wake_word.yaml` (ex.: de 0,25 para 0,4) e reinicie
> o serviço.

A palavra vem de `/config/wake_word.yaml`:

```yaml
word: "assistente"
model_dir: "/models/wakeword"
sensitivity: 0.6
tokens: ""          # opcional: escrever a pronúncia à mão
```

> **Tudo sobre a palavra-gatilho está em
> [tutorial-palavra-gatilho.md](tutorial-palavra-gatilho.md)** — como testar sem
> falar na máquina, o que fazer quando não dispara, por que a língua do modelo
> manda, e como instalar um modelo de português.

---

## 11. A API (para aparelhos)

Toda requisição exige `X-API-Key`. Cada chave mapeia para um `device_id` e um
canal de áudio de volta.

### Portas

| Porta | Transporte | Para quem |
|---|---|---|
| `8080` | HTTP | o caminho normal |
| `5001` | socket TCP (linha JSON) | satélites sem pilha HTTP |

### Abrir a base da URL

```
http://<ip>:8080/         → índice em JSON com todas as rotas
http://<ip>:8080/v1       → o mesmo índice
```

### Perguntar por HTTP

```bash
curl -s -X POST http://192.168.0.3:8080/v1/ask \
  -H "X-API-Key: COLE_A_CHAVE" \
  -H "Content-Type: application/json" \
  -d '{"input_mode":"text","input_text":"quanto é 2+2?"}'
```

```json
{"ok": true, "window_id": "w_...", "turn_num": 1,
 "response_text": "2+2 igual a 4.", "latency_ms": 971,
 "model": "assistente-principal"}
```

### Perguntar pelo socket (porta 5001)

Uma linha JSON de cada vez — para ESP32, `nc`, script de teste:

```bash
printf '{"api_key":"COLE_A_CHAVE","path":"/v1/health"}\n' | nc 192.168.0.3 5001
```

Rotas idênticas às do HTTP: `/v1/health`, `/v1/version` e `/v1/models` são
públicas; `/v1/ask` e `/v1/forget` exigem a chave. Áudio (`/v1/greeting`,
`/v1/chime`) só existe no HTTP, porque é stream WAV.

### Gerenciar as chaves

```bash
sudo python3 -c "
import json
for d in json.load(open('/config/devices.json'))['devices']:
    print(d['device_id'], '->', d.get('api_key'))
"
```

Ou pelo painel, aba **Aparelhos**.

---

## 12. Consultas na internet (opcional, desligado)

O projeto é 100% offline. Existe uma opção para clima, cotação e verbetes —
**desligada por padrão**: enquanto você não ligar, nenhuma conexão sai.

```bash
sudo cp /config/internet.example.yaml /config/internet.yaml
# edite: descomente enabled: true e default_city
sudo systemctl restart hub.service
```

Só o **termo da consulta** sai (a cidade, a moeda, o nome procurado). Nunca
histórico, aparelho ou `/memoria`. Para desligar: `sudo rm /config/internet.yaml`
e reinicie.

Estado atual, sem abrir arquivo:

```bash
curl -s http://127.0.0.1:8080/v1/health | python3 -m json.tool | grep -A 2 internet
```

---

## 13. Levar a imagem para o HD interno

A imagem é um sistema *live*: **roda do pendrive e não grava nada no disco**. Se
você quer o James-assistant morando no HD, rode o instalador **de dentro do
sistema live**, ligado com o pendrive.

```bash
sudo james-install-to-disk --list      # ver os discos, sem tocar em nada
sudo james-install-to-disk            # modo interativo: pergunta o disco e APAGA
```

Ou, sem perguntas:

```bash
sudo james-install-to-disk --target /dev/sda --yes
```

O quê ele faz, em ordem:

1. mostra os discos e recusa a mídia ao vivo (o sistema que está rodando);
2. pede confirmação digitada — **o disco de destino é apagado**;
3. cria a tabela GPT com três partições: BIOS boot (1 MiB), ESP (32 MiB) e a
   raiz ext4 num disco do tamanho total do HD;
4. grava o `BOOTX64.EFI` (UEFI) no ESP e copia o sistema para a raiz;
5. grava o GRUB no MBR para o boot por **BIOS** também;
6. escreve `fstab`, `hostname` e o menu do GRUB.

Ao final, **desligue, remova o pendrive e ligue de novo**. O pendrive não é
alterado.

### Se a máquina for antiga e só der boot por BIOS

O processo cobre **UEFI e BIOS** — o script grava os dois. Se a máquina não
iniciar, verifique se o firmware está em modo UEFI ou Legacy/CSM ativo.

<details>
<summary>O que o script faz por dentro (para entender quando algo falhar)</summary>

```bash
# visão geral: o sistema live mora em um overlay; copiar com rsync para a
# raiz ext4 do disco, sem tocar no pendrive
lsblk                                            # pendrive = sdb, HD = sda
sudo sfdisk /dev/sda <<'SF'
label: gpt
start=2048, size=2048, type=21686148-6449-6E6F-744E-656564454649, name="BIOS boot"
start=4096, size=65536, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B, name="EFI System"
type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name="james-root"
SF
sudo mkfs.ext4 -L JAMESROOT /dev/sda3
sudo mount /dev/sda3 /mnt
sudo rsync -aHAX --numeric-ids / /mnt/ --exclude=/proc/* --exclude=/sys/*   --exclude=/dev/* --exclude=/run/* --exclude=/tmp/* --exclude=/cow --exclude=/cdrom
```

O restante (ESP, GRUB, fstab) o `james-install-to-disk` faz sozinho.

</details>




## 14. Problemas comuns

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

### A instalação terminou mas o boot parou em "grub rescue>"

O pendrive ou o disco previamente tinham outra tabela de partição e a BIOS
ainda aponta para a antiga. Entre no firmware, apague a entrada antiga de boot
e reboote pelo disco instalado. O script relê a tabela (`blockdev --rereadpt`) e
recria os nós de partição, mas não mexe em NVRAM do firmware.


### O Hub não responde

```bash
systemctl status hub.service
journalctl -u hub.service -n 40 --no-pager
sudo systemctl restart hub.service
```

### `"available": false` no `/v1/health`

O `llama-server` não está de pé.

```bash
systemctl status llama-server@0.service
journalctl -u llama-server@0.service -n 40 --no-pager
```

Se disser "model file not found", o `.gguf` não está em `/models` ou tem nome
diferente do que `models.json` espera (seção 5).

### `503 modelo indisponível` no `/v1/ask`

Mesma causa: o modelo não carregou ainda (espera ~15 s) ou falhou.

### CPU affinity inválida no boot

Se aparecer `Failed to set up CPU affinity: Invalid argument` e nenhum serviço
subir, o perfil pediu mais núcleos do que a máquina tem:

```bash
sudo python3 -m scripts.apply_affinity --config-dir /config
sudo systemctl restart james-hub.target
```

A imagem já remove os drop-ins calculados no host de build, então isso só
acontece se alguém trocar o perfil para um maior do que o hardware.

### O painel abre mas a página demora 5 s

É o primeiro carregamento tentando consultar o catálogo na internet. Do segundo
em diante usa o cache (9 ms).

### `arecord: device_list: no soundcards found`

```bash
sudo james-install-component --component audio
arecord -l
```

### `arecord: set_params: Channels count non available`

A placa só aceita 2 canais e você pediu 1. Use `plughw`:

```bash
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 3 -t wav /tmp/teste.wav
```

### A voz instala mas não fala

```bash
systemctl status kokoro.service
journalctl -u kokoro.service -n 40 --no-pager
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

Se você receber uma senha antiga desta máquina (de antes desta mudança) e ela
não funcionar, o `0`/`O`, `1`/`l`/`I` e o `_` são o motivo mais provável — numa
fonte de console esses pares têm o mesmo desenho. Rode o reset de novo para
receber uma senha gerada sem eles, ou digite a senha num editor e cole no
navegador.

O script imprime só o comando do init system que existe nesta máquina, então o
que aparecer na tela é o que vale aqui.

---

## 15. Tudo de uma vez (verificação de 15 segundos)

```bash
echo "--- serviços"; systemctl is-active hub.service admin.service llama-server@0.service wake-word.service
echo "--- portas";   sudo ss -ltn | grep -E ':(8080|8090|8081|5001) '
echo "--- health";   curl -s http://127.0.0.1:8080/v1/health
echo "--- componentes"; sudo james-install-component --status
```

Se os quatro blocos responderem, o sistema está de pé.

---

## Alpine ou Ubuntu?

| | Ubuntu | Alpine |
|---|---|---|
| Voz (Kokoro) | **sim** | não |
| Conversa por texto | sim | sim |
| Painel web | sim | sim |
| API (8080 + 5001) | sim | sim |
| Palavra-gatilho | sim | sim |
| `llama-server` | sim | sim (build musl) |
| Gerenciador de serviços | systemd | openrc |
| Tamanho da imagem | ~850 MB | ~600 MB |

Se você quer que ele **fale**, use Ubuntu. Se quer o sistema mais enxuto e
aceita conversar por texto, Alpine serve — e é onde o projeto foi mais testado.
