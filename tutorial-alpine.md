# James-assistant no Alpine — tutorial completo

Alpine Linux 3.20, 100% offline depois do boot. Este é o sistema onde o projeto
foi desenvolvido e testado: tudo aqui foi verificado numa máquina real (24 CPUs,
15,5 GB de RAM, HD 219 GB), não só em teoria.

> **A imagem Alpine não tem voz.** O motor da voz (`onnxruntime`) só é publicado
> compilado para glibc, e Alpine usa musl. O assistente conversa por texto
> (`james-chat`), pelo painel (`:8090`) e pela API (`:8080`), mas não fala.
> Se você precisa que ele fale, use a **[imagem Ubuntu](./tutorial-ubuntu.md)**.

---

## 1. O que você precisa

| Item | Mínimo | Confortável |
|---|---|---|
| CPU | 2 núcleos | 6+ (2 dedicados à voz, que aqui não existe) |
| RAM | 4 GB | 8 GB |
| Disco | 20 GB | 60 GB (o `.gguf` de 3B ocupa ~2 GB) |
| Pendrive | 1 GB | — |

O modelo de linguagem **não vem na imagem**. Você coloca depois, pelo painel ou
por `scp` (seção 5).

---

## 2. Gravar o pendrive

Atenção: o comando abaixo **apaga o pendrive inteiro**. Confira o `/dev/sdX` com
`lsblk` antes.

```bash
# confira o arquivo antes de gravar
sha256sum -c james-assistant-alpine-gpu-simples.img.sha256

# grave (troque /dev/sdX pelo pendrive, ex.: /dev/sdb)
sudo dd if=james-assistant-alpine-gpu-simples.img \
        of=/dev/sdX bs=8M status=progress oflag=sync
sync
```

A imagem Alpine é um **disco cru com duas partições**: uma ESP (boot) e a raiz.
Também é gravável com `dd`, mas não tem instalador de disco como as ISOs.

---

## 3. Testar em máquina virtual (sem pendrive)

Se você já tem Linux com KVM:

```bash
qemu-system-x86_64 -enable-kvm -m 4096 -smp 4 \
  -drive file=james-assistant-alpine-gpu-simples.img,format=raw,if=virtio,snapshot=on \
  -boot d
```

`snapshot=on` descarta as escritas ao desligar — o arquivo fica intacto e você
pode testar quantas vezes quiser.

Sem ambiente gráfico, acrescente `-nographic` (o Alpine sai no console serial).
Para sair: `Ctrl+A`, depois `X`.

---

## 4. Primeiro boot

A máquina inicia sozinha, sem menu. No console aparece:

```
James-assistant

Se nao souber o IP desta maquina, veja a lista de clientes DHCP do roteador
ou rode, de outro computador da mesma rede:
    nmap -p22 --open 192.168.0.0/24

localhost login:
```

> **O Alpine não mostra o IP no prompt.** O `getty` do busybox imprime o
> `/etc/issue` ao pé da letra e não expande escape, então o banner só orienta.
> No Ubuntu o mesmo banner traz o endereço real (`IP: 192.168.0.37`), porque
> lá o `getty` é o `agetty` do util-linux. Se você quer o IP na tela do Alpine,
> entre e rode `ip -4 addr`; ou use um dos caminhos da seção
> "Não sei o IP da máquina".

### Não sei o IP da máquina

1. **Olhe o roteador.** A lista de clientes DHCP tem o hostname
   `james-assistant`.
2. **Varra a rede** de outro computador Linux:

```bash
nmap -p22 --open 192.168.0.0/24
```

Sem `nmap`, o `arp-scan` ou o `ip neigh` depois de um `ping` no broadcast
resolvem:

```bash
ping -c 2 -b 192.168.0.255 2>/dev/null; ip neigh | head
```

### Login

```bash
# no console, ou por SSH
Usuario: hub
Senha:   (está em credentials.txt, ao lado da imagem)
```

A senha gerada na construção da imagem está no arquivo `credentials.txt` que
acompanha o `.img`. Se você recebeu só a máquina já instalada, ela está em:

```bash
sudo cat /root/james-credentials.txt
```

> **Se a senha for recusada, verifique a confusão de letras antes de qualquer
> outra coisa.** As imagens mais antigas podem ter senhas com `1` (um) e `l`
> (ele) ou `0` (zero) e `O` (letra) — numa fonte de console esses pares são
> idênticos. Digite a senha num editor de texto no seu computador e cole no
> console, ou troque-a entrando por SSH.

### Virar root

```bash
sudo -i
```

Login de root por senha é desabilitado de propósito (acesso só via `hub`).

### Trocar a senha

```bash
passwd hub
```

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

O nome **precisa** casar com o que `/config/models.json` espera. Para conferir:

```bash
sudo python3 -c "
import json
for m in json.load(open('/config/models.json'))['models']:
    print(m['name'], '->', m['model_file'])
"
```

### Conferir que carregou

```bash
sudo rc-service llama-server-0 status      # deve dizer: started
sudo tail -20 /var/log/llama-0.log         # 'model loaded' aparece aqui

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

você  > Meu nome é Charles e meu time é o Athletico.
Olá, Charles! É um prazer conhecer você. Seu time, o Athletico,
é muito respeitado.
        [2392 ms | turno 2 | assistente-principal]

você  > Qual é o meu nome?
Seu nome é Charles.
        [520 ms | turno 3 | assistente-principal]
```

O `james-chat` lê a chave de um aparelho em `/config/devices.json` sozinho.

| Comando | O que faz |
|---|---|
| `/novo` | começa conversa nova (o modelo esquece o anterior) |
| `/memoria` | liga a busca na memória de longo prazo |
| `/ajuda` | lista os comandos |
| `/sair` | encerra (Ctrl+D também) |

**De outra máquina da rede** — copie o programa e aponte para o servidor:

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

## 7. Os serviços (openrc)

Alpine não tem systemd. Cada serviço é um script em `/etc/init.d/`.

| Serviço | O que é | Porta |
|---|---|---|
| `james-hub` | API dos aparelhos | `8080` + `5001` (socket) |
| `james-admin` | painel web | `8090` |
| `llama-server-0` | o modelo de linguagem | `8081` (só loopback) |
| `wake-word` | detector de palavra-gatilho | — |
| `kokoro` | voz (**não funciona no Alpine**) | `8880` |

### Ver o estado de todos

```bash
rc-status default
```

### Um serviço por vez

```bash
rc-service james-hub status
rc-service llama-server-0 status
```

### Ligar, desligar, reiniciar

```bash
sudo rc-service james-hub restart
sudo rc-service llama-server-0 restart
```

### O que sobe no boot

```bash
rc-update show default
```

Precisa aparecer `james-hub`, `james-admin` e `llama-server-0`. Se faltar:

```bash
sudo rc-update add llama-server-0 default
```

### Ver as portas abertas

```bash
sudo netstat -ltn | grep -E ':(8080|8090|8081|5001) '
```

Esperado:

```
0.0.0.0:8080     Hub (aparelhos da rede)
0.0.0.0:8090     painel
0.0.0.0:5001     socket TCP
127.0.0.1:8081   llama-server (só local, por segurança)
```

`8080`, `8090` e `5001` em `0.0.0.0` é intencional: são as portas que a casa usa.
`8081` em `127.0.0.1` também: nenhum aparelho fala com o modelo direto.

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
ação mesmo que alguém tente pela força. As senhas estão em
`/root/james-credentials.txt`.

> **A conta `hub` não entra no painel.** `hub` é a conta **do sistema** — console
> e SSH. O painel só aceita `admin` ou `morador`. As senhas dos dois estão em
> `/root/james-credentials.txt` (e a do `admin` também no `credentials.txt` que
> acompanha a imagem). Se o login for recusado, verifique isto antes de qualquer
> outra coisa.

> **Cinco tentativas erradas bloqueiam o painel por 60 segundos** — e durante o
> bloqueio ele recusa **até a senha certa**. Se aparecer "Muitas tentativas
> seguidas", espere o tempo indicado: não é a senha que está errada. Depois de
> cada erro a página diz quantas tentativas restam.

### Abas

| Aba | O que faz |
|---|---|
| **Início** | estado geral, versão, tempo ligado, conversas, memórias |
| **Voz e componentes** | instalar `llama-server`, palavra-gatilho, áudio |
| **Modelo** | enviar o `.gguf` do seu computador ou colar um link |
| **Aparelhos** | nome, ligar/desligar, saudação, saída de áudio, chave de API |
| **Saudações** | o que ele fala quando é chamado |
| **Minha senha** | trocar a própria senha |
| **Contas** | criar/remover contas, trocar papel, resetar senha |
| **Sistema** | `models.json`, `priorities.json`, encerrar sessões |

No topo de toda página do painel há o atalho **Conversar**, que abre
`/admin/chat` — a conversa por texto no navegador (seção 6). É a mesma sessão:
quem entrou no painel já pode conversar, e quem sair do painel sai da conversa.

### No Alpine, a voz não instala

O cartão do *Kokoro* aparece com um aviso e o botão fica desabilitado. Isso é
deliberado: o painel detecta a incompatibilidade **antes** de você transferir
354 MB. Para ter voz, use a imagem Ubuntu.

---

## 9. Componentes (o que já vem e o que instalar)

```bash
sudo james-install-component --status
```

Saída esperada numa instalação completa:

```
llama      installed  instalado
wakeword   installed  instalado
audio      installed  instalado
kokoro     absent     nao instalado (...)
```

### Instalar um componente

```bash
sudo james-install-component --component llama
sudo james-install-component --component wakeword
sudo james-install-component --component audio
```

Os pacotes vêm de `/opt/james-assistant/packages/` — **nada é baixado**. São os
binários musl que compilamos e verificamos:

| Pacote | Conteúdo |
|---|---|
| `packages/llama/` | `llama-server` estático (verificado com inferência real) |
| `packages/wakeword/` | sherpa-onnx + onnxruntime 1.28 musl + modelo |
| `packages/audio/` | `arecord`, `aplay`, `amixer`, `libasound` e config do ALSA |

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

Verificado nesta instalação: **6,62 s de áudio em 0,24 s de CPU** (RTF 0,037,
~27× tempo real), tudo em CPU.

> **A palavra precisa ser da língua do modelo.** O modelo que acompanha o
> projeto é o `kws-zipformer-gigaspeech-3.3M`, treinado em **inglês**. Medido:
> `light up`, `hello world` e `assistant` disparam; **`assistente` em pt-BR não
> dispara em limiar nenhum**. Não é sensibilidade — a sequência de sons não está
> no vocabulário. Para português, copie para `/models/wakeword/` um modelo
> treinado na língua (encoder/decoder/joiner + `tokens.txt` + `bpe.model`).
> Nada no código fixa idioma nem palavra.

A palavra vem de `/config/wake_word.yaml`:

```yaml
word: "assistente"
model_dir: "/models/wakeword"
sensitivity: 0.6
tokens: ""          # opcional: escrever a pronúncia à mão
```

Trocar a palavra é editar o arquivo e reiniciar `wake-word`. As GPUs não são
tocadas.

> **Tudo sobre a palavra-gatilho está em
> [tutorial-palavra-gatilho.md](tutorial-palavra-gatilho.md)** — como testar sem
> falar na máquina, o que fazer quando não dispara, por que a língua do modelo
> manda, e como instalar um modelo de português.

---

## 10. A API (para aparelhos)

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
# ver os aparelhos e as chaves
sudo python3 -c "
import json
for d in json.load(open('/config/devices.json'))['devices']:
    print(d['device_id'], '->', d.get('api_key'))
"
```

Ou pelo painel, aba **Aparelhos**.

---

## 11. Consultas na internet (opcional, desligado)

O projeto é 100% offline. Existe uma opção para clima, cotação e verbetes —
**desligada por padrão**: enquanto você não ligar, nenhuma conexão sai.

```bash
sudo cp /config/internet.example.yaml /config/internet.yaml
# edite: descomente enabled: true e default_city
sudo rc-service james-hub restart
```

Só o **termo da consulta** sai (a cidade, a moeda, o nome procurado). Nunca
histórico, aparelho ou `/memoria`. Para desligar: `sudo rm /config/internet.yaml`
e reinicie.

Estado atual, sem abrir arquivo:

```bash
curl -s http://127.0.0.1:8080/v1/health | python3 -m json.tool | grep -A 2 internet
```

---

## 12. Logs

| Arquivo | O que tem |
|---|---|
| `/var/log/james-hub.log` | requisições da API, erros do Hub |
| `/var/log/james-admin.log` | painel, logins, downloads |
| `/var/log/llama-0.log` | carregamento do modelo |
| `/var/log/wake-word.log` | detecções, microfone |
| `/var/lib/hub/components/installer.log` | instalação de componentes |
| `/var/lib/hub/components/<id>.log` | log de um componente específico |

```bash
sudo tail -20 /var/log/james-hub.log
sudo tail -f /var/log/james-admin.log     # acompanhar ao vivo (Ctrl+C sai)
```

---

## 13. Problemas comuns

### O Hub não responde

```bash
sudo rc-service james-hub status
sudo tail -30 /var/log/james-hub.log
sudo rc-service james-hub restart
```

### `"available": false` no `/v1/health`

O `llama-server` não está de pé.

```bash
sudo rc-service llama-server-0 status
sudo tail -20 /var/log/llama-0.log
```

Se disser "kernel" ou "model file not found", o `.gguf` não está em `/models` ou
tem nome diferente do que `models.json` espera (seção 5).

### `503 modelo indisponível` no `/v1/ask`

Mesma causa acima: o modelo não carregou ainda (espera ~15 s) ou falhou.

### O painel abre mas a página demora 5 s

É o primeiro carregamento tentando consultar o catálogo na internet e não tendo
rede. Do segundo em diante usa o cache (9 ms). Verificado nesta instalação.

### `arecord: device_list: no soundcards found`

Falta o pacote de áudio:

```bash
sudo james-install-component --component audio
arecord -l
```

### `arecord: set_params: Channels count non available`

A placa só aceita 2 canais e você pediu 1. Use `plughw` em vez de `hw`:

```bash
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 3 -t wav /tmp/teste.wav
```

### O detector sobe e não ouve nada

```bash
james-wake-word --check-only          # confere config e lista microfones
sudo tail -20 /var/log/wake-word.log
```

Se a palavra não é inglesa, veja o aviso na seção 9.

### A voz não instala

Correto: **não roda no Alpine**. O painel avisa antes de você transferir 354 MB.
Use a imagem Ubuntu.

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
receber uma senha gerada sem eles.

O script imprime só o comando do init system que existe nesta máquina, então o
que aparecer na tela é o que vale aqui.

---

## 14. Tudo de uma vez (verificação de 15 segundos)

```bash
echo "--- serviços"; rc-status default | grep -E "james|llama|wake"
echo "--- portas";   sudo netstat -ltn | grep -E ':(8080|8090|8081|5001) '
echo "--- health";   curl -s http://127.0.0.1:8080/v1/health
echo "--- componentes"; sudo james-install-component --status
```

Se os quatro blocos responderem, o sistema está de pé.
