# Pacotes offline dos binários externos

O Hub é Python puro, mas três programas de fora fazem o trabalho pesado. Esta
pasta guarda cópias que o instalador usa **sem internet nenhuma** — é o caminho
para quem recebe a máquina e não tem como baixar nada.

| Pasta | Conteúdo | Tamanho | Roda em |
|---|---|---|---|
| `llama/` | `llama-server` | 19 MB | glibc **e** musl (build estático nosso, verificado) |
| `wakeword/` | `sherpa-onnx-keyword-spotter` + `libonnxruntime.so` | 32 MB | glibc; no musl o binário carrega mas o onnxruntime glibc falha |
| `kokoro/` | *(não vem aqui)* modelos ONNX da voz | ~354 MB | **só glibc** |

O `llama-server` foi testado no Alpine (musl) desta instalação: `--version`
responde e uma inferência real devolveu texto (`llama-server` + `stories260K.gguf`,
2395 tokens/s). É o build de `ggml-org/llama.cpp` com `BUILD_SHARED_LIBS=OFF`,
`GGML_NATIVE=OFF` e `GGML_OPENMP=OFF` — um arquivo só, sem dependências.

O `sherpa-onnx-keyword-spotter` e' o oficial do sherpa-onnx. O binário em si
carrega no musl (aceita `--help`), mas o `libonnxruntime.so` que vem com ele é
glibc e aborta ao inicializar o modelo. Por isso a detecção de palavra-gatilho
em Alpine ainda depende de um `onnxruntime` compilado para musl.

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

Os arquivos de licença originais estão em `packages/*/LICENSE`.
