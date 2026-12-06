# Contrato de rede: satélite <-> Hub

Fonte da verdade para os firmwares ESP32-S3 e RP2350. Derivado de `doc/GDS.md`
§5 (Hub) e §6 (áudio), conferido contra `hub/api.py`. Quando este documento e
o GDS divergirem, o comportamento descrito aqui é o que o Hub realmente faz.

## Visão geral

O satélite fala **HTTP/1.1 em texto claro** com o Hub, na rede local. Sem TLS
na v1: a rede é tratada como confiável e a autenticação é por API key. TLS
entra na v1.1 via proxy reverso, sem mudar o protocolo do satélite.

Uma conexão por requisição (`Connection: close`) é aceitável; o satélite faz
poucas chamadas por turno.

## Autenticação

Header obrigatório em `/v1/ask` e `/v1/forget`:

```
X-API-Key: <chave do device>
```

A chave vem de `api_key` em `/config/devices.json` no servidor. O Hub a
vincula ao `device_id` do mesmo registro - o satélite **não** envia
`device_id` no corpo, e não conseguiria forjar outro. Chave ausente ou
desconhecida: `401`. Device com `enabled: false`: `403`.

`GET /v1/chime` e `GET /v1/greeting` não pedem chave.

## Áudio de entrada

Convenção do GDS §6: **PCM signed 16-bit little-endian, 16 kHz, mono**, em
base64 no campo `input_audio_b64`.

O Hub **não decodifica nem valida** esse base64: ele repassa a string, byte a
byte, ao serviço STT configurado. Portanto o formato que importa é o que o seu
STT aceita. O Whisper é alimentado com arquivo, não com PCM cru - se o seu STT
for desse tipo, envie um **WAV (RIFF)** com cabeçalho e payload PCM 16 kHz
mono. Testar com o STT real antes de gravar o firmware é obrigatório; não há
validação que avise do contrário.

O campo `audio_format` do GDS (`"pcm_s16le_16k"` / `"opus"`) é aceito e
**ignorado** pelo Hub na v1. Mandá-lo é inofensivo e documenta a intenção.

Tamanho máximo do corpo da requisição: **10 MB**. Acima disso o Hub responde
`413` sem ler o corpo. PCM 16 kHz mono ocupa 32 KB/s, então 10 s de áudio são
~320 KB antes do base64 (que cresce ~33%).

O `413` é enviado e a conexão é fechada em seguida, sem drenar o corpo. Um
cliente que ainda esteja escrevendo os bytes pode ver **reset de conexão** em
vez da resposta. O satélite deve medir o áudio antes de enviar: se o base64
passar de 10 MB, encurte a captura em vez de mandar e tratar o erro.

## POST /v1/ask

### Requisição

```json
{
  "input_mode": "audio",
  "input_audio_b64": "<base64 de PCM 16 kHz mono ou de um WAV>",
  "input_text": "",
  "model": "assistente-principal",
  "include_memory": false,
  "response_mode": "audio_stream",
  "window_ttl_s": 60
}
```

| Campo | Obrigatório | Default | Observação |
|---|---|---|---|
| `input_mode` | sim | `"text"` | `"audio"` ou `"text"` |
| `input_audio_b64` | se `audio` | - | base64 do áudio |
| `input_text` | se `text` | - | não pode ser vazio |
| `model` | não | primeiro `llm` | nome do modelo em `models.json` |
| `include_memory` | não | `false` | busca no FTS5 e injeta contexto |
| `response_mode` | não | `"text"` | ver abaixo |
| `window_ttl_s` | não | `60` | silêncio máximo antes de encerrar |

`response_mode`: `"audio_stream"` (nome do GDS) ou `"audio"` (alias aceito,
mesmo efeito) devolvem áudio; `"text"` devolve só texto. **Envie sempre
explicitamente** - o default do Hub é `"text"`, e o GDS assume `audio_stream`.

O satélite deve usar `"audio_stream"`; `"audio"` existe para compatibilidade.

### Resposta de sucesso (200)

```json
{
  "ok": true,
  "window_id": "w_20261205_143000_sala___anon__",
  "turn_num": 1,
  "response_text": "Sao quatro da tarde.",
  "response_audio_b64": "<base64 de um arquivo WAV>",
  "latency_ms": 1420,
  "model": "assistente-principal"
}
```

`response_audio_b64` é base64 de um **WAV completo (RIFF)**, não de PCM cru:
o Hub recebe o WAV do Kokoro e o reencoda em base64. O satélite deve pular o
cabeçalho RIFF (44 bytes no caso comum) antes de empurrar para o I2S, ou
detectar os chunks `fmt `/`data`. Taxa: 24 kHz mono (Kokoro), não 16 kHz.

`response_audio_b64` vem `null` quando `response_mode` é `"text"` ou quando o
TTS falhou. Nesse caso `response_text` continua válido: tocar via outro meio
ou ignorar.

### Resposta de erro

```json
{"ok": false, "error": "requisicao invalida", "detail": "input_text obrigatorio quando input_mode=text"}
```

`detail` pode ser vazio. `error` é uma string estável para log; não faça
parsing dela, use o código HTTP.

## GET /v1/chime

- `200` `Content-Type: audio/wav` - WAV curto (~100 ms).
- `204` - chime não configurado.
- Sem autenticação.

Buscar **uma vez no boot** e guardar na flash. Não buscar por turno.

## GET /v1/greeting?device_id=X

- `200` `Content-Type: audio/wav` - saudação (1-1,5 s).
- `204` - nenhuma saudação em cache para esse device.
- `400` - `device_id` ausente. **Não é opcional**: sem o parâmetro o Hub
  responde 400, não 204.
- Sem autenticação.

A saudação escolhida varia por horário, device e histórico recente (o Hub
aplica anti-repetição). Buscar no boot e, se quiser variedade, após cada wake
word - mas com `device_id` correto.

## Fluxo do satélite

1. **Boot:** conecta no Wi-Fi, faz `GET /v1/chime` e `GET /v1/greeting?device_id=<id>`,
   guarda os dois na flash, toca o chime.
2. **Loop:** wake word local (ESP32-S3) ou botão (RP2350).
3. Toca a saudação em cache com o microfone desligado. **Sem AEC na v1**, não
   há captura em paralelo: o satélite se ouviria.
4. Só depois do fim da saudação abre a captura. Captura até silêncio (VAD) ou
   `window_ttl_s` estourado.
5. `POST /v1/ask` com `input_audio_b64`.
6. Decodifica `response_audio_b64`, remove o cabeçalho RIFF, reprograma o I2S
   para a taxa declarada no WAV e toca.
7. Espera o fim do áudio antes de rearmar a captura (sem AEC na v1).
8. Volta ao passo 2.

O passo 3 e o passo 4 serão paralelos na v1.1, quando houver AEC. Hoje são
sequenciais de propósito: sobrepor os dois faria o VAD encerrar a captura no
primeiro bloco, porque o microfone captaria a própria saudação.

## Erros e o que o satélite faz

| Código | Significado | Ação |
|---|---|---|
| `200` | OK | decodificar e tocar |
| `400` | corpo malformado | logar; não re-tentar o mesmo áudio |
| `401` | chave inválida/ausente | LED vermelho, backoff exponencial (5 s, 10 s, 30 s), nunca em loop apertado |
| `403` | device desabilitado | LED vermelho fixo; re-tentar só após reconfigurar |
| `409` | janela já aberta | enviar esperando o `window_id` atual; não abrir outra |
| `413` | corpo > 10 MB | logar; encurtar o áudio, não re-tentar igual |
| `429` | fila cheia | tocar som de "ocupado"; esperar `Retry-After` (header) ou `retry_after_s` (corpo) |
| `503` | modelo indisponível | tocar som de "indisponível"; re-tentar em 5 s, com limite |
| timeout local | rede lenta | tratar como `503` |

Em `429` e `503` o corpo é JSON com `ok: false`, `error` e `detail`; em `429`
há também `retry_after_s` e o header `Retry-After`. Respeite o valor: é o
`queue_ttl_s` do modelo, não um número fixo.
