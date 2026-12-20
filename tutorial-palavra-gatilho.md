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
`/config/wake_word.yaml` — por padrão, `assistente`.

Sem ela, o microfone teria que estar sempre transmitindo áudio para o modelo de
linguagem, o que gastaria GPU o tempo todo e enviaria tudo o que se fala na casa
para um modelo. Com ela, o sistema fica num estado barato:

```
silêncio / conversa normal
        │
        │  (CPU, um modelo minúsculo de 5 MB)
        ▼
   "assistente" detectado
        │
        ▼
   SÓ AQUI o resto do sistema acorda
```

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
        │  arecord  (pacote "audio")
        ▼
 PCM 16 kHz mono, em pedaços de 100 ms
        │
        │  james-wake-word  (script do repositório)
        ▼
 sherpa-onnx  (API C, via ctypes)
 modelo acústico em /models/wakeword/
 + palavras em token BPE
        │
        │  quando detecta
        ▼
 FIFO /run/wake-word/event.pipe   →   uma linha JSON
```

### O que é cada arquivo

| Caminho | O que é |
|---|---|
| `/usr/local/bin/james-wake-word` | o programa que junta tudo (era `sherpa-onnx-wake`) |
| `/models/wakeword/` | o modelo acústico e o vocabulário |
| `/config/wake_word.yaml` | a palavra, a sensibilidade, o microfone |
| `/usr/local/lib/james-wakeword/` | bibliotecas do sherpa-onnx e do onnxruntime |
| `/usr/local/bin/arecord` | gravador do microfone (vem do pacote `audio`) |
| `/run/wake-word/event.pipe` | por onde o evento de detecção sai |
| `/var/log/wake-word.log` | o log do serviço |

### O evento que ele publica

Cada detecção escreve **uma linha JSON** no FIFO:

```json
{"event": "wake_word", "word": "light up", "detected": "light_up",
 "ts": 1765000000.123, "source": "sherpa-onnx"}
```

> **Importante, e é fácil se decepcionar aqui:** na versão atual o Hub **ainda
> não lê esse FIFO**. O detector detecta, publica o evento, e a conversa não
> abre sozinha. A detecção é real e verificável (`--input-wav` prova); a
> ligação detecção → janela de conversa é o próximo passo. O microfone e o
> detector, essa parte está pronta e testada.

---

## 3. Instalar

```bash
sudo james-install-component --component wakeword
```

Isso instala, de uma vez:

- o programa e as bibliotecas (de `/opt/james-assistant/packages/wakeword/`,
  **sem baixar nada**);
- o modelo acústico em `/models/wakeword/`;
- o pacote de áudio, se ainda não estiver (`arecord`, `libasound`);
- o serviço no gerenciador (`rc-service` no Alpine, `systemctl` no Ubuntu).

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
word: "assistente"
model_dir: "/models/wakeword"
sensitivity: 0.6
tokens: ""
device: ""
```

| Campo | O que faz |
|---|---|
| `word` | a palavra ou frase que acorda o assistente. **Não está no código** — é aqui que você troca |
| `model_dir` | pasta do modelo acústico (`encoder`/`decoder`/`joiner` + `tokens.txt`) |
| `sensitivity` | de `0.01` a `0.99`: quanto maior, mais fácil disparar (e mais falso positivo) |
| `tokens` | opcional: escreve a pronúncia à mão, em vez de derivar de `word` |
| `device` | opcional: qual microfone usar (`plughw:0,0`, `hw:1,0`, `default`) |

### Sobre a sensibilidade

O número é o **limiar de confiança**. O modelo calcula, a cada 100 ms, o quão
parecido o som é com a palavra; se passar do limiar, dispara.

| Valor | Comportamento |
|---|---|
| `0.9` | quase nunca dispara; só com pronúncia perfeita |
| `0.6` | padrão conservador — bom para uso real |
| `0.25` | sensível; bom para testar, mas a TV pode disparar |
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
INFO sherpa_wake: palavra 'assistente' segmentada em 5 token(s): ▁AS S IST ENT E
INFO sherpa_wake: palavra-gatilho: 'assistente' (palavra do yaml) | familia: zipformer2 | limiar: 0.60
INFO sherpa_wake: configuracao valida (--check-only)
INFO sherpa_wake: detector: zipformer2 (biblioteca /usr/local/lib/james-wakeword/libsherpa-onnx-c-api.so)
INFO sherpa_wake: vocabulario: so maiusculas (ingles, ou corpus em caixa alta)
WARNING sherpa_wake: o modelo tem vocabulario em ingles e a palavra
        'assistente' nao e' inglesa: ela foi escrita letra a letra, e o detector
        provavelmente nao vai disparar (...)
INFO sherpa_wake: microfones: pipewire=0, alsa=2
INFO sherpa_wake:   alsa: card 0: PCH [HDA Intel PCH], device 0: ALC662 rev1 Analog [...]
INFO sherpa_wake:   alsa: card 0: PCH [HDA Intel PCH], device 2: ALC662 rev1 Alt Analog [...]
```

Note a ordem: `vocabulario:` e o `WARNING` vêm **depois** de `configuracao valida`.

Esse `WARNING` **é o diagnóstico pronto**. Se ele aparece, o detector está
instalado e configurado corretamente — o problema é só a língua (seção 6). Se
ele **não** aparecer, o vocabulário do modelo combina com a palavra, o que é bom
sinal: siga para o passo 2.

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
INFO sherpa_wake: palavra detectada aos 1.42 s ('assistente')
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
    print('tokens:', build_keyword_line('assistente',
          Path('/models/wakeword/tokens.txt')))
except Exception as exc:
    print('erro:', exc)
"
```

Saída esperada, com o modelo que acompanha o projeto:

```
tokens: ▁AS S IST ENT E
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

Com áudio sintetizado (voz do Kokoro) e o modelo padrão:

| Palavra | Idioma do áudio | Resultado |
|---|---|---|
| `light up` | inglês | **detectado** aos 3,04 s de 6,62 s |
| `hello world` | inglês | **detectado** |
| `assistant` | inglês | **detectado** |
| `assistente` | português | **não detectado** com limiar 0,25 / 0,10 / 0,05 / 0,02 |

Quatro limiares, do mais exigente ao mais permissivo. Nenhum disparo. Isso
prova que **não é calibração** — é repertório.

### As três saídas

| Caminho | Quando faz sentido | Dificuldade |
|---|---|---|
| **Usar uma palavra inglesa** | você aceita dizer "hey assistant" | fácil, funciona hoje |
| **Escrever os tokens à mão** | você quer aproximar a pronúncia com o modelo atual | médio, tentativa e erro |
| **Instalar um modelo na língua** | você quer "assistente" de verdade em pt-BR | precisa achar/treinar o modelo |

---

## 7. As três soluções, na prática

### Solução A — palavra inglesa com o modelo que já vem

Edite `/config/wake_word.yaml`:

```yaml
word: "hey assistant"
sensitivity: 0.5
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

Palavras seguras com este modelo (medidas): `light up`, `hello world`,
`assistant`, `play music`, `go home`, `alexa`. Frases de duas palavras
funcionam — o detector trata cada palavra separadamente e as junta.

### Solução B — ajustar a pronúncia com `tokens:`

Se você quer manter uma palavra em português, pode escrever **manualmente** a
sequência de sons mais próxima do que o modelo conhece. Em vez de deixar o
programa derivar de `word`, preencha `tokens`:

```yaml
word: "assistente"                       # é o nome que aparece no log/evento
tokens: "▁AS S IST ENT E"                # é o que o detector realmente procura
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
word: "assistente"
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
escolha o `.zip` do modelo (ex.: `james_kws_assistente.zip`). O painel reconhece
o destino pelo nome do arquivo e manda o `.zip` para a palavra-gatilho.

O instalador então:

1. extrai só os arquivos (sem as pastas internas do zip) na RAM (`/tmp`);
2. apaga os `.onnx` do modelo anterior e copia os novos para `/models/wakeword`;
3. lê o `keywords.txt` do pacote e ajusta `/config/wake_word.yaml` — `word`
   (a frase depois do `@`), `sensitivity` (o `#0.25`) e `score` (o `:2.0`);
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

> **Nota honesta:** o vocabulário é minúsculo (40 tokens, treino de 15 épocas
> num dataset acadêmico). Não há medição de falso positivo/negativo com voz
> real ainda — teste na sua voz e ajuste `sensitivity` (0,20–0,35 é o intervalo
> típico). O modelo **não** traz `assistente`; para essa palavra é preciso
> treinar (seção 7, Solução C).

O `bpe.model` deste modelo é do tipo *unigram*; o wrapper usa a segmentação
gulosa do `tokens.txt` (o aviso `model_type=2 ... usando segmentacao gulosa`
é esperado e não impede o funcionamento).

#### Nomes de palavra para modelos de português

Se o vocabulário do modelo novo for em minúsculas (o normal para pt-BR),
escreva a palavra normalmente:

```yaml
word: "assistente"
tokens: ""
```

E teste variações. Uma palavra de 4 sílabas é mais difícil que uma de 2:
`oi casa`, `ei james`, `olá` tendem a funcionar melhor que `assistente`. Não é
regra do código — é o quanto o modelo aprendeu.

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

Suba o limiar:

```yaml
sensitivity: 0.75
```

E prefira uma palavra de 2 sílabas ou uma frase (`hey assistant` é mais
discriminativo que `assistant`).

### O detector não vê a palavra nem com limiar 0,05

Vá para a seção 6. É língua/vocabulário.

### A palavra dispara no teste mas não no uso real

Diferenças comuns entre o WAV de teste e a vida real:

- **distância e ruído** — teste falando a 2 metros do microfone;
- **velocidade** — fale devagar, como faria em casa;
- **começo cortado** — espere 1 segundo após iniciar a gravação para falar;
- **microfone diferente** — o `device` do yaml pode estar apontando para outra
  entrada que não a que você usa.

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

O `cat` deve imprimir a linha JSON do evento.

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
sudo tail -5 /var/log/wake-word.log                            # 6. sem erro
```

Se as seis passarem, o detector está funcionando.

---

## 12. Resumo em uma tabela

| Pergunta | Resposta |
|---|---|
| Onde troco a palavra? | `/config/wake_word.yaml`, campo `word` |
| Preciso reiniciar a máquina? | Não. Só o serviço `wake-word` |
| Isso usa a GPU? | Não. Roda na CPU, ~27× tempo real |
| Por que `assistente` não dispara? | O modelo que vem é de inglês (seção 6) |
| Qual palavra usar com o modelo padrão? | `light up`, `hello world`, `assistant`, `play music` |
| Como testo sem falar na máquina? | `--input-wav` com um WAV gravado |
| Como ajusto a sensibilidade? | `sensitivity` no yaml, ou `--sensitivity` no teste |
| E o `bpe.model`? | Copie sempre; sem ele a segmentação pode errar |
| Preciso de internet? | Não. O modelo vai no pacote `packages/wakeword/` |
| Dispara e o assistente responde? | Ainda não — o Hub não lê o FIFO (seção 2) |
