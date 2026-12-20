# A palavra-gatilho (*wake word*) — tutorial completo

Este é o tutorial mais detalhado do projeto, porque a palavra-gatilho é a parte
que mais confunde: ela **funciona sem dar erro nenhum mesmo quando não ouve
nada**. O serviço aparece como `started`, o log não mostra falha, e o assistente
simplesmente nunca é chamado.

Se você chegou aqui porque "chamo e nada acontece", leia a
[seção 8](#8-quando-não-funciona) primeiro e depois volte.

---

## 1. O que é a palavra-gatilho

A palavra-gatilho é o som que **acorda** o assistente. Nos aparelhos comerciais
é "Alexa", "Ok Google", "Hey Siri". Aqui é o que você escrever em
`/config/wake_word.yaml` — por padrão, **`james`** (`sensitivity: 0.3`).

`James` é uma palavra inglesa (o nome do mordomo), e o modelo acústico que vem
no projeto é treinado em inglês. Foi uma escolha prática: como o seu cérebro
reconhece o nome, ele funciona com a pronúncia em português também — nesta
máquina a sua voz real dizendo "James" foi medida e detectada. Uma palavra
portuguesa como "assistente" **não** funciona com esse modelo (seção 6).

Sem ela, o microfone teria que estar sempre transmitindo áudio para o modelo de
linguagem, o que gastaria GPU o tempo todo e enviaria tudo o que se fala na casa
para um modelo. Com ela, o sistema fica num estado barato:

```
silêncio / conversa normal
        │
        │  (CPU, um modelo minúsculo de 5 MB)
        ▼
   "james" detectado
        │
        │  captura o comando no mesmo microfone (5 s de espera + 1 s de silêncio)
        ▼
   FIFO /run/wake-word/event.pipe (JSON + audio_path)
        │
        │  voice-loop.service
        ▼
   Hub /v1/ask (Whisper STT -> LLM -> Kokoro TTS) -> aplay/pw-play
        │
        │  janela de conversa: escuta o proximo comando sem "james"
        │  ate silencio (silence_timeout_s) ou despedida (goodbye_words)
        ▼
   volta a esperar "james"
```

Com a **janela de conversa contínua** (padrão), você diz “james” uma vez para
abrir a conversa; depois de cada resposta o detector grava e envia o próximo
comando sozinho, todos na mesma janela do Hub (com histórico). A janela fecha
após `silence_timeout_s` (padrão 60 s) sem fala ou quando você diz uma
`goodbye_words` — e então o detector volta a exigir “james”. Detalhes na
seção 2 e no [tutorial-ubuntu.md](tutorial-ubuntu.md#11-conversa-por-voz-local-whisper-stt--voice-loop).

Duas consequências práticas dessa arquitetura:

1. **O detector roda na CPU e não acorda a GPU.** Ele é um modelo acústico de
   ~5 MB que roda a ~27× o tempo real. Pode ficar ligado meses.
2. **Ele não "ouve" palavras do jeito que você ouve.** Ele reconhece uma
   *sequência de sons* que aprendeu durante o treino. É por isso que a
   [seção 6](#6-por-que-a-palavra-precisa-ser-da-língua-do-modelo) existe: uma
   palavra de outro idioma simplesmente não está no repertório dele.

---

## 2. Como o sistema está montado

Cinco peças, cada uma com um papel:

```
 microfone (/dev/snd)
        │
        │  arecord  (alsa-utils no Ubuntu)
        ▼
 PCM 16 kHz mono, em pedaços de 100 ms
        │
        │  james-wake-word  (script do repositório)
        ▼
 sherpa-onnx  (API C, via ctypes)
 modelo acústico em /models/wakeword/
 + palavras em token BPE
        │
        │  quando detecta: captura o comando (mesmo arecord)
        ▼
 FIFO /run/wake-word/event.pipe   →   uma linha JSON (com audio_path)
        │
        │  voice-loop.service (lê o FIFO)
        ▼
 Hub /v1/ask (Whisper STT -> LLM -> Kokoro TTS)   →   aplay / pw-play
```

### O que é cada arquivo

| Caminho | O que é |
|---|---|
| `/usr/local/bin/james-wake-word` | o programa que junta tudo (era `sherpa-onnx-wake`) |
| `/models/wakeword/` | o modelo acústico e o vocabulário |
| `/config/wake_word.yaml` | a palavra, a sensibilidade, o microfone (e a captura do comando) |
| `/usr/local/lib/james-wakeword/` | bibliotecas do sherpa-onnx e do onnxruntime |
| `arecord` | gravador do microfone (Ubuntu: `/usr/bin/arecord` do `alsa-utils`; Alpine: `/usr/local/bin/arecord` do pacote `audio`) |
| `/run/wake-word/event.pipe` | por onde o evento de detecção sai |
| `/run/wake-word/command-*.wav` | o comando falado gravado em RAM (`tmpfs`) pelo detector |
| `/run/voice/ready` | marcador do `voice-loop.service` ativo (habilita a captura do comando) |
| `/run/voice/request` | marcador enquanto o `voice-loop` pergunta ao Hub e toca a resposta |
| `/run/voice/close` | marcador criado pelo `voice-loop` quando a resposta é uma despedida (`window_closed: true`); o `wake-word` o consome e fecha a janela |
| `/var/log/wake-word.log` | o log do serviço (no systemd: `journalctl -u wake-word`) |

### O evento que ele publica

Cada detecção escreve **uma linha JSON** no FIFO. O primeiro comando (após a
palavra-gatilho) leva `"conversation": "start"` e `window_ttl_s`; os comandos
seguintes da janela de conversa levam `"conversation": "continue"` e não têm
`detected`:

```json
{"event": "wake_word", "word": "james", "detected": "james",
 "ts": 1765000000.123, "source": "sherpa-onnx", "conversation": "start",
 "audio_path": "/run/wake-word/command-1797785313322.wav",
 "audio_format": "wav", "sample_rate": 16000, "window_ttl_s": 60.0}
```

```json
{"event": "wake_word", "word": "james",
 "ts": 1765000060.456, "source": "sherpa-onnx", "conversation": "continue",
 "audio_path": "/run/wake-word/command-1797785370456.wav",
 "audio_format": "wav", "sample_rate": 16000, "window_ttl_s": 60.0}
```

Sem comando falado (só “James” e silêncio), o evento sai **sem** `audio_path` e
o `voice-loop` apenas ignora.

> **Quem lê o FIFO é o `voice-loop.service`**, não o Hub diretamente: ele pega
> o `audio_path`, autentica com a chave do aparelho `local` e chama
> `POST /v1/ask` com `input_mode=audio` + `response_mode=audio`, depois toca o
> WAV devolvido com `aplay` (ALSA) ou `pw-play` (PipeWire). No primeiro turno
> (`conversation=start`, ou ausente) ele acrescenta `new_window: true`; nos
> turnos `conversation=continue` **não** acrescenta, então a conversa segue na
> mesma janela do Hub. Sem o `voice-loop.service` ativo (`/run/voice/ready` não
> existe), o detector apenas detecta e publica o evento como antes, sem capturar
> o comando. O fluxo completo (instalar Whisper STT, aparelho `local`, saída de
> áudio por placa) está na **seção 11 do
> [tutorial-ubuntu.md](tutorial-ubuntu.md#11-conversa-por-voz-local-whisper-stt--voice-loop)**.

---

## 3. Instalar

```bash
sudo james-install-component --component wakeword
```

Isso instala, de uma vez:

- o programa e as bibliotecas (de `/opt/james-assistant/packages/wakeword/`,
  **sem baixar nada**);
- o modelo acústico padrão em `/models/wakeword/` (o `kws-zipformer-gigaspeech-3.3M`,
  treinado em **inglês**);
- o pacote de áudio, se ainda não estiver (no Ubuntu, `arecord` vem do
  `alsa-utils` do sistema; no Alpine, do pacote `audio`);
- o serviço no gerenciador (`rc-service` no Alpine, `systemctl` no Ubuntu).

A configuração padrão que acompanha o projeto já usa a palavra **`james`** com
`sensitivity: 0.3`.

Conferir:

```bash
sudo james-install-component --status
```

```
wakeword   installed  instalado
audio      installed  instalado
```

Acorde o serviço:

```bash
# Alpine
sudo rc-service wake-word start

# Ubuntu
sudo systemctl start wake-word.service
```

Ele volta sozinho no próximo boot (já está habilitado).

---

## 4. O arquivo de configuração, linha por linha

`/config/wake_word.yaml`:

```yaml
word: "james"
model_dir: "/models/wakeword"
sensitivity: 0.3
tokens: ""
device: ""
command_capture: true
# command_lead_s: 5.0      # espera a fala comecar depois do wake word
# command_silence_s: 1.0   # silencio que encerra o comando
# command_max_s: 12.0      # teto absoluto da gravacao
conversation_window: true
silence_timeout_s: 60
goodbye_words:
  - "tchau"
  - "pode parar"
  - "obrigado, era isso"
```

| Campo | O que faz |
|---|---|
| `word` | a palavra ou frase que acorda o assistente. **Não está no código** — é aqui que você troca |
| `model_dir` | pasta do modelo acústico (`encoder`/`decoder`/`joiner` + `tokens.txt`) |
| `sensitivity` | de `0.01` a `0.99`: quanto maior, mais fácil disparar (e mais falso positivo) |
| `tokens` | opcional: escreve a pronúncia à mão, em vez de derivar de `word` |
| `device` | opcional: qual microfone usar (`plughw:0,0`, `hw:1,0`, `default`) |
| `command_capture` | `true` (padrão): se o `voice-loop` estiver ativo, grava o comando após a palavra e publica `audio_path`; `false` volta ao comportamento só-detector |
| `command_lead_s` | segundos que espera a fala começar após o wake (padrão 5) — vale para o primeiro comando |
| `command_silence_s` | silêncio que encerra o comando (padrão 1 s) |
| `command_max_s` | teto da gravação do comando (padrão 12 s de gravação; não limita a espera pela fala) |
| `conversation_window` | `true` (padrão): depois da primeira resposta, escuta o próximo comando sem exigir a palavra-gatilho, até `silence_timeout_s` de silêncio ou uma `goodbye_words`; `false` volta a exigir “james” a cada comando |
| `silence_timeout_s` | 1 a 600 s (padrão 60): silêncio que encerra a janela de conversa depois de cada resposta (e `window_ttl_s` enviado ao Hub); no modo janela também é a espera máxima pelo próximo comando |
| `goodbye_words` | lista de frases que encerram a janela na hora; lida pelo **Hub** no mesmo arquivo (`tchau`, `pode parar`, `obrigado, era isso`) — comparação sem caixa/acento/pontuação; lista vazia desliga; reinicie `hub.service` depois de mudar |

### Sobre a sensibilidade

O número é o **limiar de confiança**. O modelo calcula, a cada 100 ms, o quão
parecido o som é com a palavra; se passar do limiar, dispara.

| Valor | Comportamento |
|---|---|
| `0.9` | quase nunca dispara; só com pronúncia perfeita |
| `0.6` | conservador — bom para ambiente ruidoso |
| `0.3` | padrão do `james` com o modelo em inglês; medido com a sua voz real e sem falsos positivos |
| `0.2` | sensível; use se a sua voz estiver mais longe do microfone |
| `0.05` | dispara com qualquer coisa parecida |

Se você está **testando se o modelo ouve**, use `0.1` ou menos. Se está usando
no dia a dia, suba até parar de ter falso positivo.

> O limiar **não resolve idioma**. Uma palavra que não existe no vocabulário do
> modelo não dispara nem com `0.01`. Isso é a seção 6.

---

## 5. Testar: o detector ouve a palavra?

Esta é a parte que evita horas de confusão. Em vez de ficar falando na frente da
máquina, grave a palavra e entregue o arquivo.

### Passo 1 — descubra o microfone

```bash
james-wake-word --check-only
```

```
INFO sherpa_wake: palavra 'james' segmentada em 3 token(s): ▁JA ME S
INFO sherpa_wake: palavra-gatilho: 'james' (palavra do yaml) | familia: zipformer2 | limiar: 0.30
INFO sherpa_wake: configuracao valida (--check-only)
INFO sherpa_wake: detector: zipformer2 (biblioteca /usr/local/lib/james-wakeword/libsherpa-onnx-c-api.so)
INFO sherpa_wake: vocabulario: so maiusculas (ingles, ou corpus em caixa alta)
WARNING sherpa_wake: o modelo tem vocabulario em ingles e a palavra 'james' foi montada com os tokens desse vocabulario. ...
INFO sherpa_wake: microfones: pipewire=0, alsa=2
INFO sherpa_wake:   alsa: card 0: PCH [HDA Intel PCH], device 0: ALC662 rev1 Analog [...]
INFO sherpa_wake:   alsa: card 0: PCH [HDA Intel PCH], device 2: ALC662 rev1 Alt Analog [...]
```

Note a ordem: `vocabulario:` e o `WARNING` vêm **depois** de `configuracao valida`.

O `WARNING` sobre vocabulário em inglês é **genérico**: aparece para qualquer
palavra com este modelo, e diz que se a palavra não for inglesa provavelmente
não vai disparar. Com `james` **é esperado** — a palavra é inglesa, está no
repertório do modelo e foi medida como detectável (voz real e sintetizada). O
que importa é a linha `segmentada em 3 token(s): ▁JA ME S` e o limiar
`0.30`. Se a palavra fosse `assistente`, o mesmo aviso seria o diagnóstico de
que ela foi montada letra a letra (`▁AS S IST ENT E`) e não vai disparar
(seção 6).

Se o vocabulário do modelo for em português, ele mostra
`vocabulario: com acentos (nao-ingles)` (ou `minusculas` para os modelos FLA) e
o aviso se cala ou muda.

> **A leitura do vocabulário é um palpite, e agora ela diz onde está chutando.**
> Acento é prova: `Ã` e `Ç` não existem em vocabulário inglês, então um único
> pedaço acentuado já decide que o modelo **não** é inglês — o log mostra
> `vocabulario: com acentos (nao-ingles)` e o `WARNING` fica calado.
> Caixa, por outro lado, **não** decide nada: um corpus Kaldi em português
> costuma vir todo em maiúscula (`ASSISTENTE`, `AÇÃO`), idêntico ao do
> gigaspeech. Nesse caso o log mostra
> `so maiusculas (ingles, ou corpus em caixa alta)` e o `WARNING` aparece mesmo
> que o modelo seja português — se você treinou o pack com transcrições em
> caixa alta **e sem acento**, ignore o aviso. Manter os acentos no corpus (o
> que você quer de qualquer forma, por causa de `coração`, `ação`, `não`) faz o
> detector acertar a própria língua.

Se em vez disso aparecer:

```
ERROR sherpa_wake: nem pw-cat nem arecord estao instalados
```

```bash
sudo james-install-component --component audio
```

Se aparecer `no soundcards found`, o sistema não está vendo a placa:

```bash
arecord -l          # lista as placas de captura
ls /dev/snd/        # precisa ter pcmC*D*c
```

### Passo 1.5 — ganho do microfone (painel frontal)

Um microfone de painel frontal (jack rosa; o verde é o fone) costuma chegar
baixo demais com o ganho padrão do ALSA. Nesta máquina (`Realtek ALC662`,
`card 0`), o que funcionou com voz real foi:

```bash
amixer -c 0 sget "Front Mic Boost"       # pré-amplificador (0-3)
amixer -c 0 sget Capture                 # volume de captura (0-31) + [on]
sudo amixer -c 0 sset "Front Mic Boost" 1   # +10 dB
sudo amixer -c 0 sset Capture 20 cap        # ~16,5 dB, captura ligada
sudo alsactl store                          # persiste no próximo boot
```

Se a sua gravação ficar fraca (pico de poucas dezenas), suba `Front Mic Boost`
para 2 ou `Capture` para 24–28; se ficar saturada ou ruidosa, reduza. O driver
e o codec podem ser testados sem falar nada: toque um tom de 440 Hz no fone
(`aplay -D plughw:0,0 /tmp/tom.wav`) enquanto grava pelo microfone; se o tom
aparecer no áudio, captura e reprodução estão funcionando. Nesta máquina o tom
ficou 500× acima do ruído de fundo. O `alsactl store` grava o ajuste em
`/var/lib/alsa/asound.state`, restaurado pelo `alsa-restore.service` no boot.

### Passo 2 — grave 3 segundos dizendo a palavra

```bash
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 3 -t wav /tmp/teste.wav
```

- `-D plughw:0,0` → placa 0, dispositivo 0, com conversão automática do ALSA
- `-f S16_LE` → 16 bits, little-endian
- `-r 16000` → 16 kHz (o que o modelo espera)
- `-c 1` → mono
- `-d 3` → 3 segundos

> **Use `plughw`, não `hw`.** Muitas placas só aceitam 2 canais, e `hw:0,0 -c 1`
> falha com `Channels count non available`. O `plughw` deixa o ALSA converter.

Se não souber qual dispositivo, teste cada um que `arecord -l` listou, trocando
`plughw:C,D`.

### Passo 3 — entregue o arquivo ao detector

```bash
james-wake-word --input-wav /tmp/teste.wav
```

Saída quando **detecta**:

```
INFO sherpa_wake: palavra detectada aos 1.42 s ('james')
INFO sherpa_wake: /tmp/teste.wav: 3.00 s de audio, 1 deteccao(oes),
     0.09 s de CPU, RTF 0.030
```

Saída quando **não detecta**:

```
INFO sherpa_wake: /tmp/teste.wav: 3.00 s de audio, 0 deteccao(oes),
     0.09 s de CPU, RTF 0.030
```

O `RTF` (real-time factor) é quanto de CPU foi gasto por segundo de áudio.
`0.030` significa 3% — 33× mais rápido que tempo real. Verificado nesta
instalação: **6,62 s de áudio processados em 0,24 s (RTF 0,037)**.

> **Gravações longas e ruído:** o sherpa-onnx só reinicia o decodificador
> depois de 1,5 s de tokens em branco seguidos. Com ruído ambiente, tokens
> espúrios impedem esse reset e o estado acumula; medido nesta máquina, "James"
> em uma gravação de 90 s não disparava na primeira versão, enquanto o trecho
> isolado de 6 s disparava. O `james-wake-word` atual tem um `SilenceReset`:
> estima o piso de ruído de forma adaptativa e reinicia o fluxo após 1,5 s
> abaixo de `max(ruído × 2,5; 0,0015)`. Com ele, a gravação completa de 90 s
> detectou "james" aos 57,1 s e não houve falso positivo em silêncio, ruído ou
> fala em português. Não remova essa lógica ao atualizar o script.

### Passo 4 — se não detectar, isole a causa

Faça nesta ordem:

```bash
# 1. a gravação tem som? (pico diferente de zero)
python3 -c "
import wave, array
with wave.open('/tmp/teste.wav','rb') as h:
    d = array.array('h', h.readframes(h.getnframes()))
print('amostras:', len(d), '| pico:', max(map(abs, d)) if d else 0)
"
```

Se o pico for 0, o microfone está mudo — não é o detector.

```bash
# 2. o limiar está alto demais?
james-wake-word --input-wav /tmp/teste.wav --sensitivity 0.1

# 3. a palavra está no vocabulário do modelo?
sudo python3 -c "
import sys; sys.path.insert(0,'/opt/james-assistant')
from pathlib import Path
from scripts.sherpa_wake import build_keyword_line
try:
    print('tokens:', build_keyword_line('james',
          Path('/models/wakeword/tokens.txt')))
except Exception as exc:
    print('erro:', exc)
"
```

Saída esperada, com o modelo que acompanha o projeto:

```
tokens: ▁JA ME S
```

Se o erro for `nao permite escrever`, alguma letra da palavra não existe no
vocabulário — troque a palavra (seção 7, solução A).

Se o passo 2 detectar com `0.1` mas não com `0.6`, o problema é só calibração.
Se nenhum dos dois detectar, é língua/vocabulário — vá para a seção 6.

---

## 6. Por que a palavra precisa ser da língua do modelo

Esta é a pergunta que mais aparece, então vale a explicação completa.

### O modelo não guarda palavras, guarda sons

O `kws-zipformer-gigaspeech-3.3M` que acompanha o projeto foi treinado com
**10.000 horas de inglês** (o corpus GigaSpeech). O que ele aprendeu foi:
"estes padrões acústicos correspondem a estes pedaços de escrita".

Esses pedaços vêm de um vocabulário (`tokens.txt`) com **500 entradas**, todas
em inglês, e todas em **MAIÚSCULA**:

```
S          T          ▁THE       ▁HE        ▁WORLD
▁PLAY      ▁MU        ▁SIC       ▁LOVE      ▁AND
```

Quando você pede `assistente`, o James monta a melhor sequência possível com
essas 500 peças:

```
▁AS   S   IST   ENT   E
```

Isso é **sintaticamente válido** — o detector sobe sem erro. Mas o modelo nunca
ouviu essa sequência com sotaque português em 10 mil horas de inglês. O som não
corresponde ao que ele aprendeu, e a confiança nunca passa do limiar.

### O que eu medi

Com o modelo padrão (`kws-zipformer-gigaspeech-3.3M`) nesta máquina:

| Palavra / áudio | Idioma do áudio | Resultado |
|---|---|---|
| `james` (voz real, gravação de 90 s) | português do Brasil | **detectado** aos 57,1 s, limiar 0.30 |
| `james` / `Hey James` (sintetizado) | inglês | **detectado** com limiar 0.10–0.35 |
| `light up` (áudio oficial `0.wav`) | inglês | **detectado** aos 3,60 s de 6,62 s |
| `hello world` | inglês | **detectado** |
| `assistant` | inglês | **detectado** |
| `assistente` | português | **não detectado** com limiar 0,25 / 0,10 / 0,05 / 0,02 |
| silêncio, ruído ambiente, fala em português | — | **nenhum falso positivo** no limiar 0.30 |

Quatro limiares, do mais exigente ao mais permissivo. Nenhum disparo para
`assistente`. Isso prova que **não é calibração** — é repertório. Já `james`
funciona porque é uma palavra inglesa (mesmo dita com sotaque brasileiro).
Escolher um nome inglês curto foi a solução prática adotada neste projeto.

### As três saídas

| Caminho | Quando faz sentido | Dificuldade |
|---|---|---|
| **Usar uma palavra inglesa** | você aceita dizer "james" (ou "hey james") | fácil, funciona hoje |
| **Escrever os tokens à mão** | você quer aproximar a pronúncia com o modelo atual | médio, tentativa e erro |
| **Instalar um modelo na língua** | você quer uma palavra em pt-BR de verdade | precisa achar/treinar o modelo |

---

## 7. As três soluções, na prática

### Solução A — palavra inglesa com o modelo que já vem

O padrão do projeto já é assim. Confira `/config/wake_word.yaml`:

```yaml
word: "james"
sensitivity: 0.3
```

Reinicie:

```bash
sudo rc-service wake-word restart        # Alpine
sudo systemctl restart wake-word         # Ubuntu
```

Teste antes de confiar:

```bash
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 3 -t wav /tmp/teste.wav
james-wake-word --input-wav /tmp/teste.wav
```

Palavras seguras com este modelo (medidas): `james`, `light up`,
`hello world`, `assistant`, `play music`, `go home`, `alexa`. Frases de duas
palavras funcionam — o detector trata cada palavra separadamente e as junta. A
vantagem de `james` é ser um nome próprio curto: você reconhece e pronuncia com
naturalidade em português, e o modelo inglês reconhece o som. Se a sua voz
estiver mais longe do microfone, use `sensitivity: 0.2`–`0.25`.

### Solução B — ajustar a pronúncia com `tokens:`

Se você quer manter uma palavra em português, pode escrever **manualmente** a
sequência de sons mais próxima do que o modelo conhece. Em vez de deixar o
programa derivar de `word`, preencha `tokens`:

```yaml
word: "james"                             # é o nome que aparece no log/evento
tokens: "▁JA ME S"                        # é o que o detector realmente procura
```

Regras para escrever os tokens:

1. **O vocabulário manda na caixa.** Este modelo é todo em MAIÚSCULA. Escrever
   `▁as` em minúscula não encontra o token.
2. **`▁` marca começo de palavra.** É o caractere `▁` (U+2581, "lower one
   eighth block"), não sublinhado. Copie daqui.
3. **Separe os pedaços com espaço**, exatamente como o `tokens.txt` os define.
4. Para ver o que existe no vocabulário:

```bash
sudo grep -E "^▁?[A-Z]" /models/wakeword/tokens.txt | head -40
```

> **Aviso honesto:** esta é uma aproximação, não um treino. Medido nesta
> instalação, `tokens` em português **não** fizeram `assistente` disparar com o
> modelo de inglês. Funciona melhor para ajustar uma palavra que *quase*
> dispara do que para inventar uma pronúncia nova.

### Solução C — instalar um modelo treinado na língua

É o caminho definitivo. O código **não fixa idioma nem palavra**: ele lê o que
estiver em `/models/wakeword/`.

#### O que o modelo precisa ter

```
/models/wakeword/
├── encoder-*.onnx     ← ou encoder.onnx
├── decoder-*.onnx     ← ou decoder.onnx
├── joiner-*.onnx      ← ou joiner.onnx
├── tokens.txt
└── bpe.model          ← opcional, mas melhora muito
```

O detector aceita nomes com prefixo (as releases oficiais usam
`encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx`), e prefere a versão
`.int8.` quando existe — é menor e mais rápida na CPU.

O `tokens.txt` é obrigatório. Se o modelo também trouxer `bpe.model` (o
SentencePiece), o programa usa a segmentação **exata** do treino; sem ele, cai
numa segmentação gulosa que pode errar. Medido no mesmo áudio:

| Segmentação | Resultado |
|---|---|
| `▁ L IGHT ▁UP` (do `bpe.model`) | **detecta** |
| `▁LI G H T ▁UP` (gulosa, sem `bpe.model`) | **não detecta** |

Ou seja: **copie o `bpe.model` sempre que ele vier junto.**

#### De onde pegar um modelo pronto

O formato é produzido pelo projeto `icefall` / `sherpa-onnx`. As releases
oficiais de modelos de palavra-gatilho ficam em:

```
https://github.com/k2-fsa/sherpa-onnx/releases/tag/kws-models
```

Lá existem, entre outros:

| Arquivo | Idioma | Tamanho |
|---|---|---|
| `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01.tar.bz2` | inglês (é o que o projeto usa) | 17 MB |
| `...-mobile.tar.bz2` | inglês, versão int8 menor | 15 MB |
| `sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01.tar.bz2` | chinês | 32 MB |
| `sherpa-onnx-kws-zipformer-zh-en-3M-2025-12-20.tar.bz2` | chinês + inglês | 32 MB |

Para outras línguas, procure no Hugging Face por modelos de **KWS**
(*keyword spotting*), não de ASR:

```
https://huggingface.co/models?search=sherpa-onnx-kws-zipformer
```

> **Cuidado com a pegadinha:** modelo de **reconhecimento de fala** (ASR,
> streaming zipformer) **não serve** como palavra-gatilho — são treinos
> diferentes. Se o nome não tem `kws`, provavelmente não é. Procure também um
> `tokens.txt` e um `bpe.model` junto.

Há uma tentativa comunitária em espanhol
(`jguerrisi/sherpa-onnx-kws-zipformer-es-3M-2026-08-08`) que traz a estrutura
correta. O README do autor relata 100% de acerto com limiar 0,20 em gravações
reais; nos meus testes com áudio sintetizado ela **não** disparou. Vale testar
com a sua voz antes de confiar.

#### Instalando o modelo novo

**Opção 1 — copiar os arquivos na mão** (funciona sempre):

```bash
# do seu computador, envie a pasta descompactada
scp -r sherpa-onnx-kws-zipformer-XX /tmp/

# na máquina
sudo mkdir -p /models/wakeword-novo
sudo cp /tmp/sherpa-onnx-kws-zipformer-XX/*.onnx \
        /tmp/sherpa-onnx-kws-zipformer-XX/tokens.txt \
        /models/wakeword-novo/
sudo cp /tmp/sherpa-onnx-kws-zipformer-XX/bpe.model /models/wakeword-novo/ 2>/dev/null
sudo chown -R root:hub /models/wakeword-novo
sudo chmod -R g+rX /models/wakeword-novo
```

Aponte a configuração para a pasta nova:

```yaml
word: "esquerda"                     # a palavra que o modelo novo reconhece
model_dir: "/models/wakeword-novo"
sensitivity: 0.25
```

**Opção 2 — pelo instalador** (copia o modelo junto do pacote):

```bash
# coloque a pasta dentro de packages/wakeword/model/ e rode:
sudo james-install-component --component wakeword
```

Ele copia `encoder`/`decoder`/`joiner`/`tokens.txt`/`bpe.model` para
`/models/wakeword/`.

**Opção 3 — pelo painel, enviando o `.zip` do treino** (não precisa de shell):

Painel → aba **Voz e componentes** → **Enviar um arquivo do seu computador** →
escolha o `.zip` de um modelo KWS. O painel reconhece o destino pelo nome do
arquivo e manda o `.zip` para a palavra-gatilho.

> **Evite o `james_kws_assistente.zip`** (o zip com modelo pt-BR antigo treinado
> só com TTS): medido nesta máquina, ele não discrimina — detalhes na seção
> “Modelo sintético pt-BR” abaixo. Para voltar ao padrão, use
> `sudo james-install-component --component wakeword`.

O instalador então:

1. extrai só os arquivos (sem as pastas internas do zip) na RAM (`/tmp`);
2. apaga os `.onnx` do modelo anterior e copia os novos para `/models/wakeword`;
3. lê o `keywords.txt` do pacote (se houver) e ajusta `/config/wake_word.yaml` —
   `word` (a frase depois do `@`), `sensitivity` (o `#0.25`) e `score` (o
   `:2.0`);
4. reinicia o `wake-word.service`.

Também funciona mandar os arquivos soltos (`encoder*.onnx`, `decoder*.onnx`,
`joiner*.onnx`, `tokens.txt`, `bpe.model`): a instalação só começa quando
todos chegaram. O que **não** pode é mandar arquivo de palavra-gatilho pelo
destino da voz: os `.onnx` do KWS têm `encoder`/`decoder`/`joiner` no nome, e o
painel usa isso para escolher a pasta.

#### Validar o modelo novo

```bash
james-wake-word --check-only
```

Os sinais de que está certo:

```
INFO sherpa_wake: familia: zipformer2          ← lido do próprio ONNX
INFO sherpa_wake: vocabulario: minusculas      ← ou "misto", conforme o caso
INFO sherpa_wake: detector: zipformer2 (biblioteca .../libsherpa-onnx-c-api.so)
```

Se o idioma do aviso sumir (não aparecer `o modelo tem vocabulario em ingles`),
é porque o vocabulário combina com a palavra. Bom sinal.

Depois teste com áudio de verdade (seção 5) e só então reinicie o serviço.

#### Modelo pt-BR pronto: 4 palavras (FLA-Dataset)

O repositório traz um modelo **treinado em português** em
`packages/wakeword-pt/model/`. Ele reconhece **quatro palavras**, e só elas:

| Palavra | tokens.txt |
|---|---|
| `direita` | `▁direita` |
| `esquerda` | `▁esquerda` |
| `frente` | `▁frente` |
| `pare` | `▁pare` |

São palavras de 2–3 sílabas, com acento pt-BR — o tipo que o modelo em inglês
não reconhece. O `keywords.txt` já traz as quatro com limiar 0,25.

Instalar (substitui o modelo em `/models/wakeword`, que é o que o serviço lê):

```bash
sudo cp /opt/james-assistant/packages/wakeword-pt/model/*.onnx \
        /opt/james-assistant/packages/wakeword-pt/model/tokens.txt \
        /opt/james-assistant/packages/wakeword-pt/model/bpe.model \
        /models/wakeword/
sudo chown root:hub /models/wakeword/*
```

Aponte a palavra em `/config/wake_word.yaml`:

```yaml
word: "direita"        # ou esquerda | frente | pare
sensitivity: 0.25
```

Reinicie e confira:

```bash
sudo systemctl restart wake-word      # Ubuntu
james-wake-word --check-only
```

O que deve aparecer no `--check-only`:

```
INFO sherpa_wake: vocabulario: minusculas
INFO sherpa_wake: palavra-gatilho: 'direita' (palavra do yaml) | familia: zipformer2 | limiar: 0.25
```

> **Nota honesta (medida nesta máquina):** o vocabulário é minúsculo (40
> tokens, treino de 15 épocas num dataset acadêmico). A palavra `esquerda`
> sintetizada pelo Kokoro foi detectada com limiar 0,25–0,50 e não houve falso
> positivo em silêncio, ruído ambiente ou fala em português — porém a sua voz
> real dizendo "esquerda" **não** foi detectada em limiar nenhum nesta
> instalação. Ou seja: o modelo é limpo, mas tem baixa taxa de acerto com voz
> real. Teste sempre com a sua voz (`--input-wav`) antes de adotar; o padrão do
> projeto continua sendo `james` com o modelo em inglês. O modelo **não** traz
> `assistente`; para essa palavra é preciso treinar (seção 7, Solução C).

O `bpe.model` deste modelo é do tipo *unigram*; o wrapper usa a segmentação
gulosa do `tokens.txt` (o aviso `model_type=2 ... usando segmentacao gulosa`
é esperado e não impede o funcionamento).

#### Modelo sintético pt-BR (`james_kws_assistente.zip`) — não usar

Este zip foi o primeiro modelo pt-BR do projeto, treinado com áudio
**sintético** (TTS) para a palavra `assistente`. Medido nesta máquina (placa
`ALC662`, microfone frontal):

| `sensitivity` | silêncio/ruído do mic (5 s) | “assistente” sintetizado |
|---|---|---|
| `<= 0.35` | **15 detecções em 5 s** (dispara sem parar) | detecta |
| `0.40` | dispara com qualquer fala ou ruído | detecta |
| `>= 0.41` | 0 | **0 detecções** |

Ou seja, ele é basicamente um detector de energia: não separa a palavra de
outros sons. Também não reconhece `james`. Se ele estiver instalado em
`/models/wakeword`, reinstale o modelo padrão e restaure a configuração:

```bash
sudo james-install-component --component wakeword
sudo sed -i -E 's/^word:.*/word: "james"/; s/^sensitivity:.*/sensitivity: 0.3/' \
     /config/wake_word.yaml
sudo systemctl restart wake-word
```

#### Nomes de palavra para modelos de português

Se o vocabulário do modelo novo for em minúsculas (o normal para pt-BR),
escreva a palavra normalmente:

```yaml
word: "esquerda"
tokens: ""
```

E teste variações. Uma palavra de 4 sílabas é mais difícil que uma de 2:
`oi casa`, `olá`, `casa` tendem a funcionar melhor que `assistente`. Não é
regra do código — é o quanto o modelo aprendeu. E lembre: `james` só funciona
com o modelo em inglês (ou com um modelo treinado que inclua esse som).

---

## 8. Quando não funciona

Sintoma → causa → o que fazer.

### O serviço está `started` e o log não mostra nada

Normal: o detector só escreve no log quando detecta. Confirme que ele está vivo:

```bash
ps -o pid,args | grep -E "arecord|james-wake"
```

Deve aparecer o `arecord` **e** o `james-wake-word`. Se só o segundo:

```bash
sudo james-install-component --component audio
sudo rc-service wake-word restart
```

### O microfone frontal funciona, mas a voz chega fraca (ou nada)

Primeiro separe **hardware/driver** de **ganho**:

```bash
arecord -l                              # a placa aparece? (ex.: card 0: PCH ... ALC662)
ls /dev/snd/                            # pcmC0D0c etc.
amixer -c 0 scontrols | grep -i -E "mic|capture"
amixer -c 0 sget "Front Mic Boost"
amixer -c 0 sget Capture
```

Se a placa aparece mas o volume de captura está baixo/zerado ou a captura está
`[off]`, ajuste (valores medidos nesta máquina com `ALC662`, painel frontal):

```bash
sudo amixer -c 0 sset "Front Mic Boost" 1   # +10 dB
sudo amixer -c 0 sset Capture 20 cap        # ~16,5 dB, ligado
sudo alsactl store                          # persiste no próximo boot
```

O jack **rosa** é o microfone e o **verde** o fone. Para confirmar que captura e
reprodução funcionam, toque um tom pelo fone enquanto grava pelo microfone
(sem falar): nesta máquina o tom de 440 Hz ficou 517× acima do ruído de fundo.
Se a gravação tiver pico 0, verifique o jack/dispositivo (`device` no yaml) ou
se o `wake-word.service` está segurando o microfone (`Device or resource busy`).

### `nem pw-cat nem arecord estao instalados`

```bash
sudo james-install-component --component audio
arecord -l
```

### `arecord: device_list: no soundcards found`

A placa existe no hardware mas o sistema não a vê:

```bash
ls /dev/snd/                 # precisa ter pcmC0D0c etc.
sudo dmesg | grep -i snd     # o kernel carregou o driver?
```

Em máquina virtual, é preciso passar a placa de som para a VM.

### `arecord: set_params: Channels count non available`

Sua placa não aceita 1 canal. Use `plughw` (com conversão):

```bash
arecord -D plughw:0,0 -f S16_LE -r 16000 -c 1 -d 3 -t wav /tmp/teste.wav
```

### `Permission denied` ao abrir o microfone

`/dev/snd/*` é `root:audio`. O usuário do serviço precisa estar no grupo:

```bash
id hub | grep audio
sudo addgroup hub audio        # Alpine
sudo usermod -aG audio hub     # Ubuntu
sudo rc-service wake-word restart
```

### Detecta, mas com muito falso positivo (dispara com a TV)

Com `james` e `sensitivity: 0.3` não houve falso positivo em silêncio, ruído ou
fala em português. Se o seu ambiente disparar:

```yaml
sensitivity: 0.45    # ou 0.5–0.6 em ambiente muito ruidoso
```

Reinicie o `wake-word`, teste com a sua voz via `--input-wav` e, se o ruído for
alto, reduza também o ganho de captura (`sudo amixer -c 0 sset Capture 15 &&
sudo alsactl store`). Se estiver rodando o `.zip` sintético
`james_kws_assistente.zip`, **troque o modelo**: ele dispara com qualquer ruído
no limiar baixo e não detecta nada no alto (seção 7, “Modelo sintético pt-BR”).
Prefira também uma palavra/frase de 2 sílabas (`james`, `hey james`).

### O detector não vê a palavra nem com limiar 0,05

Vá para a seção 6. É língua/vocabulário (para `james`, confirme que o modelo em
`/models/wakeword` é o padrão em inglês, não o zip sintético).

### A palavra dispara no teste mas não no uso real

Diferenças comuns entre o WAV de teste e a vida real:

- **distância e ruído** — teste falando a 2 metros do microfone;
- **velocidade** — fale devagar, como faria em casa;
- **começo cortado** — espere 1 segundo após iniciar a gravação para falar;
- **microfone diferente / ganho baixo** — veja “O microfone frontal funciona,
  mas a voz chega fraca” acima e ajuste `Front Mic Boost`/`Capture`;
- **gravação longa e ruído** — o `SilenceReset` do wrapper reinicia o fluxo
  após 1,5 s de silêncio abaixo do piso de ruído adaptativo; se a sua versão do
  `scripts/sherpa_wake.py` for antiga, atualize (sem isso o estado do
  decodificador acumula e a palavra no meio de uma gravação longa não dispara:
  medido em 90 s, “james” só passou a ser detectado aos 57,1 s depois do fix).

### Tenho que repetir “James” a cada pergunta

A janela de conversa contínua é o padrão (`conversation_window: true`). Se cada
comando estiver exigindo a palavra-gatilho de novo:

1. confirme no yaml: `grep -E '^(conversation_window|silence_timeout_s):'
   /config/wake_word.yaml` deve mostrar `conversation_window: true` e
   `silence_timeout_s: 60` (ou outro valor de 1 a 600);
2. reinicie `wake-word.service` depois de mudar o arquivo;
3. confirme que `voice-loop.service` está ativo (`/run/voice/ready` existe) —
   sem ele o detector só publica o primeiro evento, sem capturar comando;
4. no log do `wake-word` deve aparecer
   `janela de conversa aberta: sem palavra-gatilho por ate' 60 s de silencio`
   depois da primeira resposta; cada fala seguinte vira
   `comando da janela capturado` (sem nova detecção de “james”) e o
   `voice-loop` registra `conversa=continue`.

Se o log mostrar `janela de conversa encerrada por silencio` antes de você
falar, aumente `silence_timeout_s` ou verifique o microfone (ganho/dispositivo).

### A conversa não fecha (ou fecha sozinha)

- **Encerrar por voz:** diga uma das `goodbye_words` (`tchau`, `pode parar`,
  `obrigado, era isso`) — a frase inteira, sem outras palavras na mesma fala. O
  Hub responde, fecha a janela (`window_closed: true`) e o `voice-loop` cria
  `/run/voice/close`; o `wake-word` registra
  `conversa encerrada por palavra de despedida` e volta a exigir “james”.
- **Encerrar por silêncio:** fique em silêncio por `silence_timeout_s` (padrão
  60 s) depois de uma resposta.
- **Fechou sozinha logo depois da resposta:** provavelmente uma fala/ruído foi
  transcrita como uma `goodbye_words`; ajuste a lista e reinicie o
  `hub.service` (é o Hub que lê `goodbye_words` no `/config/wake_word.yaml`).
- **Nunca fecha (mesmo em silêncio):** confira se o `wake-word` está reiniciando
  o `arecord` e se `silence_timeout_s` não foi para um valor muito alto
  (máximo 600 s). Para desligar a janela de vez, use
  `conversation_window: false` e reinicie `wake-word.service`.

### Quero ver o que o detector está ouvindo

```bash
sudo rc-service wake-word stop
james-wake-word --model /models/wakeword --output-pipe /tmp/w.pipe --verbose
```

O `--verbose` mostra o que o sherpa-onnx está fazendo. `Ctrl+C` encerra.

### Testar o evento de detecção de ponta a ponta

```bash
sudo mkfifo -m 0666 /tmp/e.pipe
sudo sh -c 'timeout 30 cat /tmp/e.pipe' &
james-wake-word --model /models/wakeword --output-pipe /tmp/e.pipe \
                --input-wav /tmp/teste.wav
```

O `cat` deve imprimir a linha JSON do evento. Esse modo (`--input-wav`) testa
apenas a detecção: ele não captura o comando nem abre a janela de conversa
(para o ciclo completo, veja a seção 11 do tutorial Ubuntu).

---

## 9. Trocar de palavra no dia a dia

1. Edite `/config/wake_word.yaml`, campo `word`.
2. Valide: `james-wake-word --check-only`.
3. Teste: grave e rode com `--input-wav`.
4. Só então reinicie o serviço.

```bash
sudo rc-service wake-word restart      # Alpine
sudo systemctl restart wake-word       # Ubuntu
```

**As GPUs não são tocadas.** Trocar palavra é só reiniciar um serviço de CPU —
o `llama-server` continua carregado.

Nada disso exige reiniciar a máquina nem reinstalar componente.

---

## 10. Onde ficam as palavras e o vocabulário

Para curiosidade e para depurar:

```bash
# quantas palavras o vocabulário tem
wc -l /models/wakeword/tokens.txt

# as 20 primeiras entradas
head -20 /models/wakeword/tokens.txt

# a segmentação que o programa escolheu para a sua palavra
james-wake-word --check-only 2>&1 | grep segmentada
```

A linha `palavra 'X' segmentada em N token(s): ...` mostra exatamente o que o
detector vai procurar. É o primeiro lugar para olhar quando algo não dispara.

---

## 11. Verificação final (a lista de 6 linhas)

```bash
james-install-component --status | grep -E "wakeword|audio"   # 1. instalado
james-wake-word --check-only                                   # 2. config válida
arecord -l | head -3                                           # 3. microfone existe
ps -o args | grep [a]record                                    # 4. captura rodando
james-wake-word --input-wav /tmp/teste.wav                     # 5. detecta o WAV
sudo journalctl -u wake-word.service -n 5 --no-pager           # 6. sem erro
```

Se as seis passarem, o detector está funcionando. Para a conversa falada de
ponta a ponta, verifique também os serviços do ciclo de voz (Ubuntu) e a janela
de conversa:

```bash
systemctl is-active wake-word.service whisper-stt.service voice-loop.service
ls -la /run/voice/ready
sudo -u hub james-voice --check
grep -E "^(conversation_window|silence_timeout_s):|goodbye_words:" /config/wake_word.yaml
```

O `grep` deve mostrar `conversation_window: true`, `silence_timeout_s: 60` e as
`goodbye_words` (`tchau`, `pode parar`, `obrigado, era isso`).

---

## 12. Resumo em uma tabela

| Pergunta | Resposta |
|---|---|
| Onde troco a palavra? | `/config/wake_word.yaml`, campo `word` |
| Qual é a palavra padrão? | `james` (`sensitivity: 0.3`) com o modelo em inglês |
| Preciso reiniciar a máquina? | Não. Só o serviço `wake-word` |
| Isso usa a GPU? | Não. Roda na CPU, ~27× tempo real |
| Por que `assistente` não dispara? | O modelo que vem é de inglês (seção 6) |
| Qual palavra usar com o modelo padrão? | `james`, `light up`, `hello world`, `assistant`, `play music` |
| Por que `james` funciona em português? | É uma palavra inglesa; a sua voz dizendo "James" foi medida e detectada |
| O `james_kws_assistente.zip` serve? | Não — dispara com qualquer ruído; use o modelo padrão |
| E o modelo pt-BR de 4 palavras? | Detecta `esquerda` sintetizado, mas não a sua voz real nos testes |
| Como testo sem falar na máquina? | `--input-wav` com um WAV gravado (ou sintetizado pelo Kokoro) |
| Como ajusto a sensibilidade? | `sensitivity` no yaml, ou `--sensitivity` no teste |
| O microfone frontal está fraco? | `Front Mic Boost` 1 e `Capture` 20, depois `alsactl store` |
| E o `bpe.model`? | Copie sempre; sem ele a segmentação pode errar |
| Preciso de internet? | Não. O modelo vai no pacote `packages/wakeword/` (o Whisper do STT é baixado uma vez, seção 11 do tutorial Ubuntu) |
| Dispara e o assistente responde? | **Sim**, com `whisper-stt.service` e `voice-loop.service` ativos: ele captura o comando, pergunta ao Hub e toca a resposta |
| Preciso falar “James” a cada pergunta? | **Não**: `conversation_window: true` (padrão) escuta o próximo comando sozinho depois de cada resposta, até `silence_timeout_s` de silêncio |
| Como encerro a conversa? | Silêncio de `silence_timeout_s` (padrão 60 s) ou uma `goodbye_words` (`tchau`, `pode parar`, `obrigado, era isso`) |
| Onde desligo a janela de conversa? | `conversation_window: false` em `/config/wake_word.yaml` e reinicie `wake-word.service` |
| Onde mudo as frases de despedida? | `goodbye_words` em `/config/wake_word.yaml` e reinicie `hub.service` (é o Hub que as lê; o `voice-loop` recebe `window_closed: true`) |
| Onde configuro o alto-falante? | Aparelho `local` em `/config/devices.json` (`output_type`/`output_target`) ou `output_device` em `/config/voice.yaml` |
