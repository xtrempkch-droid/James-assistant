# James-assistant

Servidor de assistente residencial **100% offline**, híbrido CPU/GPU, com uma
única porta de entrada (o Hub). Sem cloud, sem telemetria, sem chamada de rede
externa em runtime.

## Status

**v1.0.0** - arquitetura e implementação completas. Falta prover as dependências
externas (`llama-server`, `kokoro-server`, `sherpa-onnx-wake`) e os modelos GGUF
para o sistema rodar de ponta a ponta.

- 12 módulos em `hub/`, 9 scripts, 12 units (8 services, 2 targets, 2 timers)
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

`rocm-smi` (AMD) ou `nvidia-smi` (NVIDIA) fazem a detecção de GPU. `blkid` é
obrigatório para `init_db.py --mount`: sem ele, um device vazio e um device com
dados são indistinguíveis, e o script se recusa a arriscar.

## Instalação

Os passos abaixo assumem o repositório em `/opt/james-assistant` e são os que
o instalador executa.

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
sudo tee /config/admin.json >/dev/null <<EOF
{"username": "admin", "password_hash": "$HASH"}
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

- [`doc/GDS.md`](doc/GDS.md) - especificação completa (perfis, Hub, memória,
  segurança, boot sequencial).
- [`doc/DECISIONS.md`](doc/DECISIONS.md) - log de decisões que afetam contrato.
- [`doc/README.md`](doc/README.md) - índice da documentação.
- `doc/schemas/` - JSON Schemas dos resumos, do perfil e do registry, mais o
  DDL do `sessions.db`.

## Licença

MIT. Ver [`LICENSE`](LICENSE).
