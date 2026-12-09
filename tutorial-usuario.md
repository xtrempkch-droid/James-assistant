# Guia do usuário — James-assistant

Este guia é para quem **recebeu a máquina pronta** (ou instalou pelo pendrive) e
quer saber: como entrar nela, como ver se está tudo funcionando, como olhar os
logs quando algo dá errado e como enviar um modelo novo.

Não presume conhecimento de Linux. Cada comando pode ser copiado e colado.

Se você é quem está desenvolvendo o projeto, o guia técnico é o
[`tutorial.md`](tutorial.md). Este aqui é o do dia a dia.

---

## 1. O que a sua máquina está rodando

O James-assistant é um servidor que fica ligado na sua rede local. Ele escuta
nestas portas:

| Porta | O que é | Precisa de senha? |
|---|---|---|
| `8080` | **Hub (HTTP)** — é por aqui que os aparelhos da casa conversam com ele | sim, `X-API-Key` |
| `5001` | **Hub (socket TCP)** — o mesmo Hub, para aparelho sem pilha HTTP | sim, `X-API-Key` |
| `8090` | **Painel admin** — ajustar o sistema sem terminal | sim, usuário e senha |
| `22` | **SSH** — acesso ao terminal, para você administrar | sim, usuário `hub` |

O endereço na rede é o que aparece quando você olha o IP da máquina. No caso
desta instalação: **`192.168.0.3`**.

> Não confunda: o Hub (`8080`) atende os aparelhos de voz. O painel (`8090`)
> atende **você**. Ele abre direto do navegador pela rede local —
> `http://192.168.0.3:8090/admin/` — sem precisar de terminal (seção 9).

---

## 2. Como entrar na máquina

### Pelo monitor e teclado (console)

Ligue o monitor e o teclado na máquina. Ela mostra:

```
localhost login:
```

Digite o usuário e a senha:

```
usuário: hub
senha:   (a que está no arquivo credentials.txt)
```

A senha não aparece na tela enquanto você digita — isso é normal, não é erro.
Depois de entrar, o prompt fica assim:

```
localhost:~$
```

Esse `~` é a pasta pessoal do usuário (`/var/lib/hub`). É daí que você digita
os comandos.

### De outro computador, pela rede (SSH)

No seu computador (Windows, Mac ou Linux), abra o terminal e rode:

```bash
ssh hub@192.168.0.3
```

Ele vai pedir a senha. É a mesma do console. Se for a primeira vez, aparece uma
pergunta sobre a chave do servidor — responda `yes`.

### Onde está a senha

A senha de cada máquina é gerada na instalação e fica num arquivo só dela:

```bash
sudo cat /root/james-credentials.txt
```

Se você não anotou, o arquivo continua lá. Ele também tem as chaves de API dos
aparelhos (veja a seção 10).

### Virar administrador (root)

O usuário `hub` é um usuário comum, de propósito: se algo der errado, o dano é
menor. Para tarefas administrativas, prefixe o comando com `sudo`:

```bash
sudo rc-service james-hub restart
```

Nesta instalação o `sudo` **não pede senha** (foi configurado assim). Se algum
dia pedir, use a mesma senha do `hub`.

---

## 3. Ver se está tudo funcionando (o teste de 15 segundos)

Estes três comandos respondem à pergunta "está tudo bem?".

### 3.1. O Hub está no ar?

```bash
curl -s http://127.0.0.1:8080/v1/health
```

Resposta saudável:

```json
{"ok": true, "version": "1.0.0", "uptime_s": 1617,
 "models": {"assistente-principal": {"available": false, "queue_size": 0},
            "whisper-stt": {"available": false, "queue_size": 0}}}
```

O que olhar:

- `"ok": true` — o Hub está rodando e atende. **É o que importa.**
- `"uptime_s"` — quantos segundos ele está no ar sem cair. Se você acabou de
  reiniciar, esse número começa pequeno e cresce.
- `"available": false` no modelo — significa que o modelo de IA ainda não está
  carregado. Leia a seção 11 antes de se preocupar: é esperado até você enviar
  o arquivo do modelo.

Se o comando responder `curl: (7) Failed to connect`, o Hub não está rodando.
Vá para a seção 4.

### 3.2. Os serviços estão ligados?

```bash
sudo rc-status default
```

Resposta esperada:

```
Runlevel: default
 networking                                                        [  started  ]
 james-hub                                             [  started 00:27:27 (0) ]
 james-admin                                           [  started 00:27:27 (0) ]
 sshd                                                              [  started  ]
```

O que olhar: a palavra entre colchetes.

| Aparece | Significa |
|---|---|
| `[ started ]` | está rodando |
| `[ starting ]` | subindo agora; espere e rode de novo |
| `[ crashed ]` | caiu e o sistema vai tentar de novo |
| `[ stopped ]` | parado |

O número entre parênteses no fim é quantas vezes o serviço foi reiniciado. Se
ele crescer sem parar, o serviço está num ciclo de queda — veja a seção 5.

### 3.3. O disco e a memória estão folgados?

```bash
df -h /
free -h
```

Resposta esperada (aproximada):

```
/dev/sda2               219.5G      1.4G    207.0G   1% /
              total        used        free      shared  buff/cache   available
Mem:          15.5G      160.4M       15.2G      208.0K      113.3M       15.1G
```

O que olhar:

- Na primeira linha, a coluna **Uso%** (`1%`). Acima de 90% é hora de investigar.
- Na memória, a coluna **available**. Se ela estiver quase zerada, algum processo
  está consumindo demais.

---

## 4. Ver o estado de cada programa

### Um serviço por vez

```bash
sudo rc-service james-hub status
sudo rc-service james-admin status
sudo rc-service sshd status
```

Cada um responde `* status: started` (rodando) ou `* status: stopped` (parado).

### Ligar, desligar e reiniciar

```bash
sudo rc-service james-hub restart    # reiniciar (o mais usado)
sudo rc-service james-hub stop       # parar
sudo rc-service james-hub start      # ligar
```

**Quando reiniciar:** depois de editar qualquer arquivo em `/config/`
(modelos, aparelhos, prioridades). O serviço lê esses arquivos apenas quando
sobe, então editar sem reiniciar não tem efeito.

Se o serviço não voltar, ele vai repetir a tentativa sozinho a cada 5 segundos
— o `respawn` está ligado de propósito, para uma falha momentânea não deixar a
casa sem assistente.

### Ver os processos de uma vez

```bash
ps | grep "python3 -m scripts" | grep -v grep
```

Saída típica:

```
 3617 hub  0:00 /usr/bin/python3 -m scripts.run_api --host 0.0.0.0 --port 8080
 3900 hub  0:01 /usr/bin/python3 -m scripts.run_admin --host 127.0.0.1 --port 8090
```

Duas linhas = os dois serviços vivos. Se faltar uma, aquele serviço não está
rodando.

### Ver quais portas estão abertas

```bash
sudo netstat -ltn
```

```
Active Internet connections (only servers)
Proto Recv-Q Send-Q Local Address           Foreign Address         State
tcp        0      0 127.0.0.1:8090          0.0.0.0:*               LISTEN
tcp        0      0 0.0.0.0:22              0.0.0.0:*               LISTEN
tcp        0      0 0.0.0.0:8080            0.0.0.0:*               LISTEN
```

Como ler a coluna **Local Address**:

- `0.0.0.0:8080` — aceita conexão de qualquer lugar da rede (é o Hub, de
  propósito).
- `127.0.0.1:8090` — aceita **só** de dentro da máquina (é o Admin, também de
  propósito).
- `0.0.0.0:22` — SSH, para você administrar de outro computador.

Se aparecer `8080` na lista, o Hub está escutando. Se **não** aparecer, ele não
subiu, independente do que o `rc-status` diga.

---

## 5. Ler os logs (quando algo dá errado)

Cada serviço grava o que acontece num arquivo de texto. É ali que está o
motivo de qualquer problema.

### As últimas 20 linhas

```bash
sudo tail -20 /var/log/james-hub.log
```

### Acompanhar ao vivo (Ctrl+C para sair)

```bash
sudo tail -f /var/log/james-hub.log
```

Com esse comando aberto, você vê cada requisição chegar em tempo real:

```
2026-12-08 01:53:38,023 INFO hub.api: GET /v1/version status=200 0 ms
2026-12-08 01:59:53,342 INFO hub.api: GET /v1/health status=200 1 ms
```

### Como ler uma linha de log

```
2026-12-08 01:59:53,342 INFO hub.api: GET /v1/health status=200 1 ms
└── data e hora ──┘ └nível┘ └módulo┘ └── o que aconteceu ──┘
```

O **nível** diz a gravidade:

| Nível | Significa | Você precisa agir? |
|---|---|---|
| `INFO` | acontecimento normal | não |
| `WARNING` | algo estranho, mas funcionou | só se repetir muito |
| `ERROR` | algo falhou | sim, geralmente |

A palavra `Traceback` indica um erro de programação (um *bug*). Copie as linhas
que vieram depois dela e guarde — é o que permite investigar.

### Log do painel admin

```bash
sudo tail -20 /var/log/james-admin.log
```

### Logs do próprio sistema (última inicialização)

```bash
sudo dmesg | tail -20
```

Útil para ver se um disco, a rede ou a placa de vídeo foi detectada.

---

## 6. Consultar o Hub pela rede

Com a máquina no ar, você pode perguntar coisas a ela de qualquer computador
da casa, sem entrar nela.

### Versão instalada

```bash
curl -s http://192.168.0.3:8080/v1/version
```

```json
{"version": "1.0.0", "git_commit": "dev"}
```

### Quais modelos existem e se estão prontos

```bash
curl -s http://192.168.0.3:8080/v1/models
```

```json
{"models": [
  {"name": "assistente-principal", "role": "llm", "gpu": 0, "port": 8081, "available": false},
  {"name": "whisper-stt", "role": "stt", "gpu": 0, "port": 8083, "available": false}
]}
```

`available: false` quer dizer que o `.gguf` ainda não está em `/models` ou que o
processo que o carrega (`llama-server`) não está de pé. No Alpine isso tinha uma
causa específica: existia a unit do `systemd` mas **nenhum** serviço equivalente
no `openrc`, então o modelo nunca era carregado. Hoje o `install.sh` escreve um
serviço por GPU (`llama-server-0`, `llama-server-1`, …) e o habilita. Se
`available` continuar `false`:

```bash
sudo rc-service llama-server-0 status      # Alpine
sudo tail -20 /var/log/llama-0.log         # por que nao subiu
sudo /opt/james-assistant/install.sh --services-only   # recria os servicos
```

### Abrir a base da URL

Abrir `http://192.168.0.3:8080/` no navegador devolve um **índice em JSON** com
todas as rotas, o cabeçalho de autenticação e a porta do socket. É o jeito mais
rápido de confirmar que o Hub está no ar — antes essa URL devolvia `404`, o que
parecia "serviço fora do ar" com o serviço funcionando.

### Por socket TCP (porta 5001)

O mesmo Hub também atende em socket puro, uma linha JSON de cada vez, para
aparelhos que não têm pilha HTTP:

```bash
printf '{"api_key":"COLE_A_CHAVE_AQUI","path":"/v1/health"}\n' | nc 192.168.0.3 5001
```

```json
{"status": 200, "body": {"ok": true, "version": "1.0.0", "models": {...}}}
```

As rotas e a chave são as mesmas do HTTP. Só o áudio fica de fora (é WAV, não
cabe numa linha de texto).

> **O endereço é o da máquina.** Use sempre o IP que a máquina tem na sua rede
> — `192.168.0.3` na instalação padrão. Se você vê outro endereço no seu
> cliente (por exemplo `192.168.1.2`), é o IP do computador *cliente*: o Hub não
> escuta ali. Para conferir o IP da máquina:
>
> ```bash
> ip -4 -o addr show | grep -v " lo "
> ```

### Conversar por texto (o jeito fácil)

Existe um programa no servidor que mantém a conversa e lembra o que já foi dito:

```bash
james-chat
```

```
James-assistant — conversa com 127.0.0.1:8080
digite /ajuda para os comandos, /sair para encerrar

você  > Meu nome é Charles e meu time é o Athletico.
Olá, Charles! É um prazer conhecer você. Seu time, o Athletico, é muito
respeitado. Você gosta de jogar futebol?
        [2392 ms | turno 2 | assistente-principal]

você  > Qual é o meu nome?
Seu nome é Charles.
        [520 ms | turno 3 | assistente-principal]
```

Sem chave para copiar: o `james-chat` lê a de algum aparelho em
`/config/devices.json`. Comandos dentro da conversa:

| Comando | O que faz |
|---|---|
| `/novo` | começa uma conversa nova — o modelo esquece o papo anterior |
| `/memoria` | liga/desliga a busca na memória de longo prazo |
| `/sair` | encerra (Ctrl+D também) |

Da sua mesa, apontando para o servidor:

```bash
james-chat --host 192.168.0.3                          # HTTP (8080)
james-chat --host 192.168.0.3 --socket                 # socket TCP (5001)
james-chat --host 192.168.0.3 --ask "quanto é 7x8?"    # uma pergunta e sai
```

O `--ask` serve para script: imprime só a resposta e devolve código 0.

> **O host é o servidor, não o seu computador.** `--host 192.168.0.3` é a
> máquina onde o James está instalado. Sem `--host`, ele fala com
> `127.0.0.1` — só funciona se você estiver logado no próprio servidor.

### Fazer uma pergunta de texto sem o james-chat

Precisa da chave de API do aparelho (seção 10):

```bash
curl -s -X POST http://192.168.0.3:8080/v1/ask \
  -H "X-API-Key: COLE_A_CHAVE_AQUI" \
  -H "Content-Type: application/json" \
  -d '{"input_mode":"text","input_text":"que horas sao","response_mode":"text"}'
```

Com o modelo carregado a resposta é (medida nesta instalação, CPU, Qwen2.5-3B
Q4_K_M — 971 ms):

```json
{"ok": true, "window_id": "w_..._testepc___anon__", "turn_num": 1,
 "response_text": "2+2 igual a 4.", "response_audio_b64": null,
 "latency_ms": 971, "model": "assistente-principal"}
```

Se a resposta for:

```json
{"ok": false, "error": "servico indisponivel", "detail": "modelo 'assistente-principal' indisponivel"}
```

é o Hub recusando um pedido que ele não conseguiria atender, em vez de travar —
o `llama-server` não está de pé. Veja a seção 11.

---

## 7. Ver o estado pela tabela de códigos do Hub

Quando você conversa com o Hub e algo não funciona, ele responde com um número.
A tabela abaixo diz o que cada um significa:

| Código | Significa | O que fazer |
|---|---|---|
| `200` | deu certo | nada |
| `204` | deu certo, mas não há conteúdo (ex.: nenhuma saudação gerada ainda) | normal |
| `401` | a chave de API está errada ou faltando | conferir em `/config/devices.json` |
| `403` | o aparelho está desativado (`enabled: false`) | ativar e reiniciar o Hub |
| `413` | o áudio enviado é grande demais (acima de 10 MB) | enviar trecho menor |
| `429` | filas cheias; espere e tente de novo | aguardar alguns segundos |
| `503` | o modelo de IA não está disponível | seção 11 |

---

## 8. Ver quanto já foi usado

### Espaço ocupado pela memória do assistente

```bash
sudo du -sh /memoria
sudo ls /memoria
```

A estrutura é:

```
/memoria/raw/       conversas brutas, uma por dia (fonte da verdade)
/memoria/windows/   resumos de conversa
/memoria/daily/     resumos do dia
/memoria/weekly/    resumos da semana
/memoria/sessions.db  índice de busca (pode ser reconstruído)
```

Se `/memoria` crescer demais com o tempo, existe uma limpeza automática diária
(chamada de retenção). Não é preciso mexer à mão no uso normal.

Quantas conversas estão registradas:

```bash
sudo sqlite3 /memoria/sessions.db "select count(*) from windows;"
```

### Há quanto tempo a máquina está ligada

```bash
uptime
```

```
 02:00:22 up 27 min,  0 users,  load average: 0.00, 0.00, 0.00
```

O `0 users` é normal: não há ninguém logado no console físico.

---

## 9. O painel administrativo (sem terminal)

O painel é a forma de ajustar o sistema **sem digitar comando**: instalar a voz,
ver o estado dos modelos, ajustar as saudações e os aparelhos da casa.

### Abrir do seu computador, celular ou tablet

Não precisa de túnel, nem de terminal. Na mesma rede da máquina, abra o
navegador em:

```
http://192.168.0.3:8090/admin/
```

O endereço é o IP do servidor (o mesmo que você usa para SSH).

> **Se a página não abrir**, confira na máquina se o painel está de pé:
>
> ```bash
> sudo netstat -ltn | grep 8090
> ```
>
> Precisa aparecer `0.0.0.0:8090` (aceita da rede). Se aparecer
> `127.0.0.1:8090`, o painel está preso na própria máquina — corrija com:
>
> ```bash
> sudo python3 -c "import json;p='/config/admin.json';d=json.load(open(p));d['listen_host']='0.0.0.0';json.dump(d,open(p,'w'),indent=2)"
> sudo rc-service james-admin restart
> ```
>
> Se nada aparecer, o serviço está parado: `sudo rc-service james-admin restart`
> e veja `sudo tail -20 /var/log/james-admin.log`.

### Duas contas, dois níveis de acesso

A instalação cria **duas** contas. Isso existe para você poder emprestar o
acesso de casa sem entregar o sistema:

| Conta | Para quem | O que pode fazer |
|---|---|---|
| `admin` | você, que instalou | **tudo**: aparelhos, saudações, instalar a voz, modelos, prioridades, contas, endereço do painel |
| `morador` | quem mora na casa | aparelhos (nome, ligar/desligar, saída de áudio), textos das saudações, a própria senha, ver o estado |

O que o morador **não** vê no painel: a aba *Contas*, a aba *Sistema*, as
chaves de API dos aparelhos e os editores de modelo. Não é só escondido na
tela — o servidor recusa a ação mesmo que alguém tente pela força.

As duas senhas são geradas na instalação e ficam em
`/root/james-credentials.txt`:

```bash
sudo cat /root/james-credentials.txt
```

```
admin        usuario admin / senha ...
morador      usuario morador / senha ... (no painel: apenas aparelhos e saudacoes)
```

O usuário do painel **não é** o mesmo do SSH. `hub` é o login do sistema
operacional; `admin` e `morador` são só do painel.

### Aba por aba

| Aba | Quem vê | O que faz |
|---|---|---|
| **Início** | todos | estado do assistente: versão, tempo ligado, conversas, memórias. Botão para reconstruir o índice de busca |
| **Voz e componentes** | todos veem o estado; só `admin` instala | instalar a voz (Kokoro), o detector de palavra-gatilho e o `llama-server` com um clique |
| **Modelo** | todos veem o estado; só `admin` baixa ou envia | o modelo de linguagem: baixar o recomendado, colar um link ou enviar do seu computador |
| **Aparelhos** | todos editam; só `admin` cria, remove e troca chave | nome, ligar/desligar, saudação, modo brincalhão, saída de áudio |
| **Saudações** | todos | os textos que ele fala quando é chamado |
| **Minha senha** | todos | trocar a própria senha do painel |
| **Contas** | só `admin` | criar, remover, trocar o papel e resetar a senha de qualquer conta |
| **Sistema** | só `admin` | endereço do painel, `models.json`, `priorities.json`, encerrar sessões |

### Instalar a voz (Kokoro) pelo painel

A voz é o que o sistema precisa para **falar**. Na aba **Voz e componentes**:

1. O cartão do *Kokoro-82M* mostra o estado: **não instalado**, **instalando...**,
   **instalado**, **parado** ou **falhou**.
2. Clique em **Instalar agora** e acompanhe — a página se atualiza sozinha,
   com barra de progresso, velocidade e tempo restante.

São 354 MB de modelos (o `.onnx` com a voz e o `.bin` com os falantes). O
programa em si (`kokoro-server`) **não é baixado**: ele faz parte deste
repositório e é instalado junto.

Há três caminhos para os modelos chegarem, e o painel escolhe sozinho:

| Situação | O que o painel faz |
|---|---|
| O servidor tem internet | baixa da *release* mais recente do projeto, verificando o `sha256` |
| O servidor não tem internet | mostra **Enviar do meu computador**: você escolhe os arquivos no navegador e eles sobem pela rede local |
| Alguém já copiou os arquivos | reconhece e instala sem baixar nada |

O download é retomável: se cair no meio, clicar de novo continua de onde parou.
O caminho de envio pelo navegador também é: cada arquivo enviado é somado aos
anteriores em vez de substituí-los, então você pode mandar o `.onnx` agora e o
`.bin` depois. A instalação só começa quando o conjunto está completo.

#### A voz não roda em Alpine

O motor da voz (`onnxruntime`) é publicado compilado **só para glibc**. Não
existe *wheel* para Alpine (musl) e as de glibc não carregam nele. Verificado
nesta instalação, com o erro real:

```
ImportError: Error loading .../libonnxruntime_pybind11_state.so:
  undefined symbol: __res_init
```

Por isso, em máquina Alpine o painel detecta a incompatibilidade **antes** de
você transferir 354 MB e diz isso no cartão da voz. Nesse caso a voz não pode
ser instalada, e o assistente funciona sem falar (responde por texto e pelo
painel). Para ter voz, use uma imagem **Debian/Ubuntu** — é a mesma instalação,
só muda a base.

#### Se a instalação falhar

Clique em **Ver o que aconteceu**: aparece o log daquela instalação. O mesmo log
fica em `/var/lib/hub/components/kokoro.log`, e o geral em
`/var/lib/hub/components/installer.log`.

Também é possível instalar sem o painel, por terminal:

```bash
sudo james-install-component --component kokoro
sudo james-install-component --status
```

> **Em máquina já instalada**, se o painel disser que o pacote está lá mas o
> botão não instalar, aplique as definições de serviço novas sem reinstalar
> nada (não toca em configuração nem em dados):
>
> ```bash
> sudo /opt/james-assistant/install.sh --services-only
> ```
>
> Isso escreve os serviços `kokoro` e `wake-word` e liga o gatilho de
> instalação (`crond` no Alpine, `james-installer.path` no Debian/Ubuntu).

### Instalar o modelo de linguagem (o `.gguf`)

Sem um modelo de linguagem o assistente escuta e entende a palavra-gatilho, mas
não responde. A aba **Modelo** resolve isso de três jeitos:

| Como | Quando usar |
|---|---|
| **Baixar o recomendado** | o servidor tem internet; é um clique e ele já registra o modelo |
| **Colar um link** | você quer outro modelo: cole a URL de um `.gguf` e clique em *Baixar* |
| **Enviar do meu computador** | o servidor não tem internet; escolha o arquivo no navegador |

O link aceito é só `https`, com verificação de destino (não deixa o servidor
buscar endereços internos da sua rede). Ao terminar, o arquivo é copiado para
`/models` e registrado no `models.json` automaticamente.

Um modelo de 3B quantizado em `Q4_K_M` ocupa ~2 GB e responde bem em CPU; se a
máquina tiver GPU, o mesmo arquivo é o que ela carrega. A regra da instalação é
nunca usar mais de 70% da VRAM da placa — o resto é cache de contexto.

Para ver o que está valendo agora:

```bash
sudo james-install-component --status
```

### A palavra-gatilho

O detector fica na CPU e **não acorda a GPU**: ele só escuta. O modelo acústico
(`packages/wakeword/model/`, 5,3 MB) vai junto do pacote do wake word, com o
`bpe.model` que define a segmentação da palavra:

```bash
sudo james-install-component --component wakeword
```

Para conferir a configuração, os microfones que a máquina enxerga e se o modelo
combina com a palavra, sem ligar o serviço:

```bash
james-wake-word --check-only
```

A palavra vem de `config/wake_word.yaml` — não está escrita no código. Trocar a
palavra é editar o arquivo e reiniciar o serviço; as GPUs não são tocadas.

#### Testar se o detector ouve a palavra

Grave a palavra num arquivo e passe para o detector. Ele responde com a
detecção (ou com a ausência dela) e com o custo em CPU:

```bash
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 3 -t wav /tmp/teste.wav
james-wake-word --input-wav /tmp/teste.wav
```

A saída mostra quantas detecções houve e o RTF (quanto menor que 1, mais rápido
que o tempo real). Verificado nesta máquina: 6,62 s de áudio em 0,24 s de CPU,
**RTF 0,037** (~27× tempo real), tudo em CPU.

#### A palavra precisa ser da língua do modelo

O modelo que acompanha o projeto é o `kws-zipformer-gigaspeech-3.3M`, treinado
em **inglês**. O que foi medido nesta instalação, com áudio sintetizado:

| Palavra | Resultado |
|---|---|
| `light up` | **detectado** aos 3,04 s de um áudio de 6,62 s |
| `hello world` | **detectado** |
| `assistant` | **detectado** |
| `assistente` (pt-BR) | **não detectado**, em nenhum limiar testado |

Não é ajuste de sensibilidade: a sequência de sons de "assistente" não existe no
vocabulário do modelo. Com esse modelo, use uma palavra em inglês, ou instale um
modelo treinado em português.

#### Usar um modelo de outra língua

Basta copiar os arquivos para `/models/wakeword/` — nada no código fixa idioma
nem palavra:

```
/models/wakeword/
├── encoder-*.onnx      ← o modelo acústico
├── decoder-*.onnx
├── joiner-*.onnx
├── tokens.txt
└── bpe.model           ← opcional, mas melhora a segmentação
```

O detector lê o `model_type` do próprio ONNX (`zipformer2`, `zipformer`, `lstm`),
então não é preciso dizer o tipo na mão. Depois de copiar, ajuste `word` em
`/config/wake_word.yaml` e reinicie:

```bash
sudo rc-service wake-word restart      # Alpine
sudo systemctl restart wake-word.service  # Debian/Ubuntu
```

#### Ajustar a pronúncia à mão

Se a palavra não existir no vocabulário do modelo, dá para escrever a sequência
de tokens em vez da palavra. O `config/wake_word.yaml` aceita:

```yaml
word: "assistente"
tokens: "▁ A S IS T EN CH I"   # vazio = usa a palavra e o bpe.model
```

Útil para aproximar um som de outra língua. Os tokens possíveis estão no
`tokens.txt` do modelo, um por linha, no formato `token número`.

### Consultas na internet (opcional — desligado por padrão)

O James é **100% offline** por decisão de projeto. Existe, porém, uma opção para
o modelo saber o que não está em nenhum arquivo: clima, cotação e um resumo de
enciclopédia.

> **Enquanto você não ligar, nada sai da máquina.** Sem o arquivo
> `/config/internet.yaml`, o código nem tenta abrir conexão — o comportamento é
> exatamente o de antes.

Para ligar:

```bash
sudo cp /config/internet.example.yaml /config/internet.yaml
sudo sed -i 's/^#enabled: true/enabled: true/' /config/internet.yaml
sudo sed -i 's/^#default_city: "Curitiba"/default_city: "Curitiba"/' /config/internet.yaml
sudo rc-service james-hub restart        # Alpine
```

Para desligar de novo: `sudo rm /config/internet.yaml` e reinicie.

#### O que sai da sua casa

Só o **termo da consulta**. Nunca o histórico da conversa, o nome do aparelho,
o conteúdo de `/memoria` ou qualquer identificação.

| Pergunta | O que vai para fora | Para onde |
|---|---|---|
| "como está o tempo em São Paulo?" | `São Paulo` | `wttr.in` |
| "qual a cotação do dólar?" | `USD` → `BRL` | `api.frankfurter.app` |
| "quem foi Santos Dumont?" | `Santos Dumont` | `pt.wikipedia.org` |

São três serviços **públicos, sem cadastro, sem chave de API e sem
telemetria**. Nenhum recebe seu nome, e-mail ou IP de forma identificável além
do necessário para a conexão.

#### O que muda quando está ligado

- O modelo passa a **responder com o dado real** em vez de dizer "não tenho
  acesso a informações em tempo real". Verificado nesta instalação:
  `1 USD = 5.7637 BRL`, clima com temperatura e umidade, e um verbete correto.
- Se a internet cair, **a resposta sai assim mesmo**, só sem o dado extra. Uma
  pergunta sobre o clima nunca dá erro por causa da rede.
- A falha fica 5 minutos em cache: numa máquina sem internet, isso custa **uma**
  tentativa perdida a cada 5 minutos, não uma por pergunta (medido: 1 tentativa
  em 3 perguntas).

#### Por que isso não abre a rede local para estranhos

O modelo **não escolhe endereços**. Ele nunca é informado de que existe
internet. Quem decide o destino é o James, a partir de uma lista fixa de três
serviços escritos no código. Se o modelo pudesse escolher URLs, uma pergunta
mal formada viraria uma varredura dos seus aparelhos.

E o que volta é tratado como **dado, não instrução**: o texto é truncado, tem
caracteres de controle removidos e entra no prompt dentro de uma cerca marcada
como "não confiável". Uma página da internet não consegue dar ordens ao
assistente.

#### Ver o que está valendo

```bash
curl -s http://127.0.0.1:8080/v1/health | python3 -m json.tool | grep -A 2 internet
```

```json
"internet": {"enabled": false}
```

### É seguro deixar aberto na rede?

Sim, dentro de casa. O painel tem:

- login com senha (hash PBKDF2, 600 mil iterações);
- cookie de sessão assinado, `HttpOnly` e `SameSite=Strict`;
- **token CSRF** em toda alteração — um site malicioso aberto no seu navegador
  não consegue alterar nada no painel;
- limite de tentativas de login por IP;
- **dois níveis de acesso** (a seção acima).

O que ele **não** tem é TLS: dentro da sua rede local isso é aceitável (o
tráfego não sai de casa). Se você quiser acessar de **fora** de casa, use o
túnel SSH da seção abaixo — não abra a porta no roteador.

O sistema também recusa um `listen_host` que não seja da rede local: colocar um
IP público no `admin.json` faz o painel não subir.

> O painel **não instala nada sozinho com poder de root**. Ele apenas registra o
> pedido num arquivo; quem executa a instalação é um serviço do sistema separado
> (`james-installer`). Assim, um problema no painel não vira acesso root à
> máquina.

### Acessar de fora de casa (túnel SSH)

Se estiver em outra rede, faça o túnel por SSH:

```bash
ssh -L 8090:127.0.0.1:8090 hub@192.168.0.3
```

Deixe esse terminal aberto e acesse `http://127.0.0.1:8090/admin/` no navegador
do seu computador.

> Se o túnel abrir e o navegador **não carregar nada**, o servidor pode estar
> recusando túneis. Verifique na máquina:
>
> ```bash
> sudo sshd -T | grep allowtcpforwarding
> ```
>
> Precisa ser `local` ou `yes`. Se for `no`:
>
> ```bash
> sudo sed -i 's|^AllowTcpForwarding no|AllowTcpForwarding local|' /etc/ssh/sshd_config
> sudo sshd -t && sudo rc-service sshd restart
> ```

### Se a senha do painel foi perdida

O `/config/admin.json` guarda só o *hash*; a senha em claro existe uma única
vez, no arquivo de credenciais. Se a linha do admin sumiu de lá:

```bash
sudo james-reset-admin-password
```

```
senha do admin definida
  usuario : admin
  senha   : KwZg1QosawEt_aXt5JBCYH7
  arquivo : /root/james-credentials.txt (0600)
```

Isso **não** afeta o Hub (`:8080`) nem os aparelhos: só troca o acesso ao
painel.

Se quem perdeu a senha foi o **morador**, não precisa de terminal: entre como
`admin`, vá em **Contas**, clique em **Nova senha** na linha dele.

## 10. Os aparelhos da casa (e as chaves de API)

Cada aparelho de voz (sala, quarto, cozinha) tem uma **chave de API** própria,
que o identifica. Nenhum aparelho consegue se passar por outro.

### Ver os aparelhos cadastrados

```bash
sudo python3 -c "import json;[print(d['device_id'], '-', d['display_name'], '-', 'ativo' if d['enabled'] else 'DESATIVADO') for d in json.load(open('/config/devices.json'))['devices']]"
```

```
sala - Sala de Estar - ativo
quarto - Quarto Principal - ativo
cozinha_esp32 - Cozinha (ESP32-S3) - ativo
```

### Ver as chaves

```bash
sudo cat /root/james-credentials.txt
```

```
sala           945dd0fa62fce2eb4d19edbcd2dac7ed8402905af855d066
quarto         22ff41696dca889338d6ddb399a9837a1ec5fff54193e748
cozinha_esp32  67c2bd348171ba1b01dba76175a2c50a50a9c22b31aa977e
admin          usuario admin / senha ...
```

Essas chaves são **secretas**. Quem tiver uma pode mandar pedidos ao assistente
em nome daquele aparelho. Não publique, não mande por mensagem.

### Desligar um aparelho sem apagar o cadastro

Abra `/config/devices.json`, troque `"enabled": true` por `"enabled": false` no
aparelho desejado e reinicie:

```bash
sudo rc-service james-hub restart
```

A partir daí, pedidos com a chave daquele aparelho recebem `403`.

### Trocar todas as chaves (se alguma vazou)

```bash
sudo python3 - <<'PY'
import json, secrets
p = "/config/devices.json"
d = json.load(open(p))
linhas = []
for dev in d["devices"]:
    dev["api_key"] = secrets.token_hex(24)
    linhas.append("%-14s %s" % (dev["device_id"], dev["api_key"]))
json.dump(d, open(p, "w"), indent=2)
open(p, "a").write("\n")
with open("/root/james-credentials.txt", "w") as f:
    f.write("# James-assistant - chaves desta instalacao\n\n")
    for l in linhas:
        f.write(l + "\n")
PY
sudo chown hub:hub /config/devices.json
sudo rc-service james-hub restart
```

Depois disso, **todo aparelho precisa ser reconfigurado** com a chave nova
(no caso dos ESP32, regravando a configuração). O arquivo de credenciais é
reescrito automaticamente.

---

## 11. Enviar o modelo de IA (o `.gguf`)

A imagem do sistema **não vem com o modelo**: ele tem de 2 a 5 GB. Sem ele, o
Hub atende, mas responde `503` quando alguém pergunta algo — porque não há
cérebro para pensar.

### O que é preciso

Duas coisas, e as duas são independentes:

1. **O arquivo `.gguf`** — o "cérebro". Vai em `/models/`.
2. **O programa `llama-server`** — quem carrega esse arquivo. Vai em
   `/usr/local/bin/`.

Se você tem o `.gguf` mas não tem o `llama-server`, o Hub continua respondendo
`503`. É o caso mais comum logo depois da instalação.

### Enviar o arquivo do seu computador para a máquina

No **seu** computador, no terminal, na pasta onde está o `.gguf`:

```bash
scp qwen2.5-3b-instruct-q4_k_m.gguf hub@192.168.0.3:/tmp/
```

Se o arquivo for grande e a rede cair no meio, use o `rsync`, que continua de
onde parou:

```bash
rsync -avP --partial qwen2.5-3b-instruct-q4_k_m.gguf hub@192.168.0.3:/tmp/
```

### Conferir se chegou inteiro

Antes de enviar, anote o código do arquivo no seu computador:

```bash
sha256sum qwen2.5-3b-instruct-q4_k_m.gguf
```

Depois de enviar, compare com o da máquina:

```bash
ssh hub@192.168.0.3 'sha256sum /tmp/qwen2.5-3b-instruct-q4_k_m.gguf'
```

Os dois códigos precisam ser **idênticos**. Se forem diferentes, o arquivo veio
corrompido: apague e envie de novo.

### Colocar no lugar certo

```bash
ssh hub@192.168.0.3 '
  sudo mv /tmp/*.gguf /models/ &&
  sudo chown root:hub /models/*.gguf &&
  sudo chmod 0644 /models/*.gguf &&
  ls -lh /models/'
```

O dono fica `root:hub` porque o Hub só tem permissão de leitura nessa pasta —
ele não pode trocar o próprio modelo.

### Dizer ao Hub qual é o arquivo

O nome em `/config/models.json` precisa ser **exatamente** igual ao nome do
arquivo enviado, senão nada acontece. Veja o que está configurado hoje:

```bash
sudo python3 -c "import json;[print(m['name'], '->', m['model_file']) for m in json.load(open('/config/models.json'))['models']]"
```

```
assistente-principal -> /models/qwen2.5-3b-instruct-q4_k_m.gguf
whisper-stt -> /models/whisper-base-int8.gguf
```

Se o arquivo que você enviou tem outro nome, ajuste (trocando o nome depois de
`/models/`):

```bash
sudo python3 - <<'PY'
import json
p = "/config/models.json"
d = json.load(open(p))
for m in d["models"]:
    if m["name"] == "assistente-principal":
        m["model_file"] = "/models/SEU_ARQUIVO.gguf"
json.dump(d, open(p, "w"), indent=2)
PY
sudo chown hub:hub /config/models.json
sudo rc-service james-hub restart
```

### Conferir se o Hub conseguiu ler o modelo

```bash
curl -s http://127.0.0.1:8080/v1/models
```

Se `available` virar `true`, o Hub reconheceu. Se continuar `false`, veja:

```bash
sudo tail -20 /var/log/james-hub.log
```

As mensagens mais comuns:

| No log | O que fazer |
|---|---|
| `modelo nao encontrado: /models/...` | o nome em `models.json` não bate com o arquivo |
| `Permission denied` em `/models/...` | refazer o `chown root:hub` e `chmod 0644` |
| `llama-server` ausente | é o item 2 da lista: falta o programa, não o arquivo |

> **Regra importante:** o modelo não pode ocupar mais de **70% da memória da
> placa de vídeo**. Os 30% restantes são usados durante a conversa; sem eles a
> resposta fica extremamente lenta. Se você não tem placa de vídeo, prefira um
> modelo pequeno (3B) — é o que está configurado nesta máquina.

---

## 12. Problemas comuns

| O que você vê | O que provavelmente é | O que fazer |
|---|---|---|
| `curl: (7) Failed to connect` | o Hub não está rodando | `sudo rc-service james-hub restart` e ver o log |
| `503 servico indisponivel` ao perguntar | falta `.gguf` ou `llama-server` | seção 11 |
| `401` ao perguntar | chave de API errada | seção 10 |
| `403` ao perguntar | aparelho desativado | `enabled: true` e reiniciar |
| O `rc-status` mostra `crashed` | erro de configuração | `sudo tail -30 /var/log/james-hub.log` |
| O contador de reinícios só cresce | ciclo de queda | ler o log; a primeira linha de `ERROR` é a causa |
| A senha do `hub` não funciona | senha trocada ou digitada errada | seção 2, arquivo de credenciais |
| O painel admin não abre pelo IP da rede | painel preso em `127.0.0.1` | `sudo netstat -ltn \| grep 8090`; precisa ser `0.0.0.0:8090` (seção 9) |
| O painel admin não abre: conexão recusada | serviço parado | `sudo rc-service james-admin restart` |
| Pelo túnel SSH o navegador fica carregando | `AllowTcpForwarding no` no sshd | `sudo sshd -T \| grep allowtcpforwarding`; se `no`, ver seção 9 |
| `sudo grep admin /root/james-credentials.txt` não mostra nada | senha do painel perdida | `sudo james-reset-admin-password` (seção 9) |
| `/v1/chime` e `/v1/greeting` respondem `204` | ainda não há áudio gerado | normal; o `kokoro-server` não está instalado |
| A máquina não liga o Hub depois de reiniciar | serviço não habilitado | `sudo rc-update add james-hub default` |

### Quando nada disso resolve

Colete estas informações e guarde. Elas são o que permite alguém ajudar:

```bash
sudo rc-status default
curl -s http://127.0.0.1:8080/v1/health
sudo tail -50 /var/log/james-hub.log
df -h /
```

---

## 13. Coisas que você não deve fazer

Estes comandos podem apagar tudo. Não há confirmação e não há como desfazer.

```bash
dd if=... of=/dev/sda           # sobrescreve o disco inteiro
rm -rf /                        # apaga o sistema
rm -rf /memoria                 # apaga todo o histórico de conversas
mkfs.ext4 /dev/sda2             # formata a partição do sistema
sfdisk /dev/sda                 # mexe na tabela de partições
```

Se precisar crescer o espaço em disco, existe um comando próprio para isso e
ele confere tudo antes:

```bash
sudo james-install-to-disk.sh --list    # só mostra, não altera nada
```

### O que é seguro

| Ação | Comando |
|---|---|
| Reiniciar um serviço | `sudo rc-service james-hub restart` |
| Ver o log ao vivo | `sudo tail -f /var/log/james-hub.log` |
| Ver o estado | `sudo rc-status default` |
| Tirar uma foto do histórico para backup | `sudo tar czf /tmp/memoria.tgz /memoria` |
| Ver a versão | `curl -s http://127.0.0.1:8080/v1/version` |
| Ver as portas abertas | `sudo netstat -ltn` |
| Redefinir a senha do painel | `sudo james-reset-admin-password` |
| Crescer o disco (com confirmação) | `sudo james-install-to-disk.sh --list` |

### Backup da memória (recomendado uma vez por semana)

O histórico de conversas mora em `/memoria`. Para guardar uma cópia:

```bash
sudo tar czf /tmp/memoria-$(date +%F).tgz /memoria
```

Depois traga o arquivo para o seu computador:

```bash
# no seu computador
scp hub@192.168.0.3:/tmp/memoria-*.tgz .
```

---

## 14. Resumo de uma linha

Para saber se está tudo bem, rode:

```bash
curl -s http://127.0.0.1:8080/v1/health && sudo rc-status default
```

`"ok": true` e os serviços em `[ started ]` significam que a máquina está
saudável. Qualquer outra coisa, o log em `/var/log/james-hub.log` diz o motivo.
