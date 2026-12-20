# Pacotes offline dos binários externos

O Hub é Python puro, mas alguns programas de fora fazem o trabalho pesado. Esta
pasta guarda cópias que o instalador usa **sem internet nenhuma** — é o caminho
para quem recebe a máquina e não tem como baixar nada.

| Pasta | Conteúdo | Tamanho | Roda em |
|---|---|---|---|
| `llama/` | `llama-server` | 19 MB | musl (Alpine); a imagem Ubuntu troca pelo build glibc oficial |
| `wakeword/` | binário + onnxruntime (musl) + modelo zipformer + tokens + bpe.model | 40 MB | musl (Alpine); a imagem Ubuntu troca binário e `.so` pelos glibc oficiais |
| `kokoro/` | *(não vem aqui)* modelos ONNX da voz | ~354 MB | **só glibc** |
| `audio/` | `arecord`, `aplay`, `amixer`, `libasound` e a config do ALSA | 1,5 MB | musl (pacotes oficiais do Alpine) |

O `llama-server` foi testado no Alpine (musl) desta instalação: `--version`
responde e uma inferência real devolveu texto (`llama-server` + `stories260K.gguf`,
2395 tokens/s). É o build de `ggml-org/llama.cpp` com `BUILD_SHARED_LIBS=OFF`,
`GGML_NATIVE=OFF` e `GGML_OPENMP=OFF` — um arquivo só, ligado em libc musl
(por isso não executa em Ubuntu; ver a seção da imagem Ubuntu no fim).

O `sherpa-onnx-keyword-spotter` e' o oficial do sherpa-onnx, mas a
`libonnxruntime.so` que vem nele e' glibc e aborta no musl. Compilei o
onnxruntime 1.28 dentro de `alpine:3.20` e substitui a biblioteca — o pacote
desta pasta ja' traz a versao musl.

Verificado no servidor real: o spotter carrega o modelo zipformer, processa o
audio de teste em **0,24 s para 6,6 s de audio (RTF 0,037)** — 27x mais rapido
que tempo real, com `provider=cpu`, e detecta a palavra.

O modelo em `wakeword/model/` e' o `kws-zipformer-gigaspeech-3.3M` (Apache-2.0),
com o `bpe.model` ao lado. O `bpe.model` nao e' opcional na pratica: e' ele que
diz em que pedacos a palavra se divide. Medido com um audio que diz "light up":
a segmentacao do `bpe.model` (`▁ L IGHT ▁UP`) detecta; a segmentacao gulosa
(`▁LI G H T ▁UP`) nao detecta nada.

> **O modelo e' de ingles.** Ele detecta "light up", "hello world" e
> "assistant", mas **nao** detecta "assistente" em pt-BR (testado em todos os
> limiares). Isso nao e' defeito do detector: o vocabulario e' ingles. Para uma
> palavra em portugues, copie para `/models/wakeword` um modelo treinado na
> lingua — o detector le' o `model_type` do proprio ONNX e nao fixa idioma.

## Por que o Kokoro não está nesta pasta

O motor da voz (`onnxruntime`) **só é publicado compilado para glibc**. Não
existe wheel para musl, e as de glibc não carregam no Alpine (verificado nesta
máquina: falta `__res_init`, `pthread_cond_clockwait`, `__wmemcpy_chk`).

Como os modelos da voz somam 354 MB, eles não cabem no repositório de qualquer
forma — o painel baixa (com internet) ou recebe pelo navegador (sem internet).
Se a instalação for Alpine, o painel avisa que a voz não roda ali e recomenda a
imagem Debian/Ubuntu.

## Como o instalador usa

```bash
sudo james-install-component --component llama     # usa packages/llama automaticamente
sudo james-install-component --component wakeword  # usa packages/wakeword
sudo james-install-component --status
```

Ou pelo painel, aba **Voz e componentes** → *Instalar agora* (o botão aparece
quando o pacote existe).

## Procedência e licenças

- `llama/`: compilado do código do `ggml-org/llama.cpp` (MIT) dentro de
  `alpine:3.20`, com `-DBUILD_SHARED_LIBS=OFF`, `GGML_NATIVE=OFF` e
  `GGML_OPENMP=OFF` para ser portátil entre CPUs.
- `wakeword/`: binário oficial de `k2-fsa/sherpa-onnx` (Apache-2.0), recortado
  para o que o James usa (`sherpa-onnx-keyword-spotter` + as três bibliotecas).
  A `libonnxruntime.so` foi substituída pela que compilamos para musl (1.28,
  versão que o sherpa 2.0.3 exige). O modelo em `wakeword/model/` é o
  `kws-zipformer-gigaspeech-3.3M` oficial (Apache-2.0).

Os arquivos de licença originais estão em `packages/*/LICENSE`.

## E na imagem Ubuntu (glibc)?

Os binários desta pasta são musl (para o Alpine). Numa imagem Ubuntu eles não
rodam: o `llama-server` musl nem executa (falta `/lib/ld-musl-x86_64.so.1`) e a
`libonnxruntime.so` musl não abre (`libc.musl-x86_64.so.1: cannot open shared
object file`). Por isso `scripts/build-image.sh --base ubuntu` troca, **no
build**, o `packages/llama` e o `packages/wakeword` pelos builds oficiais glibc:

| Pacote | Build glibc usado no Ubuntu |
|---|---|
| `llama/` | `ggml-org/llama.cpp` `b13539`, `llama-b13539-bin-ubuntu-x64.tar.gz` |
| `wakeword/` | `k2-fsa/sherpa-onnx` `v2.0.3`, `sherpa-onnx-v2.0.3-linux-x64-shared.tar.bz2` |

Os dois são baixados no build, conferidos por `sha256` fixo no script e
guardados no cache; o modelo em `wakeword/model/` é o mesmo. A imagem Ubuntu
também leva `python3-pip` e o pacote Python `kokoro-onnx` já instalado (a voz
funciona sem internet; o painel só precisa receber os `.onnx`/`.bin`).
